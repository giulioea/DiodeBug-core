"""Local netlist inspection and circuit reviews."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import __version__
from .config import Settings
from .datasheets import Datasheets
from .db import Store
from .engine import Engine
from .parser import parse_netlist
from .provider import ProviderError, Providers, estimate_cost


def main():
    parser = argparse.ArgumentParser(description="DiodeBug circuit review")
    parser.add_argument(
        "--version", action="version", version=f"diodebug {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect", help="Inspect a netlist without a model")
    inspect.add_argument("netlist", type=Path)
    review = sub.add_parser(
        "review", help="Review a netlist with your configured provider"
    )
    review.add_argument("netlist", type=Path)
    review.add_argument("--model")
    review.add_argument(
        "--verbose",
        action="store_true",
        help="Show vendor CLI error details for local agent reviews.",
    )
    review.add_argument(
        "--backend", choices=("gemini", "openrouter", "antigravity", "codex")
    )
    review.add_argument(
        "--datasheet",
        action="append",
        type=Path,
        default=[],
        help="Supply a local PDF to a CLI agent. Repeat for additional PDFs.",
    )
    review.add_argument("--description", default="")
    review.add_argument("--output", type=Path, default=Path("diodebug-report"))
    args = parser.parse_args()
    try:
        raw = args.netlist.read_bytes()
        graph = parse_netlist(raw)
        if args.command == "inspect":
            print(
                f"{graph['source_format']}: {len(graph['components'])} components, {len(graph['nets'])} nets"
            )
            return

        if args.output.exists():
            raise ValueError("Choose an output directory that does not already exist.")
        if args.backend in ("antigravity", "codex"):
            from .native_review import native_review

            print(
                f"Parsed {len(graph['components'])} components, {len(graph['nets'])} nets. "
                f"Running review with {args.backend}…",
                file=sys.stderr,
                flush=True,
            )
            report = native_review(
                args.backend,
                graph,
                args.description,
                args.datasheet,
                args.model,
                verbose=args.verbose,
            )
            args.output.mkdir()
            (args.output / "report.json").write_text(
                report.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
            lines = ["# DiodeBug circuit review", "", report.summary, "", "## Findings"]
            for finding in report.findings:
                lines += [
                    "",
                    f"### {finding.title}",
                    "",
                    ", ".join(finding.refs),
                    "",
                    finding.explanation,
                ]
                for citation in finding.citations:
                    lines += [
                        "",
                        f"{citation.document}, p. {citation.page}",
                        f"> {citation.quote}",
                    ]
            if not report.findings:
                lines += ["", "No findings reported."]
            lines += [
                "",
                "## Limitations",
                "",
                *(f"- {item}" for item in report.limitations),
            ]
            lines += ["- Review findings require engineering judgment."]
            (args.output / "report.md").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
            print(args.output / "report.md")
            return
        if args.datasheet:
            raise ValueError(
                "--datasheet is available for Antigravity and Codex reviews."
            )
        with TemporaryDirectory(prefix="diodebug-review-") as scratch:
            from dataclasses import replace

            settings = replace(Settings.load(), data_dir=Path(scratch))
            if args.backend:
                settings = replace(
                    settings, backend=args.backend, enabled_backends=(args.backend,)
                )
            configuration = settings.review_settings(settings.backend, args.model)
            store = Store(settings.data_dir)
            provider = Providers(settings, store)
            if not provider.ready():
                raise ValueError("Configure an API key for the selected provider.")
            info = provider.model_info(configuration["model"], backend=settings.backend)
            print(
                f"Parsed {len(graph['components'])} components, {len(graph['nets'])} nets. "
                f"Running review with {configuration['model']}…",
                file=sys.stderr,
                flush=True,
            )
            rid = store.create(
                args.netlist.name,
                args.description,
                raw,
                graph,
                configuration,
                estimate_cost(graph, info, configuration),
            )
            Engine(store, provider, Datasheets(store, provider)).run(rid)
            result = store.review(rid)
            if result["status"] != "completed":
                raise ValueError(result.get("error") or "The review did not complete.")
            report = (store.folder(rid) / "report.md").read_bytes()
            args.output.mkdir()
            (args.output / "report.md").write_bytes(report)
            (args.output / "report.json").write_text(
                json.dumps(result["final"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(args.output / "report.md")
    except (OSError, ValueError, ProviderError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
