# DiodeBug Core

DiodeBug reviews circuit netlists against component datasheets and produces
evidence-linked findings. It accepts KiCad S-expression netlists, EDIF, WireList,
and DiodeBug JSON netlists. Run it locally with your own Gemini or OpenRouter API
credentials.

[DiodeBug landing page](https://diodebug.com/)

Use `diodebug --version` to identify the installed release. See the [changelog](CHANGELOG.md).

## Supported netlists

DiodeBug detects the format from the file contents. Export a text netlist
from your CAD tool and use `diodebug inspect PATH` to check it locally.

| Format | Accepted input |
| --- | --- |
| KiCad | S-expression netlist export, versions D and E. Use the KiCad format or `kicad-cli sch export netlist --format kicadsexpr`. Export without nonempty groups or variants. |
| EDIF | EDIF 2 0 0 with a flat PCB `NETLIST` view. Hierarchical EDIF, arrays, and bundles are unsupported. |
| Wire List | Text beginning with `Wire List` and containing both `<<< Component List >>>` and `<<< Wire List >>>` sections. |
| DiodeBug JSON | Graph schema `1.0` with `components` and `nets` arrays. See [the bundled example](examples/minimal-inverter.json). |

Text inputs are limited to 2 MiB. KiCad XML, SPICE, and native schematic or
PCB layout files are unsupported as direct inputs.

## Install

Use Python 3.11 or newer on macOS or Linux.

```sh
git clone https://github.com/giulioea/DiodeBug-core.git
cd DiodeBug-core
uv tool install .
diodebug inspect examples/minimal-inverter.json
```

## Run a review

Configure your Gemini API key in the shell or copy `.env.example` to `.env` in
your working directory (see [`.env.example`](.env.example) for mandatory vs.
optional variables). Gemini requests send circuit context and evidence to Google
and can incur charges.

```sh
export DIODEBUG_BACKEND=gemini
export DIODEBUG_ENABLED_BACKENDS=gemini
export DIODEBUG_REASONING=low
diodebug review examples/minimal-inverter.json --model gemini-3.5-flash-lite
```

Set `GEMINI_API_KEY` privately before running the command. For OpenRouter,
set `OPENROUTER_API_KEY` and use `openrouter` for both backend settings.
Use `--description` to describe circuit intent and external loads. Use
`--output` to choose a new directory for the Markdown and JSON reports.
Successful runs discard the temporary working database and downloaded PDFs.

The bundled inverter is a synthetic example. Review findings and coverage
before acting on the report. An empty findings list does not certify a design.

## Use an existing Antigravity or Codex login

These optional local modes run the installed vendor CLI as a complete review
agent. Install the CLI and sign in first. For Codex, use ChatGPT sign-in.
No API keys are passed from DiodeBug to these commands.

```sh
diodebug review examples/minimal-inverter.json --backend antigravity --output antigravity-report
diodebug review examples/minimal-inverter.json --backend codex --output codex-report
```

Add `--datasheet path/to/datasheet.pdf` once for each datasheet you want the
agent to inspect. Use `--model` to select an identifier offered by your CLI.
These modes send the normalized netlist, your description, and bounded excerpts
of supplied PDFs to the selected agent. They produce Markdown and JSON reports
and flag missing evidence. The Gemini and OpenRouter modes use the separate
multi-stage API review pipeline with automatic datasheet discovery.

Reviews print a start message to stderr. If a local agent fails, rerun with
`--verbose` to see its diagnostic output.

Your vendor account controls usage quotas and any overages. These integrations
are for local review. There is no API fallback and no pooled subscription access
through DiodeBug Cloud. Use them within the terms and data settings of your
account. See [Antigravity headless mode](https://antigravity.google/docs/cli/headless/)
and [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode).

## License and security

DiodeBug Core is distributed under [AGPL-3.0-only](LICENSE). Third-party Python
dependencies retain their own licenses. For a security issue, use [GitHub private
vulnerability reporting](https://github.com/giulioea/DiodeBug-core/security) if
enabled, or contact the repository owner privately.
