# DiodeBug versioning

Every delivered change must increase the application version in the same commit
or pull request. This includes small fixes, UI and copy edits, documentation,
tests, and configuration changes.

Update `diodebug/__init__.py` (`__version__`) before committing or pushing.
Use a patch increment by default, a minor increment for backward-compatible
features, and a major increment for breaking releases. Verify the version with `diodebug --version` and check that the built wheel uses the same value.
