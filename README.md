# DiodeBug Core

**Catch circuit design mistakes before you order boards.** DiodeBug gives LLMs a
structured way to review PCB netlists against component datasheets. Finding one
wrong pin connection or an incompatible component variant early can save a
prototype spin and avoid rework in production.

As models improve, DiodeBug aims to give them the best circuit context and evidence they
need to make the best findings. It checks connectivity, helps identify fitted
parts, checks references against the input, and writes Markdown reports
you can inspect.

[Visit diodebug.com](https://diodebug.com/) · [Architecture](docs/architecture.md) · [Changelog](CHANGELOG.md)

## Quick start

### Requirements

- **OS & Python:** macOS or Linux with **Python 3.11+**.
- **Installer:** [uv](https://docs.astral.sh/uv/getting-started/installation/) (recommended) or `pip`. All Python dependencies (`httpx`, `pydantic`, `pypdf`, `pypdfium2`, `pillow`, `google-genai`, etc.) are installed automatically from `pyproject.toml`.
- **Provider credentials (depending on mode):**
  - `diodebug inspect`: none (fully offline).
  - `--backend codex` / `--backend antigravity`: the respective vendor CLI installed and signed in.
  - `--backend gemini`: `GEMINI_API_KEY` (plus optional `BRAVE_SEARCH_API_KEY` for automatic datasheet discovery).
  - `--backend openrouter`: `OPENROUTER_API_KEY` (plus optional `BRAVE_SEARCH_API_KEY`).

```sh
git clone https://github.com/giulioea/DiodeBug-core.git
cd DiodeBug-core
uv tool install .   # or: python3 -m pip install .
diodebug --version
diodebug inspect examples/minimal-inverter.json
```

The example is a synthetic three-component inverter. The `inspect` command
checks that the netlist can be parsed without making a model request. Replace
the example path with your exported netlist for a review of your board.

## Review with your Codex or Antigravity account

Use your **existing Codex or Antigravity plan and usage allowance** through the
signed-in vendor CLI. Install the CLI and sign in first. For Codex, use ChatGPT
sign-in. Billing, quotas, and any overages follow your vendor account. DiodeBug
passes no API keys to either CLI and has no API billing fallback for these modes.

```sh
diodebug review examples/minimal-inverter.json --backend codex --output codex-report
diodebug review examples/minimal-inverter.json --backend antigravity --output antigravity-report
```

Add `--datasheet path/to/datasheet.pdf` once for each relevant PDF. These modes
send the normalized circuit, your description, and bounded excerpts from supplied
PDFs to the agent. DiodeBug checks reported component references and any quoted
citations against the supplied material. Use `--model` to select a model your
vendor CLI offers and `--verbose` to see diagnostics if it fails.

Reviews with multiple findings use a final model call to group repeated observations about the same electrical issue. The report keeps the original component references and citations.

[Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Antigravity headless mode](https://antigravity.google/docs/cli/headless/)

## Review with the Gemini or OpenRouter API

The API modes use DiodeBug's multi-stage engine. It plans subsystem and interface
checks, retrieves datasheets, gives the model scoped access to circuit and PDF
evidence, and verifies findings before consolidation. Configure the relevant
API key privately in your shell or copy [`.env.example`](.env.example) to `.env`
in your working directory.

```sh
diodebug review examples/minimal-inverter.json --backend gemini \
  --model gemini-3.5-flash-lite --output gemini-report
```

Use `GEMINI_API_KEY` for Gemini or `OPENROUTER_API_KEY` with
`--backend openrouter`. Describe intended behavior and external loads with
`--description`. The output directory must be new. Provider requests can incur
charges and send relevant circuit context and datasheet evidence off your
machine. The temporary review database and downloaded PDFs are cleaned up
when the CLI exits normally.

### Datasheet discovery

API reviews first try usable datasheet links from the netlist. Set
`BRAVE_SEARCH_API_KEY` to enable **Brave Search** as the preferred fallback for
missing or unusable links, with either model provider. A search sends the part
number and, when available, the manufacturer to Brave. DiodeBug then tries the
candidate PDF links and checks whether the document covers the part. Brave
requests use the plan associated with your Brave API key.

**Google Search grounding is disabled by default, though its adapter code remains in the repository**
(implemented in `diodebug/gemini_provider.py` and bypassed in `diodebug/datasheets.py`).
Google's Grounding with Google Search terms restrict extracting grounded links to
identify destinations for automated retrieval and apply a separate 30-day data
retention policy. Because DiodeBug downloads and validates original PDFs, it uses
Brave Search instead of Google grounding by default. Gemini reviews remain
available: without a Brave key, Gemini uses datasheet links already present in
the netlist and reports missing evidence when those links are insufficient.
OpenRouter retains its Exa search fallback when no Brave key is set. Codex and
Antigravity reviews use the PDFs you supply.

[Brave Search API](https://brave.com/search/api/) · [Google Search grounding terms](https://aistudio.google.com/docs/terms#grounding-with-google-search)

## Supported netlists

DiodeBug detects the format from file contents. Export a text netlist
from your CAD tool and use `diodebug inspect PATH` to check it locally.

| Format | Accepted input |
| --- | --- |
| KiCad | S-expression netlist export, versions D and E. Use the KiCad format or `kicad-cli sch export netlist --format kicadsexpr`. Export without nonempty groups or variants. |
| EDIF | EDIF 2 0 0 with a flat PCB `NETLIST` view. Hierarchical EDIF, arrays, and bundles are unsupported. |
| Wire List | Text beginning with `Wire List` and containing both `<<< Component List >>>` and `<<< Wire List >>>` sections. |
| DiodeBug JSON | Graph schema `1.0` with `components` and `nets` arrays. See the [bundled example](examples/minimal-inverter.json). |

Text inputs are limited to 2 MiB. KiCad XML, SPICE, and native schematic or
PCB layout files are unsupported as direct inputs.

### How to export a netlist

**Altium Designer**

1. Open a schematic sheet of your project.
2. Select **File → Export → Netlist Schematics**.
3. Choose a filename and destination folder, then click **Save**.
4. In the *Export Netlist* dialog, set **Scope = Project** and **Netlist Format = EDIF Netlist**, then confirm.
5. Pass the exported file to `diodebug inspect` or `diodebug review`.

**KiCad**

1. Open your project schematic.
2. Select **File → Export → Netlist**.
3. Choose **KiCad Netlist** as the format.
4. Make sure **Scope = Entire Schematic** is selected.
5. Export the file and pass it to `diodebug inspect` or `diodebug review`.

## Development and license

DiodeBug Core was developed with the help of OpenAI GPT and Google Gemini models.
See [CONTRIBUTING.md](CONTRIBUTING.md) to run checks and report issues.

DiodeBug Core is distributed under [AGPL-3.0-only](LICENSE). Third-party Python
dependencies retain their own licenses. For a security issue, use [GitHub private
vulnerability reporting](https://github.com/giulioea/DiodeBug-core/security) if
enabled, or contact the repository owner privately.
