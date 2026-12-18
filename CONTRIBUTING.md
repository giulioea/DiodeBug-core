# Contributing to DiodeBug Core

Use Python 3.11 or newer. From the repository root, install the package and
test dependencies, then run the offline suite.

```sh
python -m pip install -e '.[test]'
ruff check .
ruff format --check .
python -m pytest -q
```

Include the export format, DiodeBug version, and a small synthetic reproducer
when reporting parser issues. Use `diodebug --version` to identify your build.
Keep proprietary netlists, vendor credentials, and generated reviews out of
commits and public issues.

Run the suite before opening a pull request. Add or update a focused test when
behavior changes, and update the changelog and version as described in
[AGENTS.md](AGENTS.md). CI runs the offline checks on macOS and Linux.
