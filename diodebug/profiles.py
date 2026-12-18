import re

from .confidence import CONFIDENCE_RULES
from .models import Alias, Part, Subsystem


def electrical_facts(graph):
    pins = {}
    for nid, net in graph["nets"].items():
        for pin in net["pins"]:
            pins.setdefault(pin["ref"], []).append(
                {"pin": pin["pin"], "name": pin["name"], "net_id": nid}
            )
    parent = {n: n for n in graph["nets"]}

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    bridges = []
    for ref, c in graph["components"].items():
        ends = pins.get(ref, [])
        if (
            re.match("^R\\d", c.get("original_ref", ref), re.I)
            and re.fullmatch("0(?:[.,]0+)?\\s*(?:R|Ω|Ω|ohms?)?", c["value"], re.I)
            and (len(ends) == 2)
        ):
            (a, b) = (p["net_id"] for p in ends)
            parent[root(a)] = root(b)
            bridges.append({"ref": ref, "net_ids": [a, b]})
    groups = {}
    for nid in parent:
        groups.setdefault(root(nid), []).append(nid)
    return {
        "component_pins": pins,
        "zero_ohm_bridges": bridges,
        "equivalent_net_groups": [sorted(g) for g in groups.values() if len(g) > 1],
        "rule": "Only explicit zero-ohm resistors establish equivalence. Other resistor, diode and transistor paths retain their electrical behavior.",
    }


def zero_ohm_aliases(graph):
    """Display aliases are derived from actual explicit zero-ohm bridges only."""
    aliases = []
    for bridge in electrical_facts(graph)["zero_ohm_bridges"]:
        ends = bridge["net_ids"]
        if ends[0] == ends[1]:
            continue

        def label_priority(nid):
            return (
                bool(re.match("^(?:Net|[RCDQ]\\d)", graph["nets"][nid]["name"], re.I)),
                nid,
            )

        (target, source) = sorted(ends, key=label_priority)
        if source not in {a.from_net for a in aliases}:
            aliases.append(
                Alias(from_net=source, to_net=target, via_component=bridge["ref"])
            )
    return aliases


GENERAL_CHECKS = """Review schematic connectivity and symbol/model pin assignments only. Exclude PCB layout.
Inspect applicable mechanisms independently, including supported Info observations:
- Verify each physical pin function against the exact ordering code and package, including
serial input/output directions, reference polarity, supply pins and optional control pins.
- Trace feedback paths, amplifier input polarity, transistor terminals and body diodes;
derive equations and units from actual nodes and values. Check selector and default states.
- Trace power sources, reverse-current paths, regulator controls and supply budgets.
- Compare protection clamp references and ratings with protected device supply limits.
- Check interface pull-ups, termination, interrupts and optional timing/temperature inputs.
Only apply checks to devices and interfaces actually present. Do not assume operating ranges,
load currents, firmware settings or a intended application from a rail name or component class.
Before claiming a floating supply or missing bypass capacitor, follow every actual connection
and explicit zero-ohm bridge. Exported pin names are not authoritative physical functions.
Ambiguous identities cannot support exact-variant claims. Name every affected instance.
Severity follows demonstrated circuit consequences: main-function failure may be Critical;
local subsystem malfunction Major; narrow optional-pin or margin observations may be Info.
Distinguish demonstrated faults, robustness risks and conditions requiring missing evidence.
Return each independently supported issue with exact connection and datasheet evidence.
"""

ABSENCE_RULES = """Absent-pin observations are allowed through absent_pins, never fake net IDs.
Each absent_pins entry must identify a real component in the supplied context and an expected datasheet pin,
using only its physical pin identifier (e.g. 9, not '9 S2'),
with its supplied document_id and physical PDF page. The complete export must contain no
connection for that ref/pin. Explain that absence in an export is not proof of a disconnected
physical pin. Use Info for optional-pin observations; claim a fault only when exact-part evidence
establishes that the connection is mandatory. Include datasheet_citations for the same evidence.
Do not use an absence observation to guess a different part's pinout.
"""

VERIFY_PROMPT = """Try to disprove each candidate schematic claim using the supplied full netlist,
electrical facts and assigned datasheets. Return one decision per source_id: retain when its
concrete mechanism is supported; reject only with a specific contradiction; uncertain when
needed evidence is missing. Check pin/package mapping, actual ground and zero-ohm supply paths,
unit conversions, other paths through passives, mux states and stated operating conditions.
Do not reject an observable Info-level optional-pin or robustness issue merely because it is
not a mandatory datasheet rule. Do not reject a correct source/drain or feedback-node diagnosis
merely because a body diode permits partial operation. Conversely, do not call a normal shared
SPI output bus contention without showing the actual driver/select mechanism. Ignore layout.
Do not invent part identities or supply ranges. Do not invent replacement findings or alter
source connection evidence. For uncertain claims state exactly what is missing.
"""


def documentation_targets(graph):
    """Exact exported semiconductor identities, excluding unspecified values."""
    return [
        ref
        for ref, c in graph["components"].items()
        if re.match(r"^(Q|D)\d", c.get("original_ref", ref), re.I)
        and c["value"].strip()
        and c["value"].strip().upper() not in ("N.C.", "NC", "DIODE", "TVS", "LED")
    ]


def extend_decomposition(
    graph, value, check_identity_conflicts=False, add_cross_subsystem=True
):
    existing = {p.ref for p in value.ics}
    for ref in documentation_targets(graph):
        if ref not in existing:
            value.ics.append(
                Part(
                    ref=ref,
                    part_number=graph["components"][ref]["value"],
                    manufacturer="",
                    identity_note="Identity copied literally from WireList; verify exact package.",
                    identity_ambiguous=False,
                )
            )
    # One deliberate cross-component pass supplements the model's decomposition.
    name = "Cross-subsystem connectivity review"
    if add_cross_subsystem and name not in {s.name for s in value.subsystems}:
        value.subsystems.append(
            Subsystem(
                name=name,
                refs=list(graph["components"]),
                purpose="Trace complete feedback, reference, source-switching and interface paths; check all selector states.",
            )
        )
    value.aliases = zero_ohm_aliases(graph)
    if check_identity_conflicts:
        for part in value.ics:
            c = graph["components"][part.ref]
            footprint = c["footprint"].strip().upper()
            # A named part in the footprint field is different from a geometry code.
            geometry = re.match(
                r"^(QFN|SOT|SON|SOP|SOIC|BGA|LQFP|TSSOP|TQFP|LFCSP|DIP|TO-|DO-|CAP|RES|IND)",
                footprint,
            )
            looks_like_part = re.fullmatch(r"[A-Z]+\d+[A-Z0-9_-]+", footprint)
            number = re.sub(r"[^A-Z0-9]", "", c["value"].upper().split("-")[0])
            if (
                number
                and looks_like_part
                and not geometry
                and number not in re.sub(r"[^A-Z0-9]", "", footprint)
            ):
                part.identity_ambiguous = True
                part.identity_note = f"Conflicting exported identity: value {c['value']} versus component-like footprint {c['footprint']}. Neither establishes the fitted variant; resolve before exact pin-function claims."


VERIFY_PROMPT += "\n" + CONFIDENCE_RULES
