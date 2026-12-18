"""Bounded graph evidence with explicit boundaries; independent of source format.

Electrical IDs are never merged. Large fanout is a traversal boundary, not proof
of a power rail or permission to infer absent wiring. Exported groups are hints.
"""

import re
from collections import defaultdict
from copy import deepcopy

SCOPE_RULES = """This task uses bounded connectivity evidence. Net IDs and included pin triples
are original source connections. Nets marked partial have additional endpoints;
those omitted endpoints are not disconnected. Boundary components may have only
some of their pins supplied. Source groups are exported organization hints, not
functional isolation or independent net namespaces. Do not infer absence, supply
origin, feedback closure or interface compatibility from an omitted connection.
Record unresolved boundary-dependent checks as limitations. Only cite triples
in valid_connections. The full source graph remains the authority for validation.
"""


def focused_context(
    graph,
    refs,
    aliases,
    *,
    fanout_limit=12,
    support_hops=2,
    support_limit=64,
    boundary_limit=None,
    include_refs=(),
    include_nets=(),
):
    """Return complete target pin inventories and bounded surrounding evidence.

    Explicit targets/expansions are never silently truncated. Support discovery
    follows small nets through discrete parts, not through other ICs/connectors.
    Large nets retain local pins plus declared omission counts and small samples.
    """
    if (
        fanout_limit < 2
        or support_hops < 0
        or support_limit < 0
        or (boundary_limit is not None and boundary_limit < 0)
    ):
        raise ValueError("Invalid context traversal limits.")
    targets = list(dict.fromkeys(refs))
    extra = set(include_refs)
    requested_nets = set(include_nets)
    if not set(targets) | extra <= graph["components"].keys():
        raise ValueError("Unknown context component.")
    if not requested_nets <= graph["nets"].keys():
        raise ValueError("Unknown context net.")
    by_ref = defaultdict(set)
    for nid, net in graph["nets"].items():
        for p in net["pins"]:
            by_ref[p["ref"]].add(nid)
    fanout = {
        nid: len({p["ref"] for p in n["pins"]}) for nid, n in graph["nets"].items()
    }
    # A full-net request explicitly crosses the normal context boundary.
    explicit = (
        set(targets)
        | extra
        | {p["ref"] for nid in requested_nets for p in graph["nets"][nid]["pins"]}
    )
    local = set(explicit)
    frontier = set(local)
    deferred = set()
    for _ in range(support_hops):
        candidates = set()
        for ref in frontier:
            for nid in by_ref[ref]:
                if fanout[nid] >= fanout_limit and nid not in requested_nets:
                    continue
                for p in graph["nets"][nid]["pins"]:
                    other = p["ref"]
                    c = graph["components"][other]
                    if re.fullmatch(
                        r"(?:R|C|L|FB|D|Q)\d+", c.get("original_ref", other), re.I
                    ):
                        candidates.add(other)
        candidates -= local
        remaining = max(0, support_limit - len(local - explicit))
        added = set(sorted(candidates)[:remaining])
        deferred.update(candidates - added)
        local.update(added)
        frontier = added
        if not frontier:
            break
    selected_nets = {nid for ref in local for nid in by_ref[ref]} | requested_nets
    # Small-net endpoints are explicit boundary components; do not follow their
    # remaining pins until a caller requests expansion.
    endpoints = {
        p["ref"]
        for nid in selected_nets
        if fanout[nid] < fanout_limit or nid in requested_nets
        for p in graph["nets"][nid]["pins"]
    }
    if boundary_limit is not None:
        endpoints = set(sorted(endpoints - local)[:boundary_limit])
    shown = local | endpoints
    nets = {}
    boundaries = []
    for nid in sorted(selected_nets):
        n = graph["nets"][nid]
        pins = [
            p
            for p in n["pins"]
            if p["ref"] in local
            or (p["ref"] in shown and fanout[nid] < fanout_limit)
            or nid in requested_nets
        ]
        omitted = [p for p in n["pins"] if p not in pins]
        nets[nid] = {
            **deepcopy(n),
            "pins": deepcopy(pins),
            "pin_coverage": "partial" if omitted else "complete",
            "source_pin_count": len(n["pins"]),
            "omitted_pin_count": len(omitted),
        }
        if omitted:
            boundaries.append(
                {
                    "net_id": nid,
                    "name": n["name"],
                    "omitted_pin_count": len(omitted),
                    "omitted_component_count": len({p["ref"] for p in omitted}),
                    "endpoint_samples": [
                        {"ref": p["ref"], "pin": p["pin"]} for p in omitted[:4]
                    ],
                    "samples_complete": len(omitted) <= 4,
                    "reason": (
                        "high_fanout_traversal_boundary"
                        if fanout[nid] >= fanout_limit
                        else "boundary_endpoint_budget"
                    ),
                }
            )
    supplied = defaultdict(set)
    for nid, n in nets.items():
        for p in n["pins"]:
            supplied[p["ref"]].add((p["pin"], nid))
    inventory = {
        ref: {
            "complete": supplied[ref]
            == {
                (p["pin"], nid)
                for nid in by_ref[ref]
                for p in graph["nets"][nid]["pins"]
                if p["ref"] == ref
            },
            "source_connected_pin_count": sum(
                p["ref"] == ref
                for nid in by_ref[ref]
                for p in graph["nets"][nid]["pins"]
            ),
            "supplied_connected_pin_count": len(supplied[ref]),
        }
        for ref in sorted(shown)
    }
    context = {
        "target_refs": targets,
        "components": {r: deepcopy(graph["components"][r]) for r in sorted(shown)},
        "nets": nets,
        "aliases": {nid: v for nid, v in aliases.items() if nid in nets},
        "boundary_nets": boundaries,
        "component_pin_coverage": inventory,
        "unconnected_pins": [
            deepcopy(p) for p in graph.get("unconnected_pins", []) if p["ref"] in local
        ],
        "scope": {
            "mode": "bounded",
            "local_refs": sorted(local),
            "boundary_refs": sorted(shown - local),
            "fanout_limit": fanout_limit,
            "support_hops": support_hops,
            "support_limit": support_limit,
            **(
                {"boundary_limit": boundary_limit} if boundary_limit is not None else {}
            ),
            "deferred_support_refs": sorted(deferred - local),
            "requested_refs": sorted(extra),
            "requested_nets": sorted(requested_nets),
            "omitted_components": len(graph["components"]) - len(shown),
            "rule": "Omission is not absence. Explicit targets and requested expansions are never dropped.",
        },
    }
    groups = graph.get("source_groups", [])
    context["source_groups"] = [
        {
            "path": g["path"],
            "source_component_count": len(g["refs"]),
            "included_refs": sorted(set(g["refs"]) & shown),
            "provenance": g.get("provenance", "exported source group"),
        }
        for g in groups
        if set(g["refs"]) & local
    ]
    from .profiles import electrical_facts

    context["electrical_facts"] = electrical_facts(
        {"components": context["components"], "nets": nets}
    )
    context["electrical_facts"]["coverage"] = (
        "Scoped positive facts; equivalence paths outside the packet may be omitted."
    )
    return context


def expand_context(graph, context, *, refs=(), net_ids=()):
    """Read-only expansion primitive. Caller/provider wiring is a separate concern."""
    s = context["scope"]
    aliases = context.get("aliases", {})
    return focused_context(
        graph,
        context["target_refs"],
        aliases,
        fanout_limit=s["fanout_limit"],
        support_hops=s["support_hops"],
        support_limit=s["support_limit"],
        boundary_limit=s.get("boundary_limit"),
        include_refs=set(s["requested_refs"]) | set(refs),
        include_nets=set(s["requested_nets"]) | set(net_ids),
    )
