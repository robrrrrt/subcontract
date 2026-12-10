# subcontract maintenance

In development: breaking changes are fine, no migration or
legacy-format support unless the maintainer asks. One current interface.

- Core (`subcontract/core.py`) stays harness-neutral. Anything specific to a
  harness CLI (flags, config files, transcript format, tool names) belongs in its
  adapter in `subcontract/harness.py`.
- Every configurable value is documented in `subcontract/config.example.toml` with default,
  range and effect, and validated in `core.validate`.
- Never put API keys, hostnames' credentials or private project content in the
  repo. Keys live only in `~/.config/subcontract/config.toml` or the environment.
- Run `python3 -m unittest discover -s tests` before committing. Changes to a
  harness adapter also need one real smoke job on that harness.
- Keep README's "Limits and caveats" and SKILL.md's "Limits" current when
  behaviour changes.
- Commit messages: plain summary and why. Push main to origin after committing.
