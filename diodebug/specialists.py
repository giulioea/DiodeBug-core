"""Board-independent specialist contracts, interface scopes and evidence gates."""

import json
import re
from collections import defaultdict

from .system_map import interface_hint, label_kind

CONTRACT_RULES = """Follow task_contract. Return a checks entry for every required check,
with pass/fail/unknown and specific evidence or missing information. A pass requires
actual inspected evidence; scope coverage alone is not a pass. Load the relevant
procedure. Trace whole feedback paths, not isolated stages. For interface tasks,
query complete boundary nets when endpoint samples are incomplete. Labels and the
planner's inferred roles are hypotheses, not electrical requirements. Report
unknown conditions explicitly. Do not audit every boundary component independently.
"""

VERIFY_RULES = """Independently verify each supplied candidate, not a new board review.
Return one explicit retain/reject/uncertain decision per source_id. Inspect actual
wiring and exact part/package/variant requirements. For EACH candidate search its
required_document_ids for relevant requirements AND exceptions/alternative valid
states; retrieve the relevant pages with evidenceinspect. Do not merely repeat the
detector's citations. Include exact contiguous quotes from text returned in THIS
call's document_page or document_search results, with physical page, role and
applicability. Inspect all required documents before a definitive decision. Explain
the exception_check for each candidate even if no exception applies. Distinguish
unknown firmware/operating requirements from an established defect. No evidence or
budget => uncertain, not retain or reject. Counterevidence must actually refute the
claim in its applicable variant/state. Missing a requirement is not refutation.
Confidence/severity are not proof. Tool receipts are checked by code; availability
and earlier cached excerpts do not count as fresh inspection. Do not guess quotes.
"""


def contract(graph, refs, purpose, boundary_nets=()):
    targets = set(refs)
    boundary = [
        nid
        for nid, net in graph["nets"].items()
        if any(p["ref"] in targets for p in net["pins"])
        and any(p["ref"] not in targets for p in net["pins"])
    ]
    return {
        "objective": purpose,
        "target_refs": sorted(targets),
        "boundary_net_ids": sorted(set(boundary) | set(boundary_nets)),
        "required_checks": [
            "Exact device/package identity and source connectivity",
            "Applicable supply, signal, control and feedback requirements",
            "Interfaces to other scopes and alternative valid operating states",
        ],
        "unknowns_policy": "Unknown operating intent and missing evidence stay unknown.",
        "completion": "Account for every required check and every unresolved boundary.",
    }


def interface_tasks(graph, tasks, max_tasks=4, max_refs=24, max_nets=12):
    """Group exported cut nets by scope ownership. Explicitly account for every cap.

    Net labels rank work only; they neither merge nets nor establish pin functions.
    Return/ground-labelled cut nets remain excluded, with their IDs recorded.
    """
    owners = defaultdict(set)
    for task in tasks:
        for ref in json.loads(task["refs"]):
            owners[ref].add(task["id"])
    groups = defaultdict(list)
    excluded = []
    for nid, net in sorted(graph["nets"].items()):
        scope_ids = tuple(sorted(set().union(*(owners[p["ref"]] for p in net["pins"]))))
        if len(scope_ids) < 2:
            continue
        if label_kind(net["name"]) == "return_label":
            excluded.append(nid)
            continue
        groups[scope_ids].append(nid)

    def priority(nid):
        net = graph["nets"][nid]
        return (0 if label_kind(net["name"]) or interface_hint(net["name"]) else 1, nid)

    ordered = sorted(
        groups.items(), key=lambda item: (min(priority(n)[0] for n in item[1]), item[0])
    )
    selected, omitted = [], []
    for scope_ids, ids in ordered:
        ids = sorted(ids, key=priority)
        if len(selected) >= max_tasks:
            omitted.extend(ids)
            continue
        chosen = ids[:max_nets]
        omitted.extend(ids[max_nets:])
        refs = sorted({p["ref"] for nid in chosen for p in graph["nets"][nid]["pins"]})
        # Prioritize non-passive endpoints without claiming verified device roles.
        refs.sort(
            key=lambda r: (
                bool(
                    re.match(
                        r"^(?:R|C|L|TP)\d",
                        graph["components"][r].get("original_ref", r),
                        re.I,
                    )
                ),
                r,
            )
        )
        selected.append(
            {
                "kind": "interface",
                "name": f"Interface group {len(selected) + 1}",
                "refs": refs[:max_refs],
                "boundary_net_ids": chosen,
                "omitted_endpoint_refs": refs[max_refs:],
                "prerequisite_task_ids": list(scope_ids),
                "purpose": "Check cross-scope supply/signal/reference/control compatibility on the listed canonical nets; query omitted endpoints as needed.",
            }
        )
    return selected, {
        "unassigned_cut_net_ids": sorted(omitted),
        "excluded_return_net_ids": excluded,
        "note": "Bounded interface coverage; labels are unverified hints. Endpoint omissions require explicit net queries.",
    }


def required_documents(source, parts):
    refs = {
        c["ref"]
        for c in source["data"]["connections"] + source["data"].get("absent_pins", [])
    }
    return sorted(
        {c["document_id"] for c in source["data"]["datasheet_citations"]}
        | {c["document_id"] for c in source["data"].get("absent_pins", [])}
        | {p["document_id"] for p in parts if p["ref"] in refs and p["document_id"]}
    )


def unverified_parts(source, parts):
    refs = {
        c["ref"]
        for c in source["data"]["connections"] + source["data"].get("absent_pins", [])
    }
    return sorted(
        p["ref"]
        for p in parts
        if p["ref"] in refs
        and (
            p["status"] != "resolved"
            or not p["document_id"]
            or p.get("identity_ambiguous")
        )
    )


def gate_decisions(value, sources, requirements, receipts, missing_parts=None):
    """Exact fresh quote provenance is enforced; semantic correctness is not proved.

    Unsupported definitiveness becomes uncertain rather than silently passing or
    triggering an expensive retry. Forged IDs/quotes are invalid responses.
    """
    ids = [d.source_id for d in value.decisions]
    if len(ids) != len(set(ids)) or set(ids) != {s["id"] for s in sources}:
        raise ValueError("Verification must decide every supplied source exactly once.")

    def normalize(text):
        return " ".join(text.split())

    for decision in value.decisions:
        quoted = set()
        for evidence in decision.evidence:
            if not any(
                r["document_id"] == evidence.document_id
                and r["page"] == evidence.page
                and normalize(evidence.quote) in normalize(r["text"])
                for r in receipts
            ):
                raise ValueError(
                    "Verification quote lacks a matching fresh replayed document receipt."
                )
            quoted.add(evidence.document_id)
        missing = set(requirements[decision.source_id]) - quoted
        unverified = (missing_parts or {}).get(decision.source_id, [])
        appropriate = any(
            e.role
            == ("counterevidence" if decision.decision == "reject" else "support")
            for e in decision.evidence
        )
        if decision.decision != "uncertain" and (
            missing or unverified or not appropriate
        ):
            decision.decision = "uncertain"
            note = f"Evidence gate: missing quoted document IDs {sorted(missing)}; unverified part refs {unverified}; applicable decision evidence present: {appropriate}."
            decision.reason += " " + note
            value.limitations.append(f"{decision.source_id}: {note}")
    return value


def assemble_report(sources, decisions):
    """Compile accepted records and binding dispositions without model synthesis.

    Only identical effective finding data is combined. Semantic duplicates remain
    explicit; source evidence/recommendations are never invented or rewritten.
    """
    from .models import ConsolidatedFinding, Consolidation, Dismissal

    source_ids = [s["id"] for s in sources]
    decision_ids = [d["source_id"] for d in decisions]
    if (
        len(source_ids) != len(set(source_ids))
        or len(decision_ids) != len(set(decision_ids))
        or set(source_ids) != set(decision_ids)
    ):
        raise ValueError(
            "Report assembly requires one decision for every unique source."
        )
    by_id = {d["source_id"]: d for d in decisions}
    grouped, dismissed = {}, []
    for source in sources:
        decision = by_id[source["id"]]
        if decision["decision"] == "reject":
            dismissed.append(
                Dismissal(source_id=source["id"], reason=decision["reason"])
            )
            continue
        if decision["decision"] not in ("retain", "uncertain"):
            raise ValueError("Unknown report disposition.")
        finding = ConsolidatedFinding(**source["data"], source_ids=[source["id"]])
        if decision["decision"] == "uncertain":
            finding.confidence = "low"
        key = json.dumps(finding.model_dump(exclude={"source_ids"}), sort_keys=True)
        if key in grouped:
            grouped[key].source_ids.append(source["id"])
        else:
            grouped[key] = finding
    retained = sum(len(f.source_ids) for f in grouped.values())
    return Consolidation(
        summary=f"{retained} accepted source records retained in {len(grouped)} findings after verification dispositions. Overlapping reviews may describe the same physical mechanism.",
        findings=list(grouped.values()),
        dismissed=dismissed,
        limitations=[
            "Report assembly preserves accepted scoped-review statements. Only identical records are combined; semantic duplicates can remain. No model consolidation output is used."
        ],
    )
