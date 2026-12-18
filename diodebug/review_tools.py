"""Read-only graph, document and procedure evidence tools."""

import hashlib
import json
import re

PROCEDURES = {
    "general": "Every target: identity, connectivity, evidence and uncertainty.",
    "regulator": "Power conversion, buck, feedback and enable/support networks.",
    "ethernet": "PHY power domains, clock, reset, straps and reserved pins.",
    "analog": "Op-amp feedback, ADC references and analog operating constraints.",
}


def spec(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


DOCUMENT_TOOLS = [
    spec(
        "document_search",
        "Search supplied PDF page text; return ranked excerpts with exact document IDs and physical pages. Image-only text is not searchable.",
        {
            "query": {"type": "string", "minLength": 1, "maxLength": 200},
            "document_id": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        ("query",),
    ),
    spec(
        "document_page",
        "Read a physical PDF page text in chunks. The image path is available for package diagrams or image-only pages.",
        {
            "document_id": {"type": "string"},
            "page": {"type": "integer", "minimum": 1},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 12000},
        },
        ("document_id", "page"),
    ),
    spec(
        "procedure_list",
        "List trusted versioned review procedures; select only those applicable to the task.",
        {},
    ),
    spec(
        "procedure",
        "Load one trusted review procedure. These are generic check instructions, not circuit evidence.",
        {"procedure_id": {"type": "string", "enum": list(PROCEDURES)}},
        ("procedure_id",),
    ),
]

TOOLS = [
    {
        "name": "component",
        "description": "Exact component metadata, connected pins and explicitly unconnected declared pins; paginate pins.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 80},
            },
            "required": ["ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "net",
        "description": "Exact exported endpoints on a canonical net ID, with component values; paginate all endpoints, including rails.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 80},
            },
            "required": ["net_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "neighborhood",
        "description": "One-hop connection view around up to eight components. Nets with over 20 endpoints show target endpoints only and explicit omitted counts; use net to inspect remaining rail endpoints. No electrical diagnosis or inferred pin roles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 8,
                },
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 80},
            },
            "required": ["refs"],
            "additionalProperties": False,
        },
    },
]


class GraphViews:
    def __init__(self, graph):
        self.graph = graph
        self.digest = hashlib.sha256(
            json.dumps(graph, sort_keys=True).encode()
        ).hexdigest()
        self.by_ref = {r: [] for r in graph["components"]}
        for nid, n in graph["nets"].items():
            for p in n["pins"]:
                self.by_ref[p["ref"]].append(
                    {
                        "ref": p["ref"],
                        "pin": p["pin"],
                        "net_id": nid,
                        "net_name": n["name"],
                    }
                )

    def query(self, name, args):
        spec = next((t for t in TOOLS if t["name"] == name), None)
        if spec is None:
            raise ValueError("Unknown graph tool")
        schema = spec["inputSchema"]
        if (
            not isinstance(args, dict)
            or not set(schema["required"]) <= set(args)
            or set(args) - set(schema["properties"])
        ):
            raise ValueError("Missing or unexpected arguments")
        for key, value in args.items():
            if key in ("offset", "limit"):
                if (
                    type(value) is not int
                    or value < (0 if key == "offset" else 1)
                    or (key == "limit" and value > 80)
                ):
                    raise ValueError("Invalid pagination")
            elif key == "refs":
                if (
                    not isinstance(value, list)
                    or not 1 <= len(value) <= 8
                    or not all(isinstance(r, str) for r in value)
                ):
                    raise ValueError(
                        "refs must contain one to eight literal references"
                    )
            elif not isinstance(value, str):
                raise ValueError("Expected literal string identifier")
        offset, limit = args.get("offset", 0), args.get("limit", 40)
        g = self.graph
        result = {
            "graph_sha256": self.digest,
            "scope": "Exported connectivity only; no verified physical pin functions or operating requirements are inferred.",
        }
        if name == "component":
            ref = args["ref"]
            if ref not in self.by_ref:
                raise ValueError("Unknown component reference")
            rows = self.by_ref[ref]
            result.update(
                component=g["components"][ref],
                unconnected_pins=[
                    p for p in g.get("unconnected_pins", []) if p["ref"] == ref
                ],
            )
        elif name == "net":
            nid = args["net_id"]
            if nid not in g["nets"]:
                raise ValueError(
                    "Unknown canonical net ID; use the IDs in the supplied graph"
                )
            n = g["nets"][nid]
            rows = [
                {
                    "ref": p["ref"],
                    "pin": p["pin"],
                    "net_id": nid,
                    "net_name": n["name"],
                    "value": g["components"][p["ref"]].get("value", ""),
                    "part_number": g["components"][p["ref"]].get("part_number", ""),
                }
                for p in n["pins"]
            ]
        else:
            refs = set(args["refs"])
            if not refs <= set(self.by_ref):
                raise ValueError("Unknown component reference")
            ids = {row["net_id"] for r in refs for row in self.by_ref[r]}
            rows, boundaries = [], []
            for nid in sorted(ids):
                n = g["nets"][nid]
                selected = (
                    [p for p in n["pins"] if p["ref"] in refs]
                    if len(n["pins"]) > 20
                    else n["pins"]
                )
                boundaries.append(
                    {
                        "net_id": nid,
                        "name": n["name"],
                        "exported_endpoint_count": len(n["pins"]),
                        "omitted_by_fanout_rule": len(n["pins"]) - len(selected),
                    }
                )
                rows.extend(
                    {
                        "ref": p["ref"],
                        "pin": p["pin"],
                        "net_id": nid,
                        "net_name": n["name"],
                    }
                    for p in selected
                )
            result.update(target_refs=sorted(refs), net_boundaries=boundaries)
        rows = sorted(rows, key=lambda r: (r["ref"], r["pin"], r["net_id"]))
        page = rows[offset : offset + limit]
        result.update(
            connections=page,
            total_connections=len(rows),
            offset=offset,
            next_offset=offset + limit if offset + limit < len(rows) else None,
            truncated=offset + len(page) < len(rows),
        )
        if name == "neighborhood":
            result["components"] = {
                r: g["components"][r]
                for r in sorted({p["ref"] for p in page} | set(args["refs"]))
            }
        return result


class EvidenceTools:
    def __init__(self, manifest):
        self.graph = GraphViews(manifest["graph"])
        self.procedures = manifest["procedures"]
        self.pages = {
            (d["document_id"], p["page"]): {**p, "part_number": d["part_number"]}
            for d in manifest["documents"]
            for p in d["pages"]
        }
        self.search_text = {k: p["text"].casefold() for k, p in self.pages.items()}
        self.index = {}
        for key, text in self.search_text.items():
            for word in set(re.findall(r"[\w.+-]+", text)):
                self.index.setdefault(word, set()).add(key)
        self.budget = manifest["budget"]
        self.calls = 0

    def query(self, name, args):
        self.calls += 1
        if self.calls > self.budget:
            raise ValueError(
                "Evidence tool-call budget exhausted; finish with unresolved checks in limitations."
            )
        definition = next(
            (t for t in TOOLS + DOCUMENT_TOOLS if t["name"] == name), None
        )
        if not definition or not isinstance(args, dict):
            raise ValueError("Unknown tool or invalid arguments")
        schema = definition["inputSchema"]
        if set(args) - set(schema["properties"]) or not set(schema["required"]) <= set(
            args
        ):
            raise ValueError("Missing or unexpected tool arguments")
        for k, value in args.items():
            rule = schema["properties"][k]
            if rule["type"] == "integer" and (
                type(value) is not int
                or value < rule.get("minimum", 0)
                or value > rule.get("maximum", 10**9)
            ):
                raise ValueError("Invalid integer argument")
            if rule["type"] == "string" and (
                not isinstance(value, str)
                or not rule.get("minLength", 0)
                <= len(value)
                <= rule.get("maxLength", 1000)
            ):
                raise ValueError("Invalid string argument")
        if name in {t["name"] for t in TOOLS}:
            return self.graph.query(name, args)
        if name == "procedure_list":
            return {
                "procedures": [
                    {
                        "procedure_id": k,
                        **{f: v[f] for f in ("description", "sha256", "version")},
                    }
                    for k, v in self.procedures.items()
                ]
            }
        if name == "procedure":
            if args["procedure_id"] not in self.procedures:
                raise ValueError("Unknown procedure")
            return {
                "procedure_id": args["procedure_id"],
                **self.procedures[args["procedure_id"]],
            }
        if name == "document_page":
            key = (args["document_id"], args["page"])
            if key not in self.pages:
                raise ValueError("Unknown document or physical page")
            p = self.pages[key]
            offset = args.get("offset", 0)
            limit = args.get("limit", 8000)
            end = min(len(p["text"]), offset + limit)
            return {
                "document_id": key[0],
                "page": key[1],
                "text": p["text"][offset:end],
                "image": p["image"],
                "text_characters": len(p["text"]),
                "offset": offset,
                "next_offset": end if end < len(p["text"]) else None,
                "limitation": "Extracted text may omit diagrams; inspect the supplied image when required.",
            }
        terms = set(re.findall(r"[\w.+-]+", args["query"].casefold()))
        if not terms:
            raise ValueError("Search requires literal words")
        doc = args.get("document_id")
        if doc is not None and doc not in {k[0] for k in self.pages}:
            raise ValueError("Unknown document")
        candidates = set().union(*(self.index.get(t, set()) for t in terms))
        scored = sorted(
            (
                (sum(t in self.search_text[k] for t in terms), k)
                for k in candidates
                if doc is None or k[0] == doc
            ),
            key=lambda r: (-r[0], r[1]),
        )
        hits = []
        for score, key in scored[: args.get("limit", 5)]:
            p = self.pages[key]
            text = p["text"]
            pos = min(
                (
                    self.search_text[key].find(t)
                    for t in terms
                    if t in self.search_text[key]
                ),
                default=0,
            )
            start = max(0, pos - 120)
            end = min(len(text), start + 700)
            hits.append(
                {
                    "document_id": key[0],
                    "page": key[1],
                    "matched_terms": score,
                    "excerpt": text[start:end],
                    "excerpt_offset": start,
                    "text_characters": len(text),
                }
            )
        return {
            "hits": hits,
            "matching_pages": len(scored),
            "returned_pages": len(hits),
            "search_semantics": "Rank by literal query-word coverage; partial matches allowed. Excerpts are not complete pages.",
            "limitation": "No hit is not proof of no requirement; image-only diagrams are not searched.",
        }
