"""Shared evidence-based confidence policy for schematic findings."""

CONFIDENCE_LEVELS = {
    "high": "Exact component/package and connectivity verified; applicable manufacturer requirements and failure conditions established; relevant exceptions checked. No unresolved assumption could invalidate the diagnosis.",
    "medium": "The mechanism has substantial evidence, but a consequential operating condition remains unverified. State the condition and make the diagnosis conditional on it.",
    "low": "A plausible concern with missing or conflicting evidence. Present it as requiring investigation and identify the information needed to resolve it.",
}

CONFIDENCE_DESCRIPTION = (
    "Confidence measures how strongly available evidence establishes this defect, "
    "not its severity, model certainty or a calibrated probability. "
    + " ".join(f"{level}: {meaning}" for level, meaning in CONFIDENCE_LEVELS.items())
)

CONFIDENCE_RULES = (
    CONFIDENCE_DESCRIPTION
    + """
Apply this rubric to every finding and every verification decision. Severity is the
consequence IF the diagnosis is true; a potentially Critical consequence does not
justify high confidence. Quotes, agreement between agents and successful tool calls
are not proof of applicability. Verify exact variant/package, actual connectivity,
applicable operating conditions and exceptions before assigning high confidence.
Unknown firmware, load, calibration or intended range must not become assumed facts.
Medium requires substantial support for a clearly stated conditional mechanism;
when essential identity, pin mapping, requirement or causal evidence is missing or
conflicting, use low rather than medium. Applicable counterevidence refuting the
claim requires rejection, not merely a lower confidence fault recommendation.
Within each finding's evidence text explicitly identify: Established facts;
Unverified assumptions; Exceptions/counterevidence checked; Confidence rationale;
Evidence that would change the verdict. Use 'none' only when justified. Put these
explanations in existing text fields, not extra schema fields. For verification,
use reason and exception_check where available; no established evidence means
uncertain, not retain or reject. A verifier's unresolved decision requires final
low confidence even if a detector originally chose medium or high. Consolidation
must preserve these qualifications and must not upgrade confidence merely by
merging duplicate claims. Do not invent numerical probabilities for these labels.
"""
)
