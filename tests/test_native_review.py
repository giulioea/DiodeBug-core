import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from diodebug import native_review as native
from diodebug.parser import parse_netlist
from diodebug.provider import ProviderError

REPORT = {"summary": "Reviewed.", "findings": [], "limitations": []}


@pytest.mark.parametrize("backend", ["antigravity", "codex"])
def test_local_cli_contract(backend, monkeypatch):
    monkeypatch.setattr(native.shutil, "which", lambda name: "/fake/" + name)
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-pass")
    monkeypatch.setenv("GEMINI_API_KEY", "do-not-pass")

    def fake_run(command, **options):
        assert not {"OPENAI_API_KEY", "GEMINI_API_KEY"} & options["env"].keys()
        if "login" in command:
            return CompletedProcess(command, 0, "", "Logged in using ChatGPT")
        if backend == "codex":
            assert "--ignore-user-config" in command and "read-only" in command
            assert options["input"] == "Review the circuit."
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text(json.dumps(REPORT))
            return CompletedProcess(command, 0, "", "")
        assert "--sandbox" in command and "plan" in command
        assert (
            json.loads(options["input"])["message"]["content"] == "Review the circuit."
        )
        event = {
            "event": "result",
            "result": {"status": "SUCCESS", "structured_output": REPORT},
        }
        return CompletedProcess(command, 0, json.dumps(event), "")

    monkeypatch.setattr(native.subprocess, "run", fake_run)
    assert (
        native.run_native_agent(backend, "Review the circuit.", None).model_dump()
        == REPORT
    )


def test_codex_api_login_is_rejected(monkeypatch):
    monkeypatch.setattr(native.shutil, "which", lambda name: "/fake/" + name)
    monkeypatch.setattr(
        native.subprocess,
        "run",
        lambda command, **options: CompletedProcess(
            command, 0, "", "Logged in using an API key"
        ),
    )
    with pytest.raises(ProviderError, match="Sign in to Codex with ChatGPT"):
        native.run_native_agent("codex", "Review the circuit.", None)


def test_native_review_rejects_unknown_component(monkeypatch):
    graph = parse_netlist(
        (
            Path(__file__).resolve().parents[1] / "examples/minimal-inverter.json"
        ).read_bytes()
    )
    finding = native.AgentFinding(
        title="Invalid", refs=["missing"], explanation="Unknown.", citations=[]
    )
    monkeypatch.setattr(
        native,
        "run_native_agent",
        lambda *args, **kwargs: native.AgentReport(
            summary="Reviewed.", findings=[finding], limitations=[]
        ),
    )
    with pytest.raises(ProviderError, match="component reference"):
        native.native_review("antigravity", graph, "", [])


def test_verbose_vendor_failure_is_bounded_and_redacted(monkeypatch):
    monkeypatch.setattr(native.shutil, "which", lambda name: "/fake/" + name)
    monkeypatch.setenv("GEMINI_API_KEY", "sample-credential")
    monkeypatch.setattr(
        native.subprocess,
        "run",
        lambda command, **options: CompletedProcess(
            command,
            1,
            "",
            'Quota exhausted. Authorization: Bearer sample-credential; api_key="another-credential"',
        ),
    )
    with pytest.raises(ProviderError, match="Use --verbose") as quiet:
        native.run_native_agent("antigravity", "Review the circuit.", None)
    assert "Quota exhausted" not in str(quiet.value)
    with pytest.raises(ProviderError, match="Quota exhausted") as verbose:
        native.run_native_agent(
            "antigravity", "Review the circuit.", None, verbose=True
        )
    assert "sample-credential" not in str(verbose.value)
    assert "another-credential" not in str(verbose.value)
