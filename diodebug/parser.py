"""Strict parser for the component-and-wire-list export used by the samples.

Topology uses the numeric net ID, never a potentially repeated human label.
Column boundaries come from the wire table header, not whitespace splitting.
"""

import re

MAX_NETLIST_BYTES = 2 * 1024 * 1024


class NetlistError(ValueError):
    pass


def parse_wirelist(raw: bytes) -> dict:
    if not raw.strip():
        raise NetlistError("No netlist supplied. Upload a nonempty Wire List export.")
    if len(raw) > MAX_NETLIST_BYTES:
        raise NetlistError("Netlist exceeds the 2 MiB upload limit.")
    if b"\x00" in raw:
        raise NetlistError("Binary input is not a Wire List netlist.")
    try:
        text = raw.decode("utf-8-sig")
        encoding = "utf-8"
    except UnicodeDecodeError:
        try:
            text = raw.decode("cp1252")
            encoding = "windows-1252"
        except UnicodeDecodeError as exc:
            raise NetlistError(
                "Unsupported text encoding; export UTF-8 or Windows-1252."
            ) from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "Wire List":
        raise NetlistError("Wrong netlist format. Expected a 'Wire List' export.")
    try:
        component_start = next(
            i
            for i, line in enumerate(lines)
            if line.strip() == "<<< Component List >>>"
        )
        wire_start = next(
            i for i, line in enumerate(lines) if line.strip() == "<<< Wire List >>>"
        )
    except StopIteration as exc:
        raise NetlistError(
            "Wire List must contain both Component List and Wire List sections."
        ) from exc
    if component_start >= wire_start:
        raise NetlistError("Component List must precede Wire List.")
    components, warnings = {}, []
    for i in range(component_start + 1, wire_start):
        line = lines[i]
        if not line.strip():
            continue
        # Exports reserve 31 characters for values, including values with spaces.
        if len(line) < 32:
            raise NetlistError(f"Line {i + 1}: malformed component record.")
        value = line[:31].strip()
        match = re.fullmatch(r"\s*(\S+)(?:\s+(.*?))?\s*", line[31:])
        if not match:
            raise NetlistError(
                f"Line {i + 1}: expected value, reference, and footprint."
            )
        ref, footprint = match.groups()
        footprint = (footprint or "").strip()
        if not value or not footprint:
            warnings.append(
                f"Line {i + 1}: {ref} has a missing value or footprint; preserve this uncertainty."
            )
        if ref in components:
            raise NetlistError(f"Line {i + 1}: duplicate component reference {ref}.")
        components[ref] = {
            "ref": ref,
            "value": value,
            "footprint": footprint,
            "line": i + 1,
        }
    header = None
    columns = []
    for i in range(wire_start + 1, len(lines)):
        if "REFERENCE" in lines[i] and "PIN #" in lines[i]:
            header = i
            try:
                columns = [
                    lines[i].index(label)
                    for label in (
                        "REFERENCE",
                        "PIN #",
                        "PIN NAME",
                        "PIN TYPE",
                        "PART VALUE",
                    )
                ]
            except ValueError as exc:
                raise NetlistError(
                    f"Line {i + 1}: incomplete wire table header."
                ) from exc
            break
        if lines[i].strip():
            raise NetlistError(f"Line {i + 1}: expected wire table header.")
    if header is None:
        raise NetlistError("Wire List has no wire table header.")
    nets, assignments = {}, {}
    current = None
    for i in range(header + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        match = re.fullmatch(r"\[(\d+)\]\s+(.+?)\s*", line)
        if match:
            net_id, name = match.groups()
            if net_id in nets:
                raise NetlistError(f"Line {i + 1}: duplicate net ID {net_id}.")
            current = {"id": net_id, "name": name, "line": i + 1, "pins": []}
            nets[net_id] = current
            continue
        if current is None or len(line) <= columns[-2] or line[: columns[0]].strip():
            raise NetlistError(
                f"Line {i + 1}: malformed wire record or missing net header."
            )
        fields = [line[a:b].strip() for a, b in zip(columns, columns[1:] + [len(line)])]
        ref, pin, pin_name, pin_type, value = fields
        if not ref or not pin or not pin_type:
            raise NetlistError(f"Line {i + 1}: incomplete wire record.")
        if ref not in components:
            raise NetlistError(f"Line {i + 1}: unknown component {ref}.")
        key = (ref, pin)
        if key in assignments:
            raise NetlistError(
                f"Line {i + 1}: {ref}.{pin} occurs more than once (nets {assignments[key]} and {current['id']})."
            )
        assignments[key] = current["id"]
        current["pins"].append(
            {
                "ref": ref,
                "pin": pin,
                "name": pin_name,
                "type": pin_type,
                "value": value,
                "line": i + 1,
            }
        )
    if not components or not nets or any(not net["pins"] for net in nets.values()):
        raise NetlistError("Expected components and nonempty connected nets.")
    return {
        "encoding": encoding,
        "text": text,
        "components": components,
        "nets": nets,
        "warnings": warnings,
    }


def likely_ics(graph):
    return [
        ref
        for ref in graph["components"]
        if re.match(
            r"^(?:U|IC|OPA)\d", graph["components"][ref].get("original_ref", ref), re.I
        )
    ]


def validate_aliases(graph, proposals):
    aliases = {}
    for proposal in proposals:
        a, b = proposal.from_net, proposal.to_net
        ref = proposal.via_component
        component = graph["components"].get(ref)
        if a == b or a not in graph["nets"] or b not in graph["nets"] or not component:
            raise ValueError(
                "Net alias references nonexistent or identical nets/components."
            )
        if a in aliases:
            raise ValueError("Each source net may receive only one alias.")
        if not re.match(
            r"^R\d", component.get("original_ref", ref), re.I
        ) or not re.match(
            r"^0(?:[.,]0+)?\s*(?:R|Ω|Ω|ohms?)?(?:\s|$)", component["value"], re.I
        ):
            raise ValueError(
                f"Alias bridge {ref} is not an explicitly zero-ohm resistor."
            )
        locations = [
            (nid, pin["pin"])
            for nid, net in graph["nets"].items()
            for pin in net["pins"]
            if pin["ref"] == ref
        ]
        if len(locations) != 2 or {nid for nid, _ in locations} != {a, b}:
            raise ValueError(
                f"Alias bridge {ref} does not connect exactly the proposed nets."
            )
        original = graph["nets"][a]["name"]
        target = graph["nets"][b]["name"]
        aliases[a] = f"{target}-net2/{original}"
    return aliases


def task_context(graph, refs, aliases):
    selected = {
        nid: net
        for nid, net in graph["nets"].items()
        if any(pin["ref"] in refs for pin in net["pins"])
    }
    connected = {pin["ref"] for net in selected.values() for pin in net["pins"]}
    return {
        "target_refs": refs,
        "components": {
            ref: graph["components"][ref] for ref in sorted(connected | set(refs))
        },
        "nets": selected,
        "aliases": {nid: alias for nid, alias in aliases.items() if nid in selected},
    }


def parse_netlist(raw: bytes) -> dict:
    """Detect content, not filename; normalize supported formats into one graph."""
    import hashlib

    from .netlist_formats import decode, parse_edif, parse_json_netlist

    text, _ = decode(raw)
    prefix = text.lstrip()
    if prefix.startswith("Wire List"):
        graph = parse_wirelist(raw)
        graph.update(
            source_format="wirelist",
            source_sha256=hashlib.sha256(raw).hexdigest(),
            hierarchy=[],
            unconnected_pins=[],
            design={},
        )
        return graph
    try:
        if prefix.startswith("{"):
            return parse_json_netlist(raw)
        if re.match(r"\(\s*edif\b", prefix, re.I):
            return parse_edif(raw)
        # KiCad exports may start with a UTF-8 BOM or line comments. Only the
        # root determines the format; .net is also used by WireList exporters.
        kicad_prefix = prefix
        while kicad_prefix.startswith("#"):
            kicad_prefix = kicad_prefix.partition("\n")[2].lstrip()
        if re.match(r"\(\s*export\b", kicad_prefix):
            from .kicad_netlist import parse_kicad_netlist

            return parse_kicad_netlist(raw)
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise NetlistError(
            "Malformed structured netlist: missing or invalid required fields."
        ) from exc
    raise NetlistError(
        "Wrong netlist format. Supported inputs: Wire List, EDIF 2 0 0 flat NETLIST, KiCad S-expression netlist, or JSON graph schema 1.0."
    )
