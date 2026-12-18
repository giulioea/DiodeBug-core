import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Part(StrictModel):
    ref: str
    part_number: str
    manufacturer: str
    identity_note: str
    identity_ambiguous: bool


class Subsystem(StrictModel):
    name: str
    refs: list[str] = Field(min_length=1)
    purpose: str


class ICReviewUnit(StrictModel):
    ref: str
    refs: list[str] = Field(min_length=1)
    purpose: str


class Alias(StrictModel):
    from_net: str
    to_net: str
    via_component: str


class Decomposition(StrictModel):
    summary: str
    ics: list[Part]
    ic_review_units: list[ICReviewUnit] = Field(default_factory=list)
    subsystems: list[Subsystem]
    aliases: list[Alias]
    limitations: list[str]


class BaselineDecomposition(StrictModel):
    """Circuit planning response for the standard workflow."""

    summary: str
    ics: list[Part]
    subsystems: list[Subsystem]
    aliases: list[Alias]
    limitations: list[str]


class DatasheetCitation(StrictModel):
    document_id: str
    page: int = Field(ge=1)
    evidence: str


class PinEvidence(StrictModel):
    ref: str
    pin: str
    net_id: str


class AbsentPinEvidence(StrictModel):
    ref: str
    pin: str = Field(pattern=r"^(?:[A-Za-z]*[0-9]+[A-Za-z]*|EP)$")
    document_id: str
    page: int = Field(ge=1)

    @field_validator("pin", mode="before")
    @classmethod
    def legacy_pin_label(cls, value):
        # Older persisted responses placed a function after the physical pin ID.
        if isinstance(value, str):
            match = re.fullmatch(r"([A-Za-z]*[0-9]+[A-Za-z]*|EP)\s+.+", value)
            if match:
                return match.group(1)
        return value


class Finding(StrictModel):
    title: str = Field(min_length=1)
    severity: Literal["Critical", "Major", "Minor", "Info"]
    confidence: Literal["high", "medium", "low"]
    evidence: str = Field(min_length=1)
    connections: list[PinEvidence]
    absent_pins: list[AbsentPinEvidence] = Field(default_factory=list)
    datasheet_citations: list[DatasheetCitation]
    recommendation: str = Field(min_length=1)
    web_datasheet_citations: list["WebDatasheetCitation"] = Field(default_factory=list)


class WebDatasheetCitation(StrictModel):
    url: str
    page: int | None = Field(default=None, ge=1)
    evidence: str = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def public_document_url(cls, value):
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or any(c.isspace() for c in value)
        ):
            raise ValueError(
                "Use a public HTTP(S) document URL without credentials or whitespace."
            )
        return value


class WebDocumentReview(StrictModel):
    ref: str
    part_number: str
    url: str | None
    package: str
    pages: list[int] = Field(default_factory=list)
    status: Literal["inspected", "unavailable", "identity_uncertain"]
    note: str


class TaskReview(StrictModel):
    summary: str
    findings: list[Finding] = Field(max_length=100)
    limitations: list[str]
    web_documents: list[WebDocumentReview] = Field(default_factory=list)


class CompletedCheck(StrictModel):
    check: str = Field(min_length=1)
    status: Literal["pass", "fail", "unknown"]
    evidence: str = Field(min_length=1)


class SpecialistReview(TaskReview):
    checks: list[CompletedCheck] = Field(min_length=1)


class VerificationEvidence(StrictModel):
    document_id: str
    page: int = Field(ge=1)
    quote: str = Field(min_length=12)
    role: Literal["support", "counterevidence", "applicability"]
    applicability: str = Field(min_length=1)


class EvidenceDecision(StrictModel):
    source_id: str
    decision: Literal["retain", "reject", "uncertain"]
    reason: str = Field(min_length=1)
    exception_check: str = Field(min_length=1)
    evidence: list[VerificationEvidence]


class EvidenceVerification(StrictModel):
    decisions: list[EvidenceDecision]
    limitations: list[str]


class ConsolidatedFinding(Finding):
    source_ids: list[str] = Field(min_length=1)


class Dismissal(StrictModel):
    source_id: str
    reason: str = Field(min_length=1)


class Consolidation(StrictModel):
    summary: str
    findings: list[ConsolidatedFinding]
    dismissed: list[Dismissal]
    limitations: list[str]


def response_schema(model):
    """Expose only PDF-backed citations in the local document workflow."""
    schema = model.model_json_schema()
    if not issubclass(model, (TaskReview, Consolidation)):
        return schema

    def restrict(node):
        if isinstance(node, list):
            for item in node:
                restrict(item)
        elif isinstance(node, dict):
            properties = node.get("properties", {})
            for key in ("web_datasheet_citations", "web_documents"):
                properties.pop(key, None)
                if key in node.get("required", []):
                    node["required"].remove(key)
            for child in node.values():
                restrict(child)

    restrict(schema)
    for key in ("WebDatasheetCitation", "WebDocumentReview"):
        schema.get("$defs", {}).pop(key, None)
    return schema
