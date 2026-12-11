# DiodeBug Core

DiodeBug reviews circuit netlists against component datasheets and produces
evidence-linked findings. It accepts KiCad S-expression netlists, EDIF, WireList,
and DiodeBug JSON netlists. Run it locally with your own Gemini or OpenRouter API
credentials.

## Install

Use Python 3.11 or newer on macOS or Linux.

```sh
git clone https://github.com/giulioea/DiodeBug-core.git
cd DiodeBug-core
uv tool install .
diodebug inspect examples/minimal-inverter.json
```

## Run a review

Configure your Gemini API key in the shell or your local environment. Gemini
requests send circuit context and evidence to Google and can incur charges.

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

## License and security

DiodeBug Core is distributed under [AGPL-3.0-only](LICENSE). Third-party Python
dependencies retain their own licenses. For a security issue, use [GitHub private
vulnerability reporting](https://github.com/giulioea/DiodeBug-core/security) if
enabled, or contact the repository owner privately.
