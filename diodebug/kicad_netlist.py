"""Convert flat KiCad D/E S-expression exports to EDIF for the shared reader.

KiCad quoting is deliberately parsed separately from EDIF quoting. Connectivity
always comes from the EDIF reader; source metadata enriches that validated graph.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from .netlist_formats import finish, metadata, parse_edif
from .parser import MAX_NETLIST_BYTES, NetlistError

MAX_CONVERTED_BYTES = 16 * 1024 * 1024
MAX_PHYSICAL_PINS = 100_000


def parse_sexpr(raw: bytes):
    """KiCad lexer, separate from EDIF's incompatible string-escape rules.

    Implements quoted UTF-8, C escapes, two-digit hex and three-digit octal;
    rejects unsupported escapes rather than silently changing field contents.
    """
    if not raw.strip() or len(raw) > MAX_NETLIST_BYTES or b"\0" in raw:
        raise NetlistError("Expected nonempty text of at most 2 MiB without NUL.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise NetlistError("KiCad exports must be UTF-8.") from exc
    roots, stack, i = [], [], 0
    escapes = {
        "n": 10,
        "r": 13,
        "t": 9,
        "b": 8,
        "f": 12,
        "v": 11,
        "a": 7,
        "\\": 92,
        '"': 34,
        "'": 39,
    }
    while i < len(text):
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "#":
            end = text.find("\n", i)
            i = len(text) if end == -1 else end + 1
        elif c == "(":
            node = []
            (stack[-1] if stack else roots).append(node)
            stack.append(node)
            i += 1
            if len(stack) > 256:
                raise NetlistError("KiCad nesting exceeds 256 levels.")
        elif c == ")":
            if not stack:
                raise NetlistError("Unmatched closing parenthesis.")
            stack.pop()
            i += 1
        else:
            if not stack:
                raise NetlistError("Text outside KiCad root.")
            if c == '"':
                i += 1
                value = bytearray()
                while i < len(text) and text[i] != '"':
                    c = text[i]
                    if c in "\r\n":
                        raise NetlistError("Literal newline in KiCad quoted string.")
                    if c != "\\":
                        value.extend(c.encode("utf-8"))
                        i += 1
                        continue
                    i += 1
                    if i == len(text):
                        raise NetlistError("Unterminated escape.")
                    c = text[i]
                    if c in escapes:
                        value.append(escapes[c])
                        i += 1
                    elif c == "x" and re.fullmatch(
                        r"[0-9a-fA-F]{2}", text[i + 1 : i + 3]
                    ):
                        value.append(int(text[i + 1 : i + 3], 16))
                        i += 3
                    elif re.fullmatch(r"[0-3][0-7]{2}", text[i : i + 3]):
                        value.append(int(text[i : i + 3], 8))
                        i += 3
                    else:
                        raise NetlistError(f"Unsupported KiCad escape at offset {i}.")
                if i == len(text):
                    raise NetlistError("Unterminated KiCad string.")
                try:
                    token = value.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise NetlistError("Escaped string is not UTF-8.") from exc
                if "\0" in token:
                    raise NetlistError("NUL in escaped string.")
                i += 1
            else:
                start = i
                while i < len(text) and not text[i].isspace() and text[i] not in '()"':
                    i += 1
                token = text[start:i]
            stack[-1].append(token)
    if stack or len(roots) != 1 or not roots[0] or roots[0][0] != "export":
        raise NetlistError("Expected one balanced KiCad (export ...) root.")
    return roots[0]


def children(node, key):
    return [v for v in node if isinstance(v, list) and v and v[0] == key]


def child(node, key, required=False):
    found = children(node, key)
    if len(found) > 1 or (required and not found):
        raise NetlistError(f"Expected one KiCad {key} expression.")
    return found[0] if found else []


def scalar(node, key, required=False):
    item = child(node, key, required)
    if not item or len(item) == 1:
        if required:
            raise NetlistError(f"Missing {key} value.")
        return ""
    if len(item) != 2 or not isinstance(item[1], str) or (required and not item[1]):
        raise NetlistError(f"Expected scalar KiCad {key}.")
    return item[1]


def fields(node):
    result = {}
    for field in children(child(node, "fields"), "field"):
        key = scalar(field, "name", True)
        values = [v for v in field[1:] if isinstance(v, str)]
        if len(values) > 1 or key in result:
            raise NetlistError(f"Duplicate or malformed KiCad field {key}.")
        result[key] = values[0] if values else ""
    return result


def parse_kicad(raw: bytes):
    """Build the intermediate connectivity model and source metadata for export."""
    root = parse_sexpr(raw)
    version = scalar(root, "version", True)
    if version not in {"D", "E"}:
        raise NetlistError(
            f"Unsupported KiCad export version {version!r}; expected D or E."
        )
    for key in ("groups", "variants"):
        if len(child(root, key)) > 1:
            raise NetlistError(
                f"Nonempty {key} are not supported; export a flat netlist without groups or variants."
            )
    libparts = {}
    for part in children(child(root, "libparts", True), "libpart"):
        key = (scalar(part, "lib", True), scalar(part, "part", True))
        if key in libparts:
            raise NetlistError(f"Duplicate library part {key}.")
        pins = {}
        for pin in children(child(part, "pins", True), "pin"):
            number = scalar(pin, "num", True)
            if number in pins:
                raise NetlistError(f"Duplicate library pin {key}/{number}.")
            pins[number] = {
                "pin": number,
                "name": scalar(pin, "name"),
                "type": scalar(pin, "type") or "unknown",
            }
        if not pins:
            raise NetlistError(f"No pin inventory for {key}.")
        libparts[key] = {"pins": pins, "source": part}
    design = child(root, "design", True)
    source = scalar(design, "source", True)
    graph = {
        "components": {},
        "nets": {},
        "unconnected_pins": [],
        "warnings": [],
        "design": {
            "name": Path(source.replace("\\", "/")).stem,
            "source": source,
            "date": scalar(design, "date"),
            "tool": scalar(design, "tool"),
        },
        "hierarchy": children(design, "sheet"),
        "kicad_design": design,
        "kicad_version": version,
    }
    inventories = {}
    total_pins = 0
    for comp in children(child(root, "components", True), "comp"):
        ref = scalar(comp, "ref", True)
        if ref in graph["components"]:
            raise NetlistError(f"Duplicate component reference {ref}.")
        library = child(comp, "libsource", True)
        key = (scalar(library, "lib", True), scalar(library, "part", True))
        if key not in libparts:
            raise NetlistError(f"Undefined library part {key} for {ref}.")
        total_pins += len(libparts[key]["pins"])
        if total_pins > MAX_PHYSICAL_PINS:
            raise NetlistError(
                "KiCad conversion exceeds the 100,000 physical-pin limit."
            )
        inventories[ref] = {k: dict(v) for k, v in libparts[key]["pins"].items()}
        for unit in children(child(comp, "units"), "unit"):
            for pin in children(child(unit, "pins"), "pin"):
                if scalar(pin, "num", True) not in inventories[ref]:
                    raise NetlistError(f"Unknown unit pin on {ref}.")
        props = fields(comp)
        for prop in children(comp, "property"):
            k, v = scalar(prop, "name", True), scalar(prop, "value")
            if k in props and props[k] != v:
                raise NetlistError(f"Conflicting property {k} on {ref}.")
            props[k] = v
        info = metadata(props)
        info["description"] = (
            scalar(comp, "description")
            or info["description"]
            or scalar(library, "description")
        )
        info["datasheet_url"] = scalar(comp, "datasheet") or info["datasheet_url"]
        # KiCad lists one schematic timestamp per unit of a multi-unit component.
        timestamps = child(comp, "tstamps")[1:]
        if any(not isinstance(timestamp, str) for timestamp in timestamps):
            raise NetlistError(f"Expected KiCad component timestamps for {ref}.")
        graph["components"][ref] = {
            "ref": ref,
            "original_ref": ref,
            "source_component_id": ref,
            "value": scalar(comp, "value"),
            "footprint": scalar(comp, "footprint"),
            "library": {"name": key[0], "part": key[1]},
            "pin_inventory": "complete",
            "sheet": child(comp, "sheetpath"),
            "source_uid": " ".join(timestamps),
            "fields": props,
            "kicad_source": comp,
            **info,
        }
    assignments, codes = set(), set()
    for net in children(child(root, "nets", True), "net"):
        code, label = scalar(net, "code", True), scalar(net, "name", True)
        if code in codes:
            raise NetlistError(f"Duplicate net code {code}.")
        codes.add(code)
        nid = f"{len(graph['nets']) + 1:05d}"
        record = {
            "id": nid,
            "source_net_id": code,
            "name": label,
            "class": scalar(net, "class"),
            "pins": [],
        }
        for node in children(net, "node"):
            ref, pin = scalar(node, "ref", True), scalar(node, "pin", True)
            if ref not in inventories or pin not in inventories[ref]:
                raise NetlistError(f"Unknown endpoint {ref}.{pin}.")
            if (ref, pin) in assignments:
                raise NetlistError(f"Pin assigned more than once: {ref}.{pin}.")
            assignments.add((ref, pin))
            p = inventories[ref][pin]
            kind = scalar(node, "pintype") or p["type"]
            record["pins"].append(
                {
                    "ref": ref,
                    **p,
                    "type": kind,
                    "pinfunction": scalar(node, "pinfunction"),
                    "explicit_no_connect": "no_connect" in kind.split("+"),
                    "value": graph["components"][ref]["value"],
                }
            )
        if not record["pins"]:
            raise NetlistError(f"Empty net {code}.")
        if (
            any(p["explicit_no_connect"] for p in record["pins"])
            and len(record["pins"]) != 1
        ):
            raise NetlistError(f"No-connect pin on multi-pin net {code}.")
        graph["nets"][nid] = record
    for ref, pins in inventories.items():
        graph["components"][ref]["pins"] = list(pins.values())
        for number, pin in pins.items():
            if (ref, number) not in assignments:
                graph["unconnected_pins"].append(
                    {"ref": ref, **pin, "status": "absent_from_nets"}
                )
    if not graph["components"] or not graph["nets"]:
        raise NetlistError("Expected components and connected nets.")
    # Do not serialize this intermediate model: repeating a large component
    # value for every pin would amplify source data before conversion is bounded.
    return graph


def edif_string(value):
    # EDIF uses decimal percent escapes, not KiCad/C backslash escaping.
    # Escape literal percent signs too, so text such as "%34%" stays literal.
    return (
        '"'
        + "".join(f"%{ord(c)}%" if c in '"%' or ord(c) < 32 else c for c in str(value))
        + '"'
    )


def named(identifier, display):
    return f"(rename {identifier} {edif_string(display)})"


def property_line(key, value):
    return f"(property {key} (string {edif_string(value)}))"


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class _EdifLines(list):
    """Bound output as it is produced, before joining or parsing the result."""

    def __init__(self, values):
        super().__init__()
        self.bytes = 0
        self.extend(values)

    def append(self, line):
        self.bytes += len(line.encode("utf-8")) + 1
        if self.bytes > MAX_CONVERTED_BYTES:
            raise NetlistError(
                "Converted KiCad EDIF exceeds the 16 MiB conversion limit."
            )
        super().append(line)

    def extend(self, values):
        for line in values:
            self.append(line)


def to_edif(graph, *, omit_explicit_no_connect=False):
    """Generated ordinal identifiers avoid case-insensitive EDIF name collisions.

    One leaf cell per instance permits instance-specific pin metadata. Only
    explicit no_connect nodes can be omitted; net names never control that choice.
    """
    lines = _EdifLines(
        [
            f"(edif {named('BOARD', graph['design']['name'])}",
            "  (edifVersion 2 0 0)",
            "  (edifLevel 0)",
            "  (keywordMap (keywordLevel 0))",
            "  (library COMPONENT_LIB",
            "    (edifLevel 0)",
            "    (technology (numberDefinition))",
        ]
    )
    instances, ports = {}, {}
    endpoint_info = {
        (p["ref"], p["pin"]): p for n in graph["nets"].values() for p in n["pins"]
    }
    for i, (ref, comp) in enumerate(graph["components"].items(), 1):
        instances[ref] = f"I{i}"
        lines.extend(
            [
                f"    (cell {named(f'C{i}', comp['library']['part'])}",
                "      (cellType GENERIC)",
                "      (view netListView",
                "        (viewType NETLIST)",
                "        (interface",
            ]
        )
        for j, pin in enumerate(comp["pins"], 1):
            pid = f"P{j}"
            ports[ref, pin["pin"]] = pid
            info = endpoint_info.get((ref, pin["pin"]), pin)
            # EDIF directions are less expressive than KiCad electrical types.
            direction = {
                "input": "INPUT",
                "output": "OUTPUT",
                "power_in": "INPUT",
                "power_out": "OUTPUT",
            }.get(info["type"].split("+")[0], "INOUT")
            lines.extend(
                [
                    f"          (port {named(pid, pin['pin'])} (direction {direction})",
                    "            "
                    + property_line(
                        "KiCadPin",
                        compact({k: v for k, v in info.items() if k != "value"}),
                    ),
                    "          )",
                ]
            )
        lines.extend(["        )", "      )", "    )"])
    lines.extend(
        [
            "  )",
            "  (library SHEET_LIB",
            "    (edifLevel 0)",
            "    (technology (numberDefinition))",
            "    (cell TOP",
            "      (cellType GENERIC)",
            "      (view netListView",
            "        (viewType NETLIST)",
            "        (interface)",
            "        (contents",
        ]
    )
    for i, (ref, comp) in enumerate(graph["components"].items(), 1):
        lines.extend(
            [
                f"          (instance {named(instances[ref], ref)}",
                f"            (viewRef netListView (cellRef C{i} (libraryRef COMPONENT_LIB)))",
                f"            (designator {edif_string(ref)})",
            ]
        )
        props = {
            "Value": comp["value"],
            "Footprint": comp["footprint"],
            "Description": comp["description"],
            "Datasheet": comp["datasheet_url"],
            "Manufacturer": comp["manufacturer"],
            "MPN": comp["part_number"],
            "UniqueID": comp["source_uid"],
            "KiCadComponent": compact(comp["kicad_source"]),
        }
        for key, value in props.items():
            lines.append("            " + property_line(key, value))
        lines.append("          )")
    for i, net in enumerate(graph["nets"].values(), 1):
        if omit_explicit_no_connect and net["pins"][0]["explicit_no_connect"]:
            continue
        lines.extend(
            [f"          (net {named(f'N{i}', net['name'])}", "            (joined"]
        )
        for pin in net["pins"]:
            lines.append(
                f"              (portRef {ports[pin['ref'], pin['pin']]} (instanceRef {instances[pin['ref']]}))"
            )
        lines.extend(
            [
                "            )",
                "            "
                + property_line(
                    "KiCadNet", compact({k: v for k, v in net.items() if k != "pins"})
                ),
                "          )",
            ]
        )
    lines.extend(
        [
            "        )",
            "      )",
            "    )",
            "  )",
            f"  (design {named('DESIGN', graph['design']['name'])}",
            "    (cellRef TOP (libraryRef SHEET_LIB))",
            "    " + property_line("KiCadDesign", compact(graph["kicad_design"])),
            "  )",
            ")",
            "",
        ]
    )
    return "\n".join(lines)


def _convert(raw):
    source = parse_kicad(raw)
    # The shared graph repeats a component value on every net-member pin. Bound
    # that representation before the EDIF reader serializes its model context.
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(source):
        size += len(chunk.encode("utf-8"))
        if size > MAX_CONVERTED_BYTES:
            raise NetlistError(
                "KiCad conversion exceeds the 16 MiB normalized-graph limit."
            )
    edif = to_edif(source).encode("utf-8")
    if len(edif) > MAX_CONVERTED_BYTES:
        raise NetlistError("Converted KiCad EDIF exceeds the 16 MiB conversion limit.")
    return source, edif


def convert_kicad_to_edif(raw: bytes) -> bytes:
    """Convert an uploaded KiCad netlist without consulting a reference export."""
    return _convert(raw)[1]


def _endpoints(net):
    return tuple(sorted((p["ref"], p["pin"]) for p in net["pins"]))


def parse_kicad_netlist(raw: bytes) -> dict:
    """Parse the generated EDIF, then retain KiCad's richer pin/source metadata.

    Explicit no-connect nodes stay in their original singleton nets. A missing
    net membership is separately recorded as absent_from_nets, never inferred
    to be a deliberate no-connect. Original bytes retain their own provenance.
    """
    source, edif = _convert(raw)
    graph = parse_edif(edif, max_bytes=MAX_CONVERTED_BYTES)
    source_nets = {_endpoints(n): n for n in source["nets"].values()}
    if set(graph["components"]) != set(source["components"]) or sorted(
        _endpoints(n) for n in graph["nets"].values()
    ) != sorted(source_nets):
        raise NetlistError("KiCad-to-EDIF conversion changed connectivity.")
    for net in graph["nets"].values():
        original = source_nets[_endpoints(net)]
        net["source_net_id"] = original["source_net_id"]
        net["class"] = original["class"]
        pins = {(p["ref"], p["pin"]): p for p in original["pins"]}
        for pin in net["pins"]:
            info = pins[pin["ref"], pin["pin"]]
            for key in ("name", "type", "pinfunction", "explicit_no_connect"):
                pin[key] = info[key]
    unconnected = {(p["ref"], p["pin"]): p for p in source["unconnected_pins"]}
    if {(p["ref"], p["pin"]) for p in graph["unconnected_pins"]} != set(unconnected):
        raise NetlistError("KiCad-to-EDIF conversion changed the pin inventory.")
    for pin in graph["unconnected_pins"]:
        pin.update(unconnected[pin["ref"], pin["pin"]])
    groups = {}
    for ref, comp in graph["components"].items():
        original = source["components"][ref]
        for key in (
            "library",
            "source_uid",
            "pin_inventory",
            "identity_candidates",
            "identity_conflict",
            "part_number_source",
        ):
            comp[key] = original[key]
        sheet = original["sheet"]
        comp["sheet"] = {
            "path": scalar(sheet, "names"),
            "tstamps": scalar(sheet, "tstamps"),
        }
        if comp["sheet"]["path"]:
            comp["source_path"] = comp["sheet"]["path"]
            groups.setdefault(comp["source_path"], []).append(ref)
    if groups:
        graph["source_groups"] = [
            {
                "path": path,
                "refs": sorted(refs),
                "provenance": "KiCad sheet path; organization, not electrical isolation",
            }
            for path, refs in sorted(groups.items())
        ]
    graph["design"] = source["design"]
    graph["conversion"] = {
        "format": "edif",
        "sha256": hashlib.sha256(edif).hexdigest(),
        "bytes": len(edif),
        "kicad_version": source["kicad_version"],
    }
    graph["warnings"] = [
        "KiCad S-expression netlist converted to flat EDIF before parsing. "
        "KiCad pin functions, electrical types and explicit no-connect flags are retained. "
        "Explicit no-connect nodes remain singleton nets; sheet paths describe source organization."
    ]
    return finish(graph, raw, "utf-8", "kicad-sexpr")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("Source and output must differ.")
    raw = args.source.read_bytes()
    graph = parse_kicad_netlist(raw)
    args.output.write_bytes(convert_kicad_to_edif(raw))
    print(
        f"{len(graph['components'])} components, {len(graph['nets'])} nets: {args.output}"
    )


if __name__ == "__main__":
    main()
