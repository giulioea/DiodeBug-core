import pytest

from diodebug.issue_grouping import IssueGroups, group_issues, validate_groups
from diodebug.models import ConsolidatedFinding, Consolidation, Dismissal


def test_groups_preserve_source_evidence_and_unrelated_findings():
    def finding(source, pin, title, *, confidence="high", severity="Minor"):
        return ConsolidatedFinding(
            title=title,
            evidence=title,
            recommendation="Check the signal.",
            severity=severity,
            confidence=confidence,
            connections=[{"ref": "U1", "pin": pin, "net_id": "relay"}],
            datasheet_citations=[],
            source_ids=[source],
        )

    boot = finding("a", "1", "Relay may turn on at reset", severity="Major")
    button = finding("b", "2", "BOOT button shares relay control", confidence="low")
    unrelated = finding("c", "1", "Driver lacks coil suppression")
    dismissed = Dismissal(source_id="d", reason="Rejected during verification")
    report = Consolidation(
        summary="Three findings",
        findings=[boot, unrelated, button],
        dismissed=[dismissed],
        limitations=["Firmware timing unknown"],
    )

    class Provider:
        def call(self, review, key, prompt, payload, schema, *, validator):
            assert key == "issue-grouping"
            assert [item["index"] for item in payload["findings"]] == [1, 2, 3]
            value = schema(
                groups=[
                    {
                        "finding_indices": [3, 1],
                        "title": "Relay control shares the BOOT pin",
                        "evidence": "Reset and BOOT button affect the control input.",
                        "recommendation": "Move the signal to a dedicated pin.",
                    }
                ]
            )
            validator(value)
            return value

    result = group_issues(Provider(), {}, report)
    merged, separate = result.findings
    assert separate == unrelated
    assert merged.source_ids == ["a", "b"]
    assert merged.connections == boot.connections + button.connections
    assert merged.severity == "Major"
    assert merged.confidence == "low"
    assert result.dismissed == [dismissed]
    assert result.limitations == report.limitations


@pytest.mark.parametrize("indices", [[1, 1], [1, 3], [0, 2]])
def test_grouping_rejects_repeated_or_unknown_indices(indices):
    result = IssueGroups(
        groups=[
            {
                "finding_indices": indices,
                "title": "Title",
                "evidence": "Evidence",
                "recommendation": "Recommendation",
            }
        ]
    )
    with pytest.raises(ValueError, match="valid finding indices"):
        validate_groups(result, 2)
