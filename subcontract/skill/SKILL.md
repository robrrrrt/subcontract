---
name: subcontract
description: Delegate a coding, test or read-only inspection task to a sandboxed worker agent (Claude Code or Codex CLI) running on a configured model endpoint — a local or LAN model server such as oMLX, or any compatible API — while you keep working. Use when the user asks for the local worker or subcontract, or for work that needs much exploring but yields a checkable diff or answer; it saves cloud tokens. You review and apply the patch.
---

# subcontract

`subcontract` (on your PATH, usually `~/.local/bin/subcontract`) runs a worker
agent headless against an endpoint from `~/.config/subcontract/config.toml`.
The worker edits a private snapshot of your working state (uncommitted and
untracked files included) inside the OS sandbox (Seatbelt on macOS, bubblewrap
on Linux): the host filesystem is read-only to it and credential locations are
hidden. Nothing reaches your checkout until you run `apply`.

The worker harness matches yours by default (Claude Code parent → Claude Code
worker; Codex parent → Codex worker), as long as the endpoint speaks that
harness's API. `--harness claude-code|codex` overrides.

These are defaults. Where the user's or the project's instructions say
otherwise (always or never delegate some kind of work, which endpoint or model
to use, how to review), follow them.

Hand the worker as much of a task as it can do alone; that is what saves cloud
tokens. Capable local coding models (around 30B parameters and up) handle
coding, review and honesty tasks well from a bare issue description.

## When to delegate
- Good fits: a whole bug fix or feature slice with a test or build to check it,
  a test file, refactors and data transformations, read-only "find all X /
  check Y against Z" inspections with file:line output.
- Delegate the exploring, not the typing. Keep work you could finish in about
  as many tool calls as briefing and reviewing it would take, however large the
  diff: once your own investigation has fixed the exact files and edits (a
  deletion or rename you can already list), do it yourself.
- Keep with yourself: decisions that belong to the user or change product
  behavior, anything needing browsers,
  MCP tools, live servers or GUI apps, and final judgment on correctness.
- Prefer tasks with an executable check (tests, a build, a script whose output
  you can compare). Treat review findings as leads and verify each one before
  you report it.

## Writing the brief
Aim for fewer than 250 words. The worker designs the solution. Leave out
mechanisms, names to add, settings and step lists. Attribute any fixed
constraints to the project owner. Decide whether to share a diagnosis.
Sharing it makes this an implementation task. State the choice explicitly.

Use this template and omit empty lines.

```
Task type — independent diagnosis or implementation
Problem — what the user sees and what they need, in a few sentences
Starting points — 3–6 relevant files and symbols, design note or commit, evidence path
Constraints — what must keep working and decisions already made by the owner
Verification — check command, unavailable fixtures and what the parent must verify
```

Pointers give the worker a place to start and leave it free to explore.
Avoid quotas for findings. Name the defect classes and accept “none found”.
The job keeps the brief in `task.txt`. Check `brief_words` and `warnings` in
the result or dry run. The default warning threshold is 300 words.

## Workflow
1. `subcontract ready --cwd /abs/project` (loads nothing; outside your own sandbox if
   you have one, as for `run`). Exit 0 means go. Nonzero
   prints why (offline, auth, model missing, busy); then just do the work
   yourself without retrying. If it lists `suggestions` (server settings that
   hold workers back), pass them on to the user once; don't act on them.
   Project defaults live in `.subcontract/config.toml` and its local override
   `config.local.toml`. Check `config_sources` for the active settings. Flags win.
2. Start the job in the background so you can keep working meanwhile and pick
   up the result when it ends (Claude Code: Bash with `run_in_background:
   true`; Codex: run it outside your own sandbox, since it needs its own OS sandbox,
   the model server and `~/.local/state/subcontract`, with its output
   redirected to a file you read when the process exits; other agents: any
   way your shell runs a command in the background, outside your own
   sandbox if you have one):
   ```bash
   subcontract run --cwd /abs/project --id short-label \
     --write src/Core --write tests/Core \
     --check 'python3 -m unittest tests.test_foo -v' --timeout 1800 <<'EOF'
   ...what's wrong or wanted, what must keep working...
   EOF
   ```
   - `--kind` picks the worker's rules module: `change` (default with
     `--write`), `tests`, `review` (evidence, self-refutation, "none" allowed)
     or `inspect` (default without `--write`). Only `change`/`tests` may write.
   - `--write` paths are relative to `--cwd`; omit for read-only tasks.
   - `--check` commands run inside the sandbox after the worker finishes.
   - `--link PATH` exposes a gitignored path from the repo root read-only
     (e.g. `--link .cache` for a pinned toolchain).
   - The worker's network is off by default: it reaches only its model
     server. `--web` adds web search and fetch for public docs (from the
     endpoint when it has `web = true`, e.g. oMLX; the result lists every
     query and URL). `--network` gives the worker and its checks the network,
     for tasks that need LAN services or downloads.
   - `ready` and `run` select the first usable endpoint in the configured
     list. Use `--endpoint` to force one. `--model` and `--harness` override defaults.
   - `--dry-run` prints the composed prompts and their size without running.
   - `--mcp SERVER:TOOL` grants one configured host-side tool. Only grant
     tools the task requires and the user has authorized. Review `mcp_calls`.
   - `--allow-host HOST:PORT` gives the worker and checks HTTP(S) proxy
     access to one destination. Repeat for more hosts. Clients must use
     the proxy environment variables.
3. Read the printed JSON: `status` (completed/partial/blocked/failed/
   unreported/timed_out/server_error/memory_guard/harness_exit/interface_loop/error),
   `stop_cause`,
   `warnings`, `harness`, `summary` (a long report is cut with a note: read
   the full one at `report`), `changed`, `scope_violations`, `checks`,
   `patch`. Review the diff: `subcontract show JOB --diff`. A `no_changes`
   warning means a change job wrote nothing: its passing checks prove
   nothing. `server_error` means the model server kept failing (often out of
   memory with parallel jobs): rerun with fewer jobs at once. For `memory_guard`,
   check the peak and limit in `warnings` and rerun alone or with a smaller
   `context_tokens` setting. `harness_exit`
   means the worker program kept quitting mid-turn (`harness_exits` has the
   exit codes): keep the job and report it; any changes so far are in the
   patch.
4. If it's good: `subcontract apply JOB`, then run the project's own checks in
   your checkout. If it's close, apply and fix it yourself; if it's wrong,
   discard it. Don't resubmit the same brief hoping for better luck; sharpen
   it once at most.
   - `co_author` (on jobs with changes) is the worker model's
     `Co-Authored-By:` trailer. Use it only where the user's or project's
     instructions ask for co-author trailers, and only on a commit that
     contains the worker's changes; then put it on the line after your own
     trailer, with no blank line between them. Otherwise ignore it.
5. `subcontract clean JOB` when done. Keep the job (don't clean it) if
   something looks wrong with subcontract itself, so its records can be read.
   `clean --all` deletes other sessions' jobs too.

## Time limits
Local models are slow and thorough. On a 35B-A3B model, a bounded fix took
5 minutes, but a whole-file review of a 500-line file took 25 minutes alone and
two parallel copies ran out of 30 minutes; your speeds will differ. Give broad reviews and multi-file changes `--timeout 3600`.
Parallel jobs share the server, so each runs slower; size the timeout for the
whole batch.

## Hand off a defective result
Use `run --after JOB --model MODEL --defect note.txt --evidence log.txt`
with a new brief, write scope and checks. State the defect and evidence.
Leave the fix to the worker. Repeat `--evidence` for additional sanitized
files. The worker sees copies. Add `--fresh` if the earlier work is unusable.
Both modes start from the earlier baseline. Review and apply the final
combined patch once. Use `list` to follow the chain via `follows` and `step`.

## Run jobs in parallel
The server batches concurrent requests, so parallel jobs take far less total
time than running them one after another. Split larger work into independent
jobs with disjoint `--write` paths, or fan out read-only inspections. Each job
is a separate snapshot. Don't split tightly coupled changes.

Use the same model for parallel jobs unless both fit in memory.
`free_slots` measures capacity for the loaded model only. Check
`ready --model MODEL` before switching.

`ready` reports `free_slots`, which already accounts for the
server's learned capacity (`request_limit`) and for jobs other sessions are
running on the selected endpoint, including those between requests. Start
that many at most. Available slots do not guarantee enough model memory.
subcontract learns the limit from the server's queueing, and requests above it
wait in the gateway with bounded time compensation. A `run` with no free
job slot (`max_concurrent`) fails at once.

For a review whose findings you can't check with tests, run the same brief 3
times in parallel (`--kind review`, different `--id`s) and treat findings only
one run reports as likely invented. That filter was tested on one older model
only. When findings can be checked, one run is enough.

A job stopped with status `interface_loop` means the model couldn't use the
tools repeatedly. Check `tool_stats.rejections` and the saved `transcript`
before deciding whether another worker could help.

Other commands: `check-harness`, `list`, `show JOB`, `progress JOB` (recent
steps of a running job, `request_wait_seconds` while queued for a slot,
and `server_failing` while the model server is down;
only if it runs unusually long). Never start a worker
from inside a worker.

## Limits
- With the network off, `--check` commands can't download dependencies
  either; pass `--network` when they must.
- The request limit only sees subcontract's own requests. Other clients on the
  same server make it look smaller than it is.
- The limit starts at `max_concurrent` (or the server's own limit, with
  `server_admin`) and is learned from the first parallel batch that fills the
  server; until then that batch may queue at the server.
- `--web` needs an endpoint with `web = true`; elsewhere only Claude Code
  workers can fetch, and only with `--network`.
- Jobs run in the foreground of the `run` process: if it is killed, the job
  ends with it.
