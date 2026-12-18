import json
import sys

import pytest

from diodebug import __main__ as cli
from diodebug import __version__
from diodebug.models import BaselineDecomposition, Consolidation, TaskReview


def test_version(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["diodebug", "--version"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"diodebug {__version__}"


@pytest.mark.parametrize("engine_version", ["legacy", "specialist-v2"])
def test_local_api_review_without_hosted_schema(
    tmp_path, monkeypatch, capsys, engine_version
):
    class Provider:
        def __init__(self, settings, store):
            self.settings, self.store = settings, store
            tables = store.rows("SELECT name FROM sqlite_master WHERE type='table'")
            assert {"users", "sessions", "beta_spend", "product_events"}.isdisjoint(
                {table["name"] for table in tables}
            )

        def ready(self):
            return True

        def model_info(self, model, **kwargs):
            return {
                "id": model,
                "pricing": {"prompt": ".000001", "completion": ".000001"},
                "checked_at": "offline",
                "stale": False,
            }

        def check_budget(self, review):
            assert self.store.execution_seconds(review["id"]) >= 0

        def scrub(self, text):
            return text

        def call(
            self,
            review,
            key,
            system,
            payload,
            schema,
            documents=(),
            validator=None,
            **kwargs,
        ):
            if schema is BaselineDecomposition:
                value = schema(
                    summary="Test resistor",
                    ics=[],
                    aliases=[],
                    limitations=[],
                    subsystems=[
                        {"name": "Resistor", "refs": ["R1"], "purpose": "Check wiring"}
                    ],
                )
            elif schema is TaskReview:
                value = schema(summary="Reviewed", findings=[], limitations=[])
            elif schema is Consolidation:
                value = schema(
                    summary="No findings", findings=[], dismissed=[], limitations=[]
                )
            else:
                raise AssertionError(schema)
            if validator:
                validator(value)
            return value

        def step(self, review, key, request, validator):
            payload = json.loads(request["messages"][1]["content"])
            checks = [
                {"check": check, "status": "unknown", "evidence": "Synthetic fixture."}
                for check in payload["task_contract"]["required_checks"]
            ]
            response = {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "finish",
                                    "function": {
                                        "name": "finish",
                                        "arguments": json.dumps(
                                            {
                                                "summary": "Reviewed",
                                                "findings": [],
                                                "limitations": [],
                                                "checks": checks,
                                            }
                                        ),
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
            validator(response)
            return response

    source = tmp_path / "resistor.json"
    source.write_text(
        json.dumps(
            {
                "components": [{"id": "r", "ref": "R1", "value": "1k"}],
                "nets": [
                    {"id": "1", "connections": [{"component_id": "r", "pin": 1}]},
                    {"id": "2", "connections": [{"component_id": "r", "pin": 2}]},
                ],
            }
        )
    )
    output = tmp_path / "report"
    monkeypatch.setenv("DIODEBUG_ENGINE_VERSION", engine_version)
    monkeypatch.setenv("DIODEBUG_BACKEND", "openrouter")
    monkeypatch.setenv("DIODEBUG_ENABLED_BACKENDS", "openrouter")
    monkeypatch.setattr(cli, "Providers", Provider)
    monkeypatch.setattr(
        sys, "argv", ["diodebug", "review", str(source), "--output", str(output)]
    )
    cli.main()
    streams = capsys.readouterr()
    assert "Parsed 1 components, 2 nets." in streams.err
    assert str(output / "report.md") in streams.out
    assert "**Owner email:**" not in (output / "report.md").read_text()
    assert json.loads((output / "report.json").read_text())["findings"] == []
