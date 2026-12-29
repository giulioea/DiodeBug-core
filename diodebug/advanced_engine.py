"""Functional specialists, bounded interfaces and evidence-gated verification."""

import hashlib
import json

from .agent import run_agent
from .db import atomic_json, identifier
from .engine import (
    BASELINE_DECOMPOSE_PROMPT,
    REVIEW_PROMPT,
    prepare_decomposition,
    validate_consolidation,
    validate_findings,
)
from .evidence import ScopedEvidence
from .focused_context import SCOPE_RULES, focused_context
from .issue_grouping import group_issues
from .models import (
    BaselineDecomposition,
    Decomposition,
    EvidenceVerification,
    SpecialistReview,
)
from .profiles import (
    ABSENCE_RULES,
    GENERAL_CHECKS,
    VERIFY_PROMPT,
    electrical_facts,
    extend_decomposition,
)
from .provider import ProviderError
from .reports import write_report
from .specialists import (
    CONTRACT_RULES,
    VERIFY_RULES,
    assemble_report,
    contract,
    gate_decisions,
    interface_tasks,
    required_documents,
    unverified_parts,
)

PLANNING_RULES = """Return functional subsystems with their local support components.
Combine tightly coupled stages when shared signal, feedback or power paths require
joint review. Avoid duplicating one path under several names. Cover all components.
Source groups are hints, not electrical boundaries. Task purposes and circuit summary
are provisional hypotheses, never authoritative designer requirements. Explicit
user-supplied operating conditions are the only established design intent.
"""
INTENT_RULES = """Check planner hypotheses against actual wiring and exact documents.
Derive resistor ratios, feedback direction and alternative valid operating states
before declaring misplaced components. Unknown firmware, loads, intended values or
operating ranges remain unknown. Missing context is not a missing connection.
"""


class AdvancedEngine:
    def __init__(self, core):
        self.core = core
        self.store, self.provider, self.datasheets = (
            core.store,
            core.provider,
            core.datasheets,
        )

    def dispatch(self, tasks, units, execute, review):
        for task in tasks:
            execute(task)

    def specialist_system(self):
        return (
            REVIEW_PROMPT
            + "\n"
            + GENERAL_CHECKS
            + "\n"
            + ABSENCE_RULES
            + "\n"
            + SCOPE_RULES
            + "\n"
            + INTENT_RULES
            + "\n"
            + CONTRACT_RULES
        )

    def run(self, rid):
        store = self.store
        review = store.review(rid)
        graph = review["graph"]
        folder = store.folder(rid)
        self.core.stage(rid, "decomposition")
        if not review["decomposition"]:

            def prepare(value):
                result = Decomposition.model_validate(value.model_dump())
                extend_decomposition(graph, result, add_cross_subsystem=False)
                prepare_decomposition(graph, result, note_missing_support=False)
                return result

            planned = self.provider.call(
                review,
                "decomposition",
                BASELINE_DECOMPOSE_PROMPT + "\n" + PLANNING_RULES,
                {
                    "full_netlist": graph["text"],
                    "circuit_description": review["prompt"],
                    "source_groups": graph.get("source_groups", []),
                    "expected_component_refs": list(graph["components"]),
                },
                BaselineDecomposition,
                validator=prepare,
            )
            result = prepare(planned)
            with store.connect() as db:
                for part in result.ics:
                    db.execute(
                        "INSERT OR IGNORE INTO parts VALUES (?,?,?,?,'unresolved',NULL,?,?)",
                        (
                            rid,
                            part.ref,
                            part.part_number,
                            part.manufacturer,
                            part.identity_note,
                            part.identity_ambiguous,
                        ),
                    )
                for unit in result.subsystems:
                    db.execute(
                        "INSERT OR IGNORE INTO tasks VALUES (?,?, 'subsystem',?,?,'pending',NULL)",
                        (identifier(), rid, unit.name, json.dumps(unit.refs)),
                    )
                db.execute(
                    "UPDATE reviews SET decomposition=?,aliases=? WHERE id=?",
                    (
                        result.model_dump_json(),
                        json.dumps(
                            {
                                a.from_net: graph["nets"][a.to_net]["name"]
                                for a in result.aliases
                            }
                        ),
                        rid,
                    ),
                )
            atomic_json(folder / "decomposition.json", result.model_dump())
        review = store.review(rid)
        units_path = folder / "review-units.json"
        tasks = store.rows(
            "SELECT * FROM tasks WHERE review_id=? AND kind='subsystem' ORDER BY rowid",
            (rid,),
        )
        if not units_path.exists():
            units = {}
            for task in tasks:
                purpose = next(
                    u["purpose"]
                    for u in review["decomposition"]["subsystems"]
                    if u["name"] == task["name"]
                )
                units[task["id"]] = {
                    "purpose": purpose,
                    "task_contract": contract(graph, json.loads(task["refs"]), purpose),
                }
            interfaces, coverage = interface_tasks(graph, tasks)
            # File and database completion are idempotent after a process exit.
            for item in interfaces:
                tid = identifier()
                store.execute(
                    "INSERT OR IGNORE INTO tasks VALUES (?,?, 'interface',?,?,'pending',NULL)",
                    (tid, rid, item["name"], json.dumps(item["refs"])),
                )
                saved = store.rows(
                    "SELECT id FROM tasks WHERE review_id=? AND kind=? AND name=?",
                    (rid, "interface", item["name"]),
                )[0]["id"]
                units[saved] = {
                    **item,
                    "task_contract": contract(
                        graph, item["refs"], item["purpose"], item["boundary_net_ids"]
                    ),
                }
            atomic_json(
                folder / "interface-plan.json", {"tasks": interfaces, **coverage}
            )
            atomic_json(units_path, units)
        units = json.loads(units_path.read_text())
        docs = self.datasheets.for_review(rid)
        self.core.stage(rid, "datasheets")
        docs.prepare_parts(review)
        self.core.refresh_estimate(rid)
        parts = store.rows("SELECT * FROM parts WHERE review_id=?", (rid,))
        documents = {
            p["document_id"]: docs.document(p["document_id"])
            for p in parts
            if p["document_id"]
        }
        self.core.stage(rid, "reviews")
        errors = []
        tasks = store.rows(
            "SELECT * FROM tasks WHERE review_id=? ORDER BY rowid", (rid,)
        )

        def execute(task):
            if task["status"] == "completed":
                return
            self.provider.check_budget(review)
            unit = units[task["id"]]
            if task["kind"] == "interface" and any(
                store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"]
                != "completed"
                for tid in unit["prerequisite_task_ids"]
            ):
                return
            refs = json.loads(task["refs"])
            context = focused_context(
                graph,
                refs,
                review["aliases"],
                support_hops=0,
                support_limit=0,
                boundary_limit=8,
            )
            doc_refs = set(context["components"])
            task_docs = {
                p["document_id"]: documents[p["document_id"]]
                for p in parts
                if p["ref"] in doc_refs and p["document_id"]
            }
            key = "specialist:" + task["id"]
            evidence = ScopedEvidence(
                store,
                review,
                list(task_docs.values()),
                key,
                budget=review["settings"]["review_tool_calls"],
            )
            valid = {
                (p["ref"], p["pin"], nid)
                for nid, n in context["nets"].items()
                for p in n["pins"]
            }

            def validate(value):
                evidence.replay()
                supplied = valid | {
                    (c["ref"], c["pin"], c["net_id"]) for c in evidence.connections
                }
                checked_context = {
                    "nets": {c[2]: None for c in supplied},
                    "components": {
                        r: None for r in doc_refs | {c[0] for c in supplied}
                    },
                }
                validate_findings(
                    graph,
                    value.findings,
                    task_docs,
                    checked_context,
                    provided_connections=supplied,
                )
                expected = set(unit["task_contract"]["required_checks"])
                if (
                    len(value.checks) != len(expected)
                    or {c.check for c in value.checks} != expected
                ):
                    raise ValueError(
                        "Every required task check needs one explicit pass/fail/unknown result."
                    )
                missing = [
                    p["ref"]
                    for p in parts
                    if p["ref"] in refs
                    and (p["status"] != "resolved" or p["identity_ambiguous"])
                ]
                if missing:
                    for check in value.checks:
                        if check.status == "pass":
                            check.status = "unknown"
                            check.evidence += (
                                " Missing exact device documentation: "
                                + ", ".join(missing)
                            )
                return value

            if not store.execute(
                "UPDATE tasks SET status='running' WHERE id=? AND status='pending'",
                (task["id"],),
            ):
                return
            try:
                result = run_agent(
                    self.provider,
                    review,
                    key,
                    self.specialist_system(),
                    {
                        "task": {
                            "kind": task["kind"],
                            "name": task["name"],
                            "purpose": unit["purpose"],
                        },
                        "task_contract": unit["task_contract"],
                        "connectivity": context,
                        "valid_connections": [
                            {"ref": r, "pin": p, "net_id": n}
                            for r, p, n in sorted(valid)
                        ],
                        "circuit_description": review["prompt"],
                        "circuit_summary": review["decomposition"]["summary"],
                        "part_identities": [p for p in parts if p["ref"] in doc_refs],
                        "documents": [
                            {
                                "document_id": d["id"],
                                "part_number": d["part_number"],
                                "pages": d["pages"],
                            }
                            for d in task_docs.values()
                        ],
                        "tool_call_budget": evidence.budget,
                    },
                    SpecialistReview,
                    evidence,
                    validate,
                )
                validate(result)
                with store.connect() as db:
                    for finding in result.findings:
                        db.execute(
                            "INSERT INTO findings VALUES (?,?,?,?)",
                            (identifier(), rid, task["id"], finding.model_dump_json()),
                        )
                    db.execute(
                        "UPDATE tasks SET status='completed',result=? WHERE id=?",
                        (result.model_dump_json(), task["id"]),
                    )
            except ProviderError as exc:
                store.execute(
                    "UPDATE tasks SET status='pending' WHERE id=?", (task["id"],)
                )
                errors.append(str(exc))

        self.dispatch(tasks, units, execute, review)
        pending = store.rows(
            "SELECT name FROM tasks WHERE review_id=? AND status!='completed'", (rid,)
        )
        if pending:
            raise ProviderError(
                f"{len(pending)} review scopes need attention. Completed work is saved. "
                + (errors[0] if errors else "A prerequisite scope did not complete.")
            )
        self.core.stage(rid, "verification")
        sources = [
            {"id": r["id"], "task_id": r["task_id"], "data": json.loads(r["data"])}
            for r in store.rows(
                "SELECT f.* FROM findings f JOIN tasks t ON t.id=f.task_id WHERE f.review_id=? ORDER BY t.rowid,f.rowid",
                (rid,),
            )
        ]
        decisions, limitations = self.verify_sources(review, sources, parts, documents)
        self.core.stage(rid, "assembly")
        final = assemble_report(sources, decisions)
        try:
            final = group_issues(self.provider, review, final)
        except (ProviderError, ValueError):
            final.limitations.append(
                "Issue grouping did not complete. Similar findings may appear separately."
            )
        final.limitations.extend(limitations)
        if (folder / "interface-plan.json").exists():
            plan = json.loads((folder / "interface-plan.json").read_text())
            if plan["unassigned_cut_net_ids"]:
                final.limitations.append(
                    "Interface review coverage is bounded; unassigned cut nets: "
                    + ", ".join(plan["unassigned_cut_net_ids"])
                )
        validate_consolidation(graph, final, sources, documents)
        for f in final.findings:
            if (
                any(
                    d["decision"] == "uncertain"
                    for d in decisions
                    if d["source_id"] in f.source_ids
                )
                and f.confidence != "low"
            ):
                raise ValueError("Uncertain findings must remain low confidence.")
        store.update(rid, final=final.model_dump())
        write_report(store, rid)
        store.update(rid, status="completed", stage="completed", error=None)

    def verify_sources(self, review, sources, parts, documents):
        store = self.store
        rid = review["id"]
        graph = review["graph"]
        folder = store.folder(rid)
        decisions, limitations = [], []
        for offset in range(0, len(sources), 8):
            batch = sources[offset : offset + 8]
            requirements = {s["id"]: required_documents(s, parts) for s in batch}
            missing = {s["id"]: unverified_parts(s, parts) for s in batch}
            ids = sorted({did for ds in requirements.values() for did in ds})
            batch_docs = [documents[did] for did in ids]
            key = (
                "verification:"
                + hashlib.sha256(
                    json.dumps(batch, sort_keys=True).encode()
                ).hexdigest()[:24]
            )
            evidence = ScopedEvidence(
                store,
                review,
                batch_docs,
                key,
                budget=review["settings"]["review_tool_calls"],
            )

            def verify(value):
                evidence.replay()
                return gate_decisions(
                    value, batch, requirements, evidence.receipts, missing
                )

            try:
                checked = run_agent(
                    self.provider,
                    review,
                    key,
                    VERIFY_PROMPT + "\n" + VERIFY_RULES,
                    {
                        "full_netlist": graph["text"],
                        "circuit_description": review["prompt"],
                        "source_findings": batch,
                        "required_document_ids": requirements,
                        "unverified_parts": missing,
                        "part_identities": parts,
                        "documents": [
                            {
                                "document_id": d["id"],
                                "part_number": d["part_number"],
                                "pages": d["pages"],
                            }
                            for d in batch_docs
                        ],
                        "electrical_facts": electrical_facts(graph),
                        "tool_call_budget": evidence.budget,
                    },
                    EvidenceVerification,
                    evidence,
                    verify,
                )
                verify(checked)
                decisions.extend(d.model_dump() for d in checked.decisions)
                limitations.extend(checked.limitations)
            except ProviderError as exc:
                # A failed check is not evidence for retaining or rejecting a claim.
                decisions.extend(
                    {
                        "source_id": s["id"],
                        "decision": "uncertain",
                        "reason": "Verification did not complete: " + str(exc),
                        "exception_check": "Not established.",
                        "evidence": [],
                    }
                    for s in batch
                )
                limitations.append(
                    "A verification batch failed; affected claims remain low confidence."
                )
        atomic_json(
            folder / "verification.json",
            {"decisions": decisions, "limitations": limitations},
        )
        return decisions, limitations
