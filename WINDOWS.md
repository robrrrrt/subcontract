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

## WSL2 Debian

Start in PowerShell under the Windows account that will run jobs. Check
the registered distributions and version. If necessary, follow Microsoft's
[WSL installation instructions](https://learn.microsoft.com/windows/wsl/install)
and restart Windows when prompted.

```powershell
wsl.exe --list --verbose
wsl.exe --install -d Debian
```

Create a regular Linux user at first launch. Confirm the distribution is
version 2, then open its shell from PowerShell.

```powershell
wsl.exe --list --verbose
wsl.exe -d Debian --cd ~
```

In Debian, install the Linux build of Claude Code or Codex on the Linux
filesystem. The following commands install the other prerequisites and
subcontract from a checkout of this branch.

```bash
sudo apt update
sudo apt install git bubblewrap pipx python3
python3 --version  # 3.11 or later
pipx ensurepath
export PATH="$HOME/.local/bin:$PATH"
git clone -b feature/wsl2 https://github.com/robrrrrt/subcontract.git ~/subcontract
pipx install ~/subcontract
subcontract install
chmod 600 ~/.config/subcontract/config.toml
command -v codex  # or claude
```

Set the endpoint URL, model, API style and key in the Linux config.
Use a server address reachable from Debian. For a service on Windows,
test its address from inside the distribution, since loopback behavior
depends on [WSL networking](https://learn.microsoft.com/windows/wsl/networking).
Use a private config file or export the configured key variable in the
calling shell. A noninteractive login shell needs `~/.local/bin` and the
harness installation directory on PATH in `~/.profile`.

```powershell
wsl.exe -d Debian --cd ~ -- bash -lc "subcontract --version"
wsl.exe -d Debian --cd ~ -- bash -lc "subcontract ready"
```

Run the following in Debian, replacing `codex` with `claude-code` for
the other harness. Use a fresh disposable directory for each run.

```bash
cd ~/subcontract
python3 -m unittest discover -s tests
mkdir -p "$HOME/fixture with spaces"
cd "$HOME/fixture with spaces"
printf 'before\n' > sample.txt
subcontract ready --cwd . --harness codex
subcontract check-harness --harness codex
subcontract run --cwd . --harness codex --id wsl-smoke --write sample.txt \
  --check 'grep -qx after sample.txt' --task 'Replace before with after in sample.txt.'
grep -qx before sample.txt
subcontract show wsl-smoke --diff
subcontract apply wsl-smoke
grep -qx after sample.txt
subcontract clean wsl-smoke
```

The Linux account owns the job records in `~/.local/state/subcontract`
and skill links in `~/.claude/skills` and `~/.agents/skills`. Jobs use Bash,
hide Windows drive mounts and interop, and use the Linux gateway. Use a
Linux home checkout. Windows-mounted checkouts, state directories and
writable paths are refused. WSL1 is excluded. If bubblewrap fails, check
the distribution's unprivileged user namespace settings. If the wrong
account or distro is active, repeat `wsl.exe --list --verbose` in the
calling account. See [WSL configuration](https://learn.microsoft.com/windows/wsl/wsl-config).

To update, pull the checkout and run `pipx install --force ~/subcontract`
followed by `subcontract install`. To remove, run `subcontract uninstall`
then `pipx uninstall subcontract` in Debian.
