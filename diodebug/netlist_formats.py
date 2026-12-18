"""JSON graph and EDIF 2 NETLIST adapters; no circuit-specific inference."""

import hashlib
import json
import re
from collections import Counter

from .parser import MAX_NETLIST_BYTES, NetlistError


def decode(raw, *, max_bytes=MAX_NETLIST_BYTES):
    if not raw.strip():
        raise NetlistError("No netlist supplied.")
    if len(raw) > max_bytes:
        if max_bytes == MAX_NETLIST_BYTES:
            raise NetlistError("Netlist exceeds the 2 MiB upload limit.")
        raise NetlistError(
            f"Netlist exceeds the {max_bytes // (1024 * 1024)} MiB limit."
        )
    if b"\x00" in raw:
        raise NetlistError("Binary input is not a supported text netlist.")
    try:
        return raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252"), "windows-1252"
        except UnicodeDecodeError as exc:
            raise NetlistError("Unsupported text encoding.") from exc


def scalar(value, label, optional=False):
    if value is None and optional:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise NetlistError(f"{label} must be a scalar string or number.")
    text = str(value).strip()
    if not text and not optional:
        raise NetlistError(f"{label} must not be empty.")
    return text


def metadata(fields):
    """Extract explicit identity fields without interpreting a footprint as a part."""
    if not isinstance(fields, dict):
        raise NetlistError("Component fields/properties must be objects.")
    explicit = ("manufacturerpartnumber", "mpn", "manufacturercode")
    generic = ("partnumber",)
    candidates = []
    keys = {}
    for field, raw in fields.items():
        key = re.sub(r"[^a-z0-9]", "", str(field).lower())
        value = "" if raw is None else str(raw).strip()
        if not value or value == "~":
            continue
        keys[key] = value
        if key in explicit + generic + (
            "value",
            "comment",
            "model",
            "libraryreference",
        ):
            kind = (
                "manufacturer"
                if key in explicit
                else "part_number"
                if key in generic
                else "context"
            )
            candidates.append({"field": str(field), "value": value, "kind": kind})

    def first(*names):
        return next((keys[n] for n in names if n in keys), "")

    preferred = [c for c in candidates if c["kind"] == "manufacturer"]
    if not preferred:
        preferred = [c for c in candidates if c["kind"] == "part_number"]
    identities = {c["value"].casefold() for c in preferred}
    conflict = len(identities) > 1
    selected = preferred[0] if preferred and not conflict else None
    return {
        "part_number": selected["value"] if selected else "",
        "part_number_source": selected["field"] if selected else "",
        "identity_candidates": candidates,
        "identity_conflict": conflict,
        "manufacturer": first("manufacturername", "manufacturer"),
        "datasheet_url": first("datasheetlink", "datasheet", "datasheets"),
        "description": first("description"),
    }


def finish(graph, raw, encoding, source_format):
    if (
        not graph["components"]
        or not graph["nets"]
        or not any(n["pins"] for n in graph["nets"].values())
    ):
        raise NetlistError("Expected components and connected nets.")
    for component in graph["components"].values():
        candidates = component.setdefault("identity_candidates", [])
        value = component.get("value", "")
        if value and not any(c["value"] == value for c in candidates):
            candidates.append({"field": "value", "value": value, "kind": "context"})
    graph.update(
        encoding=encoding,
        source_format=source_format,
        source_sha256=hashlib.sha256(raw).hexdigest(),
    )
    # Pass electrical/source structure, not catalog pricing, exporter diagnostics or raw grammar.
    graph["text"] = json.dumps(
        {
            k: graph[k]
            for k in (
                "source_format",
                "design",
                "hierarchy",
                "components",
                "nets",
                "unconnected_pins",
                "warnings",
            )
            + (("source_groups",) if graph.get("source_groups") else ())
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return graph


def parse_json_netlist(raw):
    text, encoding = decode(raw)

    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise NetlistError(f"Duplicate JSON key: {key}.")
            obj[key] = value
        return obj

    try:
        data = json.loads(
            text,
            object_pairs_hook=unique,
            parse_constant=lambda value: (_ for _ in ()).throw(
                NetlistError("Non-finite JSON number.")
            ),
        )
    except (ValueError, RecursionError) as exc:
        raise NetlistError(f"Invalid JSON netlist: {exc}") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("components"), list)
        or not isinstance(data.get("nets"), list)
    ):
        raise NetlistError("Unsupported JSON schema: expected components[] and nets[].")
    if data.get("schema_version", "1.0") != "1.0":
        raise NetlistError(
            "Unsupported JSON netlist schema_version; supported version is 1.0."
        )
    graph = {
        "components": {},
        "nets": {},
        "warnings": [],
        "unconnected_pins": [],
        "design": data.get("design", {}),
        "hierarchy": data.get("sources", []),
    }
    if not isinstance(graph["design"], dict) or not isinstance(
        graph["hierarchy"], list
    ):
        raise NetlistError("JSON design must be an object and sources an array.")
    components = data["components"]
    if any(not isinstance(c, dict) for c in components):
        raise NetlistError("JSON components must be objects.")
    counts = Counter(scalar(c.get("ref"), "Component ref") for c in components)
    by_id, pin_metadata = {}, {}
    for c in components:
        cid = scalar(c.get("id"), "Component id")
        if cid in by_id:
            raise NetlistError("Duplicate JSON component id.")
        original = scalar(c.get("ref"), "Component ref")
        source = scalar(c.get("source_id"), "source_id", True)
        ref = original if counts[original] == 1 else (source or cid) + "/" + original
        if ref in graph["components"]:
            raise NetlistError(
                "Duplicate component reference within a source; unique instance IDs are required."
            )
        by_id[cid] = ref
        if not isinstance(c.get("properties", {}), dict) or not isinstance(
            c.get("fields", {}), dict
        ):
            raise NetlistError("Component fields/properties must be objects.")
        fields = dict(c.get("properties", {}))
        fields.update(c.get("fields", {}))
        info = metadata(fields)
        value = scalar(c.get("value", ""), "Component value", True)
        graph["components"][ref] = {
            "ref": ref,
            "original_ref": original,
            "source_component_id": cid,
            "source_id": source,
            "value": "" if value == "~" else value,
            "footprint": scalar(c.get("footprint", ""), "Footprint", True),
            "sheet": c.get("sheet", {}),
            "library": c.get("library", {}),
            "pin_inventory": c.get("pin_inventory", "unknown"),
            **info,
        }
        pins = c.get("pins", [])
        if not isinstance(pins, list):
            raise NetlistError("Component pins must be an array.")
        for p in pins:
            if not isinstance(p, dict):
                raise NetlistError("Pin inventory entries must be objects.")
            number = scalar(p.get("number"), "Pin number")
            if (ref, number) in pin_metadata:
                raise NetlistError("Duplicate component pin inventory entry.")
            pin_metadata[ref, number] = p
    net_ids = {}
    for n in data["nets"]:
        if not isinstance(n, dict):
            raise NetlistError("JSON nets must be objects.")
        nid = scalar(n.get("id"), "Net id")
        if nid in net_ids:
            raise NetlistError("Duplicate JSON net id.")
        net_ids[nid] = f"{len(net_ids) + 1:05d}"
    assignments = {}
    for n in data["nets"]:
        nid = net_ids[str(n["id"]).strip()]
        net = {
            "id": nid,
            "name": scalar(n.get("name", n["id"]), "Net name"),
            "source_net_id": str(n["id"]),
            "source_id": n.get("source_id", ""),
            "pins": [],
        }
        connections = n.get("connections")
        if not isinstance(connections, list):
            raise NetlistError("Net connections must be an array.")
        for connection in connections:
            if not isinstance(connection, dict):
                raise NetlistError("Net connections must be objects.")
            ref = by_id.get(
                scalar(connection.get("component_id"), "Connected component id")
            )
            if ref is None:
                raise NetlistError("Net references an unknown component id.")
            pin = scalar(connection.get("pin"), "Connected pin")
            if (ref, pin) in assignments:
                raise NetlistError("Pin assigned more than once in JSON connectivity.")
            assignments[ref, pin] = nid
            p = pin_metadata.get((ref, pin), {})
            if p.get("net_id") not in (None, "", n["id"]):
                raise NetlistError("JSON pin inventory and net connections disagree.")
            if p.get("connection_status") not in (None, "net_member"):
                raise NetlistError("Connected pin has conflicting connection_status.")
            net["pins"].append(
                {
                    "ref": ref,
                    "pin": pin,
                    "name": str(p.get("name", "")),
                    "type": str(p.get("electrical_type", "unknown")),
                    "value": graph["components"][ref]["value"],
                }
            )
        graph["nets"][nid] = net
    for (ref, pin), p in pin_metadata.items():
        if (ref, pin) not in assignments:
            if (
                p.get("net_id") not in (None, "")
                or p.get("connection_status") == "net_member"
            ):
                raise NetlistError(
                    "Pin inventory claims a net membership absent from net connections."
                )
            graph["unconnected_pins"].append(
                {
                    "ref": ref,
                    "pin": pin,
                    "name": p.get("name", ""),
                    "status": p.get("connection_status", "unknown"),
                    "type": p.get("electrical_type", "unknown"),
                }
            )
    if len(graph["hierarchy"]) > 1:
        graph["warnings"].append(
            "Source-scoped nets are preserved. Identical labels in different source groups are not electrical equivalence; no missing cross-source links are inferred."
        )
    return finish(graph, raw, encoding, "json")


def sexpr(text):
    """Bounded iterative S-expression parser; never evaluates the input."""
    stack, roots = [], []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            node = []
            (stack[-1] if stack else roots).append(node)
            stack.append(node)
            i += 1
            if len(stack) > 256:
                raise NetlistError("EDIF nesting exceeds 256 levels.")
        elif ch == ")":
            if not stack:
                raise NetlistError("Unmatched EDIF closing parenthesis.")
            stack.pop()
            i += 1
        else:
            if not stack:
                raise NetlistError("Unexpected text outside the EDIF root.")
            if ch == '"':
                i += 1
                value = []
                while i < len(text) and text[i] != '"':
                    value.append(text[i])
                    i += 1
                if i == len(text):
                    raise NetlistError("Unterminated EDIF string.")
                i += 1
                token = "".join(value)
                token = re.sub(
                    r"%([0-9 ]+)%",
                    lambda m: (
                        "".join(chr(int(n)) for n in m[1].split())
                        if all(0 <= int(n) <= 255 for n in m[1].split())
                        else m[0]
                    ),
                    token,
                )
            else:
                start = i
                while i < len(text) and not text[i].isspace() and text[i] not in '()"':
                    i += 1
                token = text[start:i]
            stack[-1].append(token)
    if stack or len(roots) != 1:
        raise NetlistError("EDIF requires one balanced root expression.")
    return roots[0]


def children(node, keyword):
    return [
        v
        for v in node
        if isinstance(v, list) and v and str(v[0]).lower() == keyword.lower()
    ]


def child(node, keyword, required=False):
    found = children(node, keyword)
    if len(found) > 1 or (required and not found):
        raise NetlistError(f"EDIF expects one {keyword} expression.")
    return found[0] if found else None


def name(value):
    if isinstance(value, str):
        return value, value
    if (
        isinstance(value, list)
        and len(value) == 3
        and str(value[0]).lower() == "rename"
    ):
        return scalar(value[1], "EDIF internal identifier"), scalar(
            value[2], "EDIF display name"
        )
    raise NetlistError(
        "Unsupported EDIF name construct (arrays/members are not yet supported)."
    )


def properties(node):
    result = {}
    for p in children(node, "property"):
        if len(p) < 3:
            raise NetlistError("Malformed EDIF property.")
        key = name(p[1])[1]
        val = p[2]
        if (
            isinstance(val, list)
            and len(val) == 2
            and str(val[0]).lower() in ("string", "integer", "number")
        ):
            result[key] = val[1]
    return result


def parse_edif(raw, *, max_bytes=MAX_NETLIST_BYTES):
    text, encoding = decode(raw, max_bytes=max_bytes)
    # Some PCB exporters write inch marks as unescaped quotes inside a single
    # Property/String line. Normalize only that bounded scalar form; no nets or
    # instance declarations are rewritten. Reject embedded structural forms.
    repaired = []
    lines = text.splitlines()
    pattern = re.compile(
        r'^(\s*\(Property\s+(?:[^\s()]+|\(rename\s+[^\s()]+\s+"[^"]*"\))\s+\(String\s+")(.*)("\s*\)\s*\)\s*)$',
        re.I,
    )
    for index, line in enumerate(lines):
        match = pattern.fullmatch(line)
        if match and '"' in match[2]:
            if re.search(r"\)\s*\(", match[2]):
                raise NetlistError(
                    "Ambiguous structure inside a malformed EDIF property string."
                )
            lines[index] = match[1] + match[2].replace('"', "%34%") + match[3]
            repaired.append(index + 1)
    root = sexpr("\n".join(lines))
    if not root or str(root[0]).lower() != "edif":
        raise NetlistError("Expected an EDIF root.")
    version = child(root, "edifVersion", True)
    if version[1:] != ["2", "0", "0"]:
        raise NetlistError("Supported EDIF version is 2 0 0 NETLIST.")
    cells, repeated_views = {}, []
    for library in children(root, "library") + children(root, "external"):
        lib = name(library[1])[0]
        for cell in children(library, "cell"):
            cid = name(cell[1])[0]
            for view in children(cell, "view"):
                key = (lib.casefold(), cid.casefold(), name(view[1])[0].casefold())
                if key in cells:
                    if cells[key] != view:
                        raise NetlistError(
                            "Conflicting duplicate EDIF library/cell/view."
                        )
                    repeated_views.append(key)
                    continue
                cells[key] = view
    design = child(root, "design", True)
    top = child(design, "cellRef", True)
    lib = name(child(top, "libraryRef", True)[1])[0]
    candidates = [
        (k, v)
        for k, v in cells.items()
        if k[:2] == (lib.casefold(), name(top[1])[0].casefold())
    ]
    if len(candidates) != 1:
        raise NetlistError("Top EDIF design requires one unambiguous NETLIST view.")
    key, view = candidates[0]
    graph = {
        "components": {},
        "nets": {},
        "warnings": [],
        "unconnected_pins": [],
        "design": {"name": name(design[1])[1]},
        "hierarchy": [],
    }
    if repeated_views:
        graph["warnings"].append(
            f"Ignored {len(repeated_views)} structurally identical repeated EDIF library/cell/view definitions; conflicting definitions remain errors. No connectivity declarations were changed."
        )
    if repaired:
        graph["warnings"].append(
            f"Normalized unescaped quotes in {len(repaired)} scalar EDIF Property/String lines; original file retained. No connectivity declarations were changed."
        )
        graph["property_string_repairs"] = repaired
    assignments, instances = {}, {}
    contents = child(view, "contents", True)
    kind = child(view, "viewType", True)
    if str(kind[1]).lower() != "netlist":
        raise NetlistError("Only EDIF NETLIST views are supported.")
    graph["hierarchy"].append(
        {"library": key[0], "cell": key[1], "view": key[2], "path": "/"}
    )
    # This first adapter handles flat PCB NETLIST views. Reject nested designs rather
    # than silently treating a module interface as physical component pins.
    for instance in children(contents, "instance"):
        iid, display = name(instance[1])
        props = properties(instance)
        designator = child(instance, "designator")
        ref = scalar(designator[1], "EDIF designator") if designator else display
        if iid.casefold() in instances or ref in graph["components"]:
            raise NetlistError("Duplicate EDIF instance or designator.")
        vr = child(instance, "viewRef", True)
        cr = child(vr, "cellRef", True)
        lr = child(cr, "libraryRef")
        instance_key = (
            (name(lr[1])[0] if lr else key[0]).casefold(),
            name(cr[1])[0].casefold(),
            name(vr[1])[0].casefold(),
        )
        target = cells.get(instance_key)
        if target is None:
            raise NetlistError(
                "EDIF instance refers to an undefined library/cell/view."
            )
        if child(target, "contents"):
            raise NetlistError(
                "Hierarchical EDIF contents are not supported yet; export a flat PCB NETLIST. No hierarchy was silently flattened."
            )
        info = metadata(props)
        normalized = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in props.items()}
        value = str(normalized.get("comment", normalized.get("value", ""))).strip()
        graph["components"][ref] = {
            "ref": ref,
            "original_ref": ref,
            "value": "" if value == "~" else value,
            "footprint": str(normalized.get("footprint", "")),
            "source_component_id": iid,
            "library": {"name": instance_key[0], "part": name(cr[1])[1]},
            **info,
        }
        # Preserve source organization independently of electrical hierarchy.
        # PhysicalPath is an exported hint, not a functional isolation boundary.
        for source_key, field in (
            ("physicalpath", "source_path"),
            ("uniqueid", "source_uid"),
        ):
            if str(normalized.get(source_key, "")).strip():
                graph["components"][ref][field] = str(normalized[source_key])
        ports = {}
        interface = child(target, "interface", True)
        for port in children(interface, "port"):
            pid, number = name(port[1])
            direction = child(port, "direction")
            if pid.casefold() in ports:
                raise NetlistError("Duplicate EDIF component port.")
            ports[pid.casefold()] = {
                "pin": number,
                "name": number,
                "type": str(direction[1]) if direction else "unknown",
            }
        instances[iid.casefold()] = (ref, ports)
    if children(contents, "netBundle") or children(contents, "instanceList"):
        raise NetlistError("EDIF bundles/instance lists are not supported.")
    net_names = {}
    for n in children(contents, "net"):
        native, display = name(n[1])
        if native.casefold() in net_names:
            if display in net_names[native.casefold()]:
                raise NetlistError(
                    f"Duplicate EDIF net definition: {native} ({display})."
                )
            graph["warnings"].append(
                f"EDIF identifier collision {native}: distinct renamed net definitions retained separately, never merged. Only direct joined connectivity is supported."
            )
        net_names.setdefault(native.casefold(), set()).add(display)
        nid = f"{len(graph['nets']) + 1:05d}"
        net = {"id": nid, "name": display, "source_net_id": native, "pins": []}
        joined = child(n, "joined", True)
        for port in joined[1:]:
            if not isinstance(port, list) or str(port[0]).lower() != "portref":
                raise NetlistError("Unsupported EDIF joined expression.")
            ir = child(port, "instanceRef")
            if not ir or len(ir) != 2:
                raise NetlistError(
                    "Top-level/hierarchical EDIF port references are not supported in a flat PCB netlist."
                )
            instance = instances.get(name(ir[1])[0].casefold())
            if instance is None:
                raise NetlistError("EDIF net refers to an unknown instance.")
            ref, ports = instance
            pin = ports.get(name(port[1])[0].casefold())
            if pin is None:
                raise NetlistError("EDIF net refers to an undefined component port.")
            if (ref, pin["pin"]) in assignments:
                raise NetlistError("EDIF physical pin assigned more than once.")
            assignments[ref, pin["pin"]] = nid
            net["pins"].append(
                {"ref": ref, **pin, "value": graph["components"][ref]["value"]}
            )
        graph["nets"][nid] = net
    for ref, ports in instances.values():
        for p in ports.values():
            if (ref, p["pin"]) not in assignments:
                graph["unconnected_pins"].append(
                    {"ref": ref, **p, "status": "not_in_joined_nets"}
                )
    groups = {}
    for ref, c in graph["components"].items():
        if c.get("source_path"):
            groups.setdefault(c["source_path"], []).append(ref)
    if groups:
        graph["source_groups"] = [
            {
                "path": path,
                "refs": sorted(refs),
                "provenance": "EDIF instance PhysicalPath; exported organization, not electrical isolation",
            }
            for path, refs in sorted(groups.items())
        ]
    graph["warnings"].append(
        "EDIF port identifiers and directions are preserved as exported; a physical pin number alone does not establish its electrical function. Electrical contents are flat. Exported PhysicalPath groups, when present, are source-organization hints and do not establish functional isolation."
    )
    return finish(graph, raw, encoding, "edif")
