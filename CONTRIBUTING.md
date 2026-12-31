# Contributing to subcontract

Bug fixes, new worker harnesses, model server support, sandbox improvements
and documentation are welcome.

## Issues and ideas

- Report bugs as issues. Include your subcontract version
  (`subcontract --version`), operating system, harness versions
  (`claude --version`, `codex --version`), model server and model, the
  command you ran, and the job's `result.json` or `worker.err` (remove keys
  and private paths first).
- Check the open issues and the milestones first; planned work is tracked
  there.
- Open an issue before starting a large change (a new subsystem, a new
  dependency, or a change to default behavior), so the approach can be agreed
  before you put in the work.

## Setting up: everyday use, development and testing on one computer

Many contributors also use subcontract every day, and their agents depend on
it. Keep the copy you work on apart from the copy your agents run, so a
half-finished branch never breaks delegation.

**Everyday use.** Install a release as the README describes
(`uv tool install git+https://github.com/robrrrrt/subcontract`, then
`subcontract install`). Your agents and the skill use this copy, and
`uv tool upgrade subcontract` updates it.

**Development.** Fork the repository, clone your fork, and always work on a
branch:

```sh
git clone https://github.com/<you>/subcontract && cd subcontract
git switch -c fix/describe-the-change
```

Run the clone through a second command, so `subcontract` stays the installed
copy. For example, save this as `~/.local/bin/subcontract-dev` and make it
executable:

```sh
#!/bin/sh
PYTHONPATH=/path/to/your/clone exec python3 -m subcontract "$@"
```

subcontract has no dependencies outside the Python standard library, so no
virtual environment is needed.

**Testing.** Run the unit tests from the clone:

```sh
python3 -m unittest discover -s tests
```

For Windows testing, follow [WINDOWS.md](WINDOWS.md). Record OS build,
architecture, Python, Git, harness and model versions and the test transcript
with secrets removed. On WSL2 also record the distribution, kernel, WSL and
bubblewrap versions. Run the boundary test from a Linux-home checkout.
For each target repeat the smoke test with a failing check, an out-of-scope
edit, a missing key, a disconnected endpoint and a timeout. Confirm a new
job can acquire the slot after interruption and that missing isolation stops
the launch. Keep platform support claims limited to verified combinations.

For real jobs, `subcontract-dev` uses the same config and job folder as your
installed copy. To keep test jobs, and the request limit they teach, apart
from your real ones, point it at a scratch config (a copy of yours, mode
600) and state folder:

```sh
install -m 600 ~/.config/subcontract/config.toml ~/.config/subcontract/dev.toml
export SUBCONTRACT_CONFIG=~/.config/subcontract/dev.toml
export SUBCONTRACT_STATE=~/.local/state/subcontract-dev
subcontract-dev ready
```

A changed `SKILL.md` reaches your agents only through the installed copy. To
try it earlier, point the skill links (`~/.claude/skills/subcontract`,
`~/.agents/skills/subcontract`) at your clone's `subcontract/skill` while you
test, and back afterwards.

**Trying a branch in your real work.** The best test is your own daily use.
Point both `subcontract` and the skill links at your clone for a while (a
small script that rewrites the wrapper and the two links makes this one
command each way), work as usual, and switch back to the installed copy when
you're done or something breaks.

**Installing from your own clone instead.** If you want your agents to run
your clone's `main` rather than a release, keep `main` in its own
[git worktree](https://git-scm.com/docs/git-worktree) and install from that,
so switching branches in your working clone doesn't change what they run:

```sh
git worktree add ../subcontract-main main
```

Then make `subcontract` run `../subcontract-main` (a wrapper like the one
above) and link the skill from there. Update it with `git pull` in that
worktree.

**Keeping agents off `main` (optional).** If coding agents work in your
clone, a local git hook stops them committing on `main` or on a detached
HEAD. Git never pushes hooks. Save this as `.git/hooks/pre-commit` and make it
executable:

```sh
#!/bin/sh
branch=$(git symbolic-ref --quiet --short HEAD)
if [ -z "$branch" ] || [ "$branch" = main ]; then
    echo "pre-commit: commit on a branch, not on main: git switch -c <name>" >&2
    exit 1
fi
```

Agents read the hook's message and create a branch. A note in a local
instruction file that git ignores, such as `CLAUDE.local.md` for Claude Code,
tells them before they try.

## Making a change

- Keep each pull request to one problem or one coherent feature, with the
  configuration and documentation it needs. A batch of related changes you
  tested together in real use is fine as one pull request: commit each change
  separately with its own message, and list them in the Summary. Unrelated
  changes go in separate pull requests.
- Before 1.0, breaking changes are allowed: keep one current interface, with
  no migration or legacy-format support unless the maintainer asks for it.
- The core (`subcontract/core.py`) stays harness-neutral. Anything specific
  to one harness CLI (flags, config files, transcript format, tool names)
  goes in its adapter in `subcontract/harness.py`.
- Document every setting in `subcontract/config.example.toml` (default,
  valid range, effect) and validate it in `core.validate`.
- Never commit API keys, private hostnames or private project content. Keys
  live only in the user's config file or the environment.
- For a bug fix, add a test that fails before the fix and passes after it.
- Run the unit tests. A change to a harness adapter, the sandbox or the
  gateway also needs one real job on the affected harness and platform; say
  in the pull request which one you ran and what you couldn't test.
- Update the README (and `SKILL.md` if agents need to know) for user-facing
  changes, and keep the README's "Limits and caveats" and `SKILL.md`'s
  "Limits" current.
- Write commit messages as a plain summary and the reason for the change.
- Code is Apache-2.0. Keep third-party license notices when you adapt code.

## Pull requests

The pull request template asks for three sections and a checklist.

**TL;DR: write it yourself.** Start the description with a paragraph of up to
four sentences, in your own words and in any language: what the change does
and why you did it this way. No AI may write, suggest or edit it; an AI may
only translate your text into English, sentence for sentence. Everything else
in the pull request may be AI-assisted, but you are responsible for all of it
and must be able to explain every change in review.

Then fill in **Summary** (what changed and why, with the linked issue) and
**Validation** (what you ran, on which operating system, harness versions,
model server and model), and tick the checklist. Keep unfinished work as a
draft. Pull requests are squash-merged: each becomes one commit on `main`,
titled with the pull request's title, whose message lists the branch's commit
messages. Merge `main` into your branch to catch up instead of rebasing a
branch others may have fetched.

For a suspected security problem, such as a way out of the sandbox, don't
open a public issue: report it privately through GitHub's "Report a
vulnerability" on the repository's Security tab.
