# Windows setup and verification

| Environment | Status | Check shell |
|---|---|---|
| Windows 11 x64, native | CLI testing. Worker isolation pending verification. | PowerShell 7 planned |
| WSL2 Debian, Linux home checkout | Initial Codex smoke run reported in [#16](https://github.com/robrrrrt/subcontract/issues/16). Boundary checks pending. | Bash |

## Native CLI testing

Use a standard account with Git for Windows, Python 3.11 or later, PowerShell
7 and uv. From a checkout of this branch, run the following in PowerShell.

```powershell
uv tool install .
subcontract --version
subcontract install
subcontract install
subcontract --help
```

The config is `$HOME\.config\subcontract\config.toml`. Job state lives in
`$HOME\.local\state\subcontract`. The environment variables
`SUBCONTRACT_CONFIG` and `SUBCONTRACT_STATE` override these locations.
Use `api_key_env` to name an environment variable holding the model key.
New config and state directories restrict access to the installing account.
Use private directories for overrides. The installer manages copies of
`SKILL.md` in `.claude\skills\subcontract` and `.agents\skills\subcontract`
under your profile. It preserves edited copies on upgrade and removal.

After configuring the endpoint, test discovery with
`subcontract check-harness --harness codex` or
`subcontract check-harness --harness claude-code`.
`ready` and `run` refuse native execution while the sandbox is unavailable.
The snapshot tests use local paths and reject junctions, links and UNC
checkouts. Use the Linux workflow for worker testing.

For an upgrade from the checkout, run `uv tool install --force .` and
`subcontract install`. To remove the command and managed skills, run
`subcontract uninstall` followed by `uv tool uninstall subcontract`.
Config and job state are retained.
