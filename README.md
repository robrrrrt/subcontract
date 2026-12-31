# subcontract

A parent coding agent hands a bounded job to a worker agent it doesn't run
itself, sets the terms (write scope, checks, time limit), and reviews the work
before it lands. The worker is a real agent harness running headless against a
model endpoint you configure. The point is to move exploration-heavy routine
work off the parent's (cloud) tokens and onto a model you run yourself.

- **Platforms:** macOS and Linux, each job in the operating system's own
  sandbox (Seatbelt on macOS, bubblewrap on Linux) with the network off by
  default.
- **Model servers:** any server or API that speaks the Anthropic Messages API
  or the OpenAI Responses API, on the same computer, on your network or in the
  cloud. With [oMLX](https://github.com/jundot/omlx) it also reads the server's
  own settings, preloads the model and offers web tools (see
  [Model servers](#model-servers)).
- **Workers:** Claude Code or Codex CLI, matched to the parent by default.
  Others can be added (see [Worker harnesses](#worker-harnesses)).
- **Parents:** any coding agent that can run shell commands. Claude Code and
  Codex are set up automatically (see [Parent agents](#parent-agents)).

## Install

Requirements: macOS or Linux, Python 3.11+ (uv installs one if needed), git,
the worker harness CLIs you want to use ([Claude Code](https://docs.anthropic.com/en/docs/claude-code)
`claude`, [Codex CLI](https://github.com/openai/codex) `codex`), and a model
endpoint (see [Model servers](#model-servers)). On Linux, also
[bubblewrap](https://github.com/containers/bubblewrap) (`sudo apt install
bubblewrap`, `sudo dnf install bubblewrap`); macOS has its sandbox built in.

1. Install the command with [uv](https://docs.astral.sh/uv/) or
   [pipx](https://pipx.pypa.io/):

   ```sh
   uv tool install git+https://github.com/robrrrrt/subcontract
   ```

   ```sh
   pipx install git+https://github.com/robrrrrt/subcontract
   ```

2. Set it up for your user:

   ```sh
   subcontract install
   ```

   This links the skill into `~/.claude/skills/subcontract` (Claude Code) and
   `~/.agents/skills/subcontract` (Codex), where each agent finds it and sees
   when to use it, and creates
   `~/.config/subcontract/config.toml` from the
   [example](subcontract/config.example.toml) with mode 600. `--dry-run` shows
   what it would do; rerunning it is safe.

3. Edit `~/.config/subcontract/config.toml`: set your endpoint's `base_url`,
   `model` and `api_key` (or `api_key_env`). Then check it:

   ```sh
   subcontract ready
   ```

   It prints JSON with `"ready": true` when the endpoint, model, harness and
   sandbox are usable. It sends no inference.

Then ask your agent to delegate a task ("use subcontract to ..."), or let it
decide from the skill description.

**Upgrade:** `uv tool upgrade subcontract` (or `pipx upgrade subcontract`),
then `subcontract install` again.
**Remove:** `subcontract uninstall` (keeps your config and job folder), then
`uv tool uninstall subcontract` (or `pipx uninstall subcontract`).

**For development**, see [CONTRIBUTING.md](CONTRIBUTING.md): it shows how
to work on a clone alongside the copy your agents use.

## Quick start

Parents normally drive this through the skill. By hand:

```sh
subcontract ready                                   # endpoint, model, harness, sandbox, free slots
echo "Fix the off-by-one in parse_range; add a test" |
  subcontract run --write src/ranges.py --write tests/test_ranges.py --check "pytest -q tests/test_ranges.py"
subcontract show JOB --diff                         # review the patch
subcontract apply JOB                               # apply it to your checkout
subcontract clean JOB
```

`run` prints the result as JSON: `status`, `summary` (the worker's report,
cut at `summary_max_chars` with a note; the full text is in `report`, the
job's `report.md`),
`stop_cause`, `changed` files, `scope_violations`, `checks`, `warnings`, the
`patch` path and `co_author`. `subcontract --help` lists every command and
option.

**Co-author trailer.** subcontract never commits. For a job with changes,
`co_author` holds a `Co-Authored-By:` trailer for the worker model, and the
parent adds it to its commit only where the project or user asks for
co-author trailers, on the line after its own:

```text
Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
Co-Authored-By: Qwen4-35B-A3B-oQ5h-mtp <367519190+subcontract-worker@users.noreply.github.com>
```

The name is the worker's model id. The email belongs to subcontract's own
GitHub account, [subcontract-worker](https://github.com/subcontract-worker),
so GitHub links worker commits to that account while the trailer names the
exact model. [Config file](#config-file) says how to change it.

## How a job runs

1. **Ready.** `ready` checks the endpoint's `/v1/models`, the harness CLI, the
   sandbox and a free job slot (`max_concurrent`). It sends no inference.
2. **Harness.** `harness = "auto"` picks the parent's own harness if the
   endpoint speaks its API, else `fallback_harness`, else any compatible one.
   `--harness` or `harness = "..."` pins it.
3. **Snapshot.** The working state is copied into
   `~/.local/state/subcontract/jobs/<id>/src`: for git repos a shared clone at
   `git stash create` plus untracked files; other folders are copied whole. A
   baseline commit is recorded. Your checkout is never touched.
4. **Run.** The harness works on the snapshot inside the
   [sandbox](#sandbox), with subcontract's [prompts](#prompts), reaching the
   model only through a per-job [gateway](#gateway).
5. **Report.** The worker ends with a `STATUS:` report. If it doesn't,
   subcontract resumes its session with a message marked as coming from the
   tool, not the user (`followups` lists them):
   - the server failed mid-reply (an error, a stream cut off, e.g. out of
     memory, or no data for too long): wait 15 s and continue
     (`server_retries`, default 2);
   - the harness exited mid-turn without its result and the session can be
     recovered: retry once by default (`harness_retries`), even for exit
     code zero. If the server also failed, only `server_retries` applies.
     `harness_exits` lists each exit with its `exit_code` (a negative value
     identifies the signal that ended it);
   - the turn ended early with time left: continue once (`continue_nudges`);
   - after the time limit, or when continuing didn't finish it: ask once for
     the report only (`report_requested: true`).

   `stop_cause` says how it ended: `reported`, `report_requested`,
   `end_turn_without_report`, `timeout`, `server_error`, `harness_exit`,
   `memory_guard` or `interface_loop`. If Claude Code's result is missing or incomplete,
   subcontract counts turns and tokens in the session transcript from the
   start of that attempt. The result links the saved JSONL via `transcript`.
   `tool_stats.rejections` lists tools, argument keys, rejection classes and
   message IDs (turns). Claude Code's `unrecognized_model` notice is advisory.
   It alone cannot tell you whether a tool failed.
6. **Result.** The snapshot is diffed against the baseline, changes outside
   `--write` are flagged, and each `--check` runs in the same sandbox. A
   change job with no changes gets a `no_changes` warning and a non-zero exit,
   since its checks only tested the unchanged tree.
7. **Apply.** `apply` runs `git apply` on the original location and refuses
   scope violations unless `--force`. `clean` deletes the job.

## Options and settings

Settings live in `~/.config/subcontract/config.toml`, read on every command:
edits apply to the next job, and running jobs keep their values.
[config.example.toml](subcontract/config.example.toml) lists every key with
its default, range and effect. Most `run` options override one of them for a
single job.

### Job options

| `run` option | Effect | Config default |
|---|---|---|
| `--write PATH` | A path the worker may change; repeat. None makes the job read-only. | |
| `--check CMD` | A shell command run in the sandbox after the worker; repeat. | `check_timeout_seconds` |
| `--kind` | Prompt module: `change` (default with `--write`), `inspect` (default without), `tests`, `review`. | |
| `--timeout S` | Seconds for the worker. | `timeout_seconds` |
| `--harness` | `auto`, `claude-code` or `codex`. | `harness` |
| `--endpoint`, `--model` | Which configured endpoint and model. | `endpoint`, its `model` |
| `--network` | Let the worker and its checks use the network. | `network` (off) |
| `--web` | Give the worker web search and fetch. | endpoint `web` |
| `--link PATH` | Expose an ignored repo path read-only, e.g. a build cache. | |
| `--cwd`, `--task`, `--id` | Working folder, task text instead of stdin, job id label. Lookup prefers a full ID, then an exact label, then a unique substring. | |
| `--dry-run` | Preview prompts. Both dry runs (stderr) and results include `brief_words` and `warnings`. Above `brief_warn_words` (300 by default, 0 disables), `long_brief` is advisory. The original brief stays in `task.txt`. | |

### Hand off a result

```sh
subcontract run --after first --id retry --model second-model --write src \
  --defect defect.txt --evidence failing.log --task 'Correct the reported behavior.'
```

`--after JOB` uses the finished job's original working directory and baseline,
including its uncommitted and untracked files. It applies the saved patch in
a new snapshot and gives the worker a copy of the diff. Add `--fresh` to
discard the patch. Both modes leave your checkout alone. Keep the original
job until the new snapshot starts. Supply the new scope and checks again.
Scope checks cover the combined patch. Review and apply only the final job.

`--defect FILE` adds a UTF-8 note to the prompt and saves it as `defect.txt`.
Repeat `--evidence FILE` for logs or other files. Paths resolve from the
invoking directory. Copies live in the job outside the patch and are visible
to the worker, so remove sensitive data first. `list` and job results show
`follows`, `step` (`first`, `fix`, `fresh`), model, status, seconds and patch bytes.

### Network and web access

The network is **off** by default: the worker and its checks reach only the
job's gateway, which carries model requests and the web tools. `--network`
(or `network = true`) gives them the host's network, for jobs that use
services on your LAN; the prompt then allows it and asks the worker not to
send project content to outside services.

`--web` gives the worker web search and fetch. Where they come from depends on
the endpoint:

- **Endpoint with `web = true`** (the server offers `/v1/web/search` and
  `/v1/web/fetch`, as oMLX does): `web_search` and `web_fetch` through the
  [web MCP bridge](#web-mcp-bridge). The server does the fetching, so they
  work with the network off and with any harness.
- **Any other endpoint:** Claude Code's own WebFetch, which the worker runs
  itself and so needs `--network`. Codex has no web tool that works off
  OpenAI's servers.

| | Network off (default) | `--network` |
|---|---|---|
| **No `--web`** | Only the model server. No web tools. | Full host network (LAN, `curl`, package installs). No web tools. |
| **`--web`, endpoint with `web = true`** | `web_search` and `web_fetch` through the bridge; everything else blocked. Any harness. | Bridge tools plus the full network. Any harness. |
| **`--web`, other endpoint** | Error. | Claude Code: its own WebFetch (no search). Codex: error. |

Each search query and fetched URL that goes through the bridge is listed in
the result's `web` field, and the result says whether the network was on.

Use `--allow-host mirror.example.org:443` for restricted access. Repeat it
for other destinations. Each grant accepts an exact DNS name, literal IP or
CIDR, optionally followed by a port (bracket IPv6 addresses with a port).
IP ranges match literal addresses. An omitted port allows every port.

The worker and checks receive the same job-scoped HTTP and HTTPS proxy.
Clients must honor the proxy variables or use HTTP CONNECT. Direct outbound
networking stays disabled. Keep the gateway's loopback address in
`no_proxy`. Use `localhost` for an explicitly granted host loopback service.
The flag overrides a configured full network grant and is mutually exclusive
with `--network`. The job lists the requested grants under `allow_hosts`.

### Config file

Set `endpoint = ["local", "backup"]` above the endpoint tables to try those
servers in order. `ready` and `run` each choose the first compatible server
offering the requested model with a free request slot. Their JSON gives
`endpoint` and the earlier candidates in `skipped` with reasons. A single
name or explicit `--endpoint` allows queueing on that server. Each probe has
its own timeout. If a cold model fails to load, `run` tries the next
endpoint before launch. Jobs stay on the selected endpoint through retries.

Top-level keys set job defaults (harness, timeouts, network, effort), limits
(`max_concurrent` jobs, `max_requests`, `context_tokens`) and sandbox paths
(`writable_paths`, `hide_paths`). Endpoints are named tables:

```toml
[endpoints.local]
base_url = "http://127.0.0.1:8000"    # server root
api_key_env = "SUBCONTRACT_LOCAL_KEY" # or api_key = "..."
apis = ["anthropic", "responses"]     # which APIs the server speaks
model = "your-model-id"               # an id or alias from GET /v1/models
temperature = 0.6                     # optional sampling, see below
top_p = 0.95
top_k = 20
web = true                            # the server has /v1/web/*, for --web
co_author = "Qwen 4 35B-A3B <you@example.com>"  # optional, see below
server = "omlx"                       # optional: which server, for server_admin
server_admin = true                   # optional: read its settings (main key)
```

The result's `Co-Authored-By:` trailer names the job's model id with the
subcontract-worker account's address. The top-level `co_author_email`
replaces the address, and an endpoint's `co_author = "Name <email>"` replaces
the whole trailer when the job uses the endpoint's own `model`.

Sampling belongs to the endpoint because the right values depend on its
model. The gateway writes the configured values into each of subcontract's
own requests, replacing what the harness sent; nothing on the server changes,
and unset values pass through. Set the model's recommended values, or leave
them out to keep what the harness and server choose.

## Model servers

### Every server

A server needs `GET /v1/models` and the API of the worker harness: Anthropic
Messages (`POST /v1/messages`) for Claude Code, OpenAI Responses
(`POST /v1/responses`) for Codex. List what it speaks in `apis`. With any such
server, subcontract:

- checks the endpoint and model before a job (`ready`);
- sizes the worker's context: if `/v1/models` reports a context window
  (`max_model_len`), compaction follows it, capped by `context_tokens`;
- relays every request through the [gateway](#gateway), which keeps the API
  key out of the sandbox and applies the endpoint's sampling;
- learns how many requests the server runs at once and queues the rest
  ([adaptive request limit](#adaptive-request-limit));
- notices replies the server failed or cut off (an error event or a stream
  without its final event) and resumes the worker;
- never leaves the server generating for nobody: a request whose worker is
  gone (killed at its time limit) while it waits for capacity is dropped, and
  replies still open when a job ends are cut, which servers that stop on
  disconnect (oMLX does) turn into a free slot.

Every parallel job holds its own context in the server's memory, so more
parallel requests help only while memory lasts: the jobs' contexts together
(up to `context_tokens` each) must fit. When a server runs out mid-reply, the
request limit drops and the worker is resumed; on a memory-tight server also
lower `context_tokens` or run fewer jobs.

### Ollama

Set `server = "ollama"` and `server_admin = true` in the endpoint table.
Use the server root (typically `http://127.0.0.1:11434`) and the model ID
from `/v1/models`. Set the API key to a placeholder for a local server
without authentication. Choose the API your worker uses.

`ready` checks [running models](https://docs.ollama.com/api/ps) and
[model settings](https://docs.ollama.com/api-reference/show-model-details).
The running context takes precedence over the configured and model context.
Explicit sampling values in your endpoint override model defaults.
`run` [preloads a cold model](https://docs.ollama.com/faq) with an empty
generate request. The gateway learns parallel capacity as requests run.

### Extra with oMLX

[oMLX](https://github.com/jundot/omlx) on Apple silicon speaks both APIs, so
one server runs Claude Code and Codex workers. subcontract uses these oMLX
features without any setup; on other servers they are skipped:

| Feature | oMLX API | What subcontract does |
|---|---|---|
| Server load | `GET /api/status` | `ready` reports not ready while other clients have more than `max_queue` requests running or waiting. |
| Web search and fetch | `/v1/web/search`, `/v1/web/fetch` | With `web = true`, `--web` gives workers both through the bridge, network off or on. The search provider is set in oMLX (DuckDuckGo by default, or Brave or SearXNG). |
| Failure text | `[Error: ...]` at the end of a reply | Counted as a server failure, like an error event. |

**Server settings** (opt-in). With `server = "omlx"` and `server_admin = true`
on the endpoint, subcontract also reads oMLX's admin API. This needs oMLX's
main API key; sub keys are refused. subcontract reads settings and loads the
model, and changes no setting:

| Read or done | oMLX API | Effect |
|---|---|---|
| Max concurrent requests | `/admin/api/global-settings` | Caps the request limit, which starts from it instead of being learned; when you change it in oMLX, the next job starts from the new value. |
| The model's sampling | `/admin/api/models` | Fills the `temperature`, `top_p` and `top_k` the endpoint leaves unset, so oMLX's model settings apply to workers. With Force Sampling on, oMLX's values win anyway. |
| Load state, memory, context window, idle unload | `/v1/models/status`, `/admin/api/models` | Shown by `ready` under `server_admin`. |
| Preload | `POST /v1/models/{model}/load` | A job loads the model before the worker starts, so loading doesn't use the worker's time (`model_load_seconds` in the result). |

`ready` then also lists `suggestions` for oMLX settings that hold workers
back, for example:
- oMLX runs fewer requests at once than `max_concurrent`;
- the model's context window is below `context_tokens`;
- Force Sampling overrides the endpoint's sampling;
- the model unloads when idle;
- little memory is left for parallel contexts.

Changing them is up to you, in oMLX.

```toml
[endpoints.mac]
base_url = "http://<mac-name>.local:8000"
api_key_env = "OMLX_API_KEY"          # the main key, for server_admin
apis = ["anthropic", "responses"]
model = "your-model-id"
web = true
server = "omlx"
server_admin = true
```

On a Mac, oMLX's memory ceiling follows the GPU limit
(`sysctl iogpu.wired_limit_mb`, read when oMLX starts and reset at reboot).

**Other servers.** Support for another server's admin API is one module,
`subcontract/server_<name>.py`, with the same three functions as
[`server_omlx.py`](subcontract/server_omlx.py) (`server_info`, `preload`,
`suggestions`), registered in `SERVERS` in `subcontract/core.py`.

## How it works

### Project defaults

`ready --cwd DIR` and `run --cwd DIR` look for `.subcontract/config.toml`
at the Git root, or in DIR outside Git. Shared settings override the user
config. Add `.subcontract/config.local.toml` to your project's `.gitignore`
for personal overrides. Flags win, including replacing the whole list of
checks or links. The result's `config_sources` maps settings to files or flags.

```toml
endpoint = ["local", "backup"]
effort = "medium"
timeout_seconds = 2400
check_timeout_seconds = 300
max_concurrent = 2
link = [".cache"]
check = ["python3 -m unittest discover -s tests"]
```

The only other project keys are `model` and `kind`. Endpoint names must
already exist in the user config. Each file may only lower the concurrency
limit. Links are relative to the root. Checks run from DIR inside the same
sandbox as command-line checks. Use simple commands with project-relative
paths or put complex checks in a project script. Unknown settings, absolute
paths and parent traversal are rejected.

### Sandbox

The host is read-only except the job folder and `writable_paths`, and
`hide_paths` (SSH, GPG, cloud and agent credentials, `~/.config`, other jobs)
are hidden.

- **Linux (bubblewrap):** private `/tmp` and process namespace. With the
  network off, the job gets an empty network namespace; a small forwarder
  inside it ([`netforward.py`](subcontract/netforward.py)) carries the
  gateway's port to the gateway through a Unix socket.
- **macOS (Seatbelt, `sandbox-exec`):** temporary files go to the job folder
  through `TMPDIR`; the per-user temp folder (`/var/folders/...`) stays
  writable because macOS tools expect it. With the network off, outgoing
  connections are allowed only to the host itself (`localhost`) and local Unix
  sockets.
- A harness installed inside a hidden folder (Codex's standalone install
  lives in `~/.codex/packages`) is started by its real path, and only its
  install folder is shown, read-only; the rest, such as
  `~/.codex/auth.json`, stays hidden.

### Gateway

Each job's model requests go through a relay on 127.0.0.1. It swaps a one-job
token for the real API key, which never enters the sandbox; sets the
endpoint's sampling on Anthropic Messages and OpenAI Responses requests; holds
requests beyond the [request limit](#adaptive-request-limit); watches replies
for server failures; and records each web search and fetch for the result.

When the oMLX prefill memory guard rejects a prompt with HTTP 400, the
gateway releases the request slot, waits 15 seconds and retries that same
prompt up to `server_retries` times. The worker keeps its session. If the
prompt still cannot fit, `status` and `stop_cause` are `memory_guard`.
`warnings` includes the reported peak and limit when available. Run the job
alone or reduce `context_tokens`.

A server that goes silent counts as a failure too: no first token within
`first_token_timeout_seconds` (default 1200, which covers a model load and a
long prompt), or no data for `idle_timeout_seconds` (default 300) once the
reply has begun. The gateway then cuts the reply, and the job resumes through
`server_retries` instead of waiting out its time limit. After any failure, each
new request first checks that the server answers its model list; if it
doesn't, the request fails at once. `progress JOB` shows recent failures
(`server_failures`) and whether the server is failing now (`server_failing`).
The harnesses' own stream timers are set a minute longer: their idle timers
outlast the longer of the two timeouts, since they may already run before the
first token. The gateway thus acts first and records why.

For `server = "omlx"`, the gateway checks `/api/status` every 30 seconds
until the first token. Two consecutive idle readings with no active or queued
requests and no model loading indicate a lost request. The gateway reconnects
and retries within `server_retries` if it has yet to forward response headers.
Once forwarding has begun, it cuts the stalled stream and lets the worker
resume. Busy servers and endpoints without activity data keep the full timeout.

### Host MCP tools

Register a trusted stdio server in the user config. Its command runs on the
host with your account permissions, from your home directory. It inherits
PATH, HOME, LANG, SYSTEMROOT when available and the listed environment variables.

```toml
[mcp.docs]
command = "docs-server"
args = ["--stdio"]
env_vars = ["DOCS_TOKEN"]
tools = ["lookup", "search"]
```

Pass `--mcp docs:lookup` to grant just that tool to a job. Repeat the flag
for additional tools. Only selected servers start. The gateway checks each
call against the job's grants and forwards tool results through the sandbox
bridge. Credentials stay with the server. Tools can return data to the
worker and perform actions on the host, so choose grants accordingly.
`mcp_calls` records server, tool and outcome. Calls time out after 120 seconds.

### Web MCP bridge

[`web_mcp_bridge.py`](subcontract/web_mcp_bridge.py) is a small MCP server
with two tools, `web_search` and `web_fetch`, answered by a server's
`/v1/web/search` and `/v1/web/fetch`. For `--web`, subcontract registers it in
the job's own harness config (Claude Code `--mcp-config`, Codex
`mcp_servers`) and points it at the gateway. It uses only the Python standard
library and also runs on its own with any MCP client:

```sh
python3 web_mcp_bridge.py --base-url http://127.0.0.1:8000 --token-env OMLX_API_KEY
```

### Adaptive request limit

All gateways on one endpoint share a request limit
([`capacity.py`](subcontract/capacity.py)), so requests beyond what the server
can run wait in the gateway rather than in the server's queue, and that
waiting is added back to the job's time limit. `ready` counts `free_slots`
against it. With oMLX admin data, if a requested model cannot fit alongside
a busy model, `ready` reports `model_fits: false` and exits nonzero.
Both commands try the next configured endpoint when available. Idle models
may be evicted, so the check only blocks a switch while work is active.
`endpoint_jobs` counts jobs on that endpoint even between requests,
when the server can still hold their contexts in memory. Queued jobs take
turns, one request at a time. `progress JOB`
shows `request_wait_seconds` for the oldest request still waiting for a slot,
even before the worker records its first step. The field is null otherwise.

Servers don't advertise their parallel capacity in any standard way, so it is
learned from what every streaming server does when full: the response starts
at once, but the first generated token is held until a running request ends.
A request whose first token comes within 0.75 s of another request ending,
after waiting 2 s or more, was queued; the most requests being served at once
during its wait is the capacity.

- **Down:** two such observations, or one HTTP 429/503 or failed reply.
- **Known:** with `server_admin`, the server's own limit caps it and seeds it.
- **Up:** after `capacity_probe_seconds` (default 300) of demand above the
  limit it tries one more; each further raise without a drop comes twice as
  fast and adds twice as many, so a server raised from 4 to 8 slots is caught
  up in about 9 minutes. A drop resets the pace. Overshooting is cheap: the
  extra requests queue at the server and their queueing lowers the limit.
- **Pinned:** `max_requests = N` fixes it instead.

### Prompts

Each harness keeps its own system prompt and loads its own instruction files
from the snapshot (Claude Code: `CLAUDE.md`; Codex: `AGENTS.md`). subcontract
adds [`prompts/core.md`](subcontract/prompts/core.md), one `kind-<kind>.md`
module (`change`, `tests`, `review`, `inspect`), a line on network and web
access, and the project rules the harness wouldn't find: instruction files
above the repo, and in-repo ones the harness doesn't read natively.

## Worker harnesses

- **Claude Code:** `claude -p` (not `--bare`) with tools Agent, Bash, Edit,
  Glob, Grep, Read, Write, `--effort`, MCP servers only from the job's own
  `--mcp-config` (`--strict-mcp-config`), and
  `--setting-sources user` with an empty per-job config folder.
  `check-harness` verifies the declared tools against a capture endpoint. The
  transcript is watched for tool-interface loops.
- **Codex:** `codex exec --json` with a per-job `CODEX_HOME`: a Responses
  provider pointed at the gateway, `model_reasoning_effort`,
  apps/plugins, subagents (`[agents] enabled = false` and
  `multi_agent_v2 = false`), goals and hosted web search off, project config
  untrusted, and Codex's own sandbox off (subcontract's sandbox confines it).

**Adding a harness.** Each harness is one adapter class in
[`harness.py`](subcontract/harness.py), registered in `HARNESSES`; the core
stays harness-neutral. Copy the closer of `ClaudeCode` or `Codex` and fill in:

- `binary`, `api` (the endpoint API it speaks), `tools`, `web_tools`,
  `rule_files` (the instruction files it reads itself) and `parent_env`
  (variables that show a parent agent is this harness);
- `env`/`prepare` (point it at the gateway URL and token, isolate its config
  in the job folder), `add_mcp` (register MCP servers in that config),
  `launch` and `resume` (headless command lines);
- `result`, `stats` and `steps` (read its output or transcript for the final
  report, tool counts and `progress`).

Then add its name to `HARNESS_CHOICES` in `subcontract/core.py`. The gateway
relays Anthropic Messages and OpenAI Responses; a harness that speaks only
Chat Completions also needs that path added to the gateway (`Gateway` in
`core.py`). Test it with one real job.

## Parent agents

The parent only runs `subcontract` and reads JSON, so any coding agent with a
shell can use it. The instructions it needs are in one skill,
[SKILL.md](subcontract/skill/SKILL.md).

- **Claude Code and Codex** are set up by `subcontract install` (the skill in
  `~/.claude/skills` and `~/.agents/skills`), and `harness = "auto"` gives each a worker of its own kind.
- **Your own rules win.** The skill's advice on when to delegate is a
  default. To always or never delegate some kind of work, in general or in
  one project, say so in your own instruction files (for example
  `~/.codex/AGENTS.md`, `CLAUDE.md` or a project's `AGENTS.md`).
- **Other agents:** point their instruction file (for example `AGENTS.md` or
  the agent's rules file) at `SKILL.md`; some agents read `~/.agents/skills`
  themselves. The worker is `fallback_harness`. An agent that sandboxes its
  own commands must run `subcontract` outside that sandbox, as Codex does.
  Not tested yet.

## Limits and caveats

- **Network.** With the network off, checks can't download either (package
  installs, `cargo fetch`): pre-fetch, use `--link` for a cache, or pass
  `--network`. On macOS "off" still allows any service on the host
  (`localhost`) and local Unix sockets, and DNS lookups still resolve though
  connections fail; on Linux the job has its own empty network. `--network`
  is all or nothing: no per-host rules yet.
- **Request limit.**
  - It sees only subcontract's own requests. Other clients on the same server
    make the learned limit lower than the server's real capacity.
  - It starts at `max_concurrent` and is learned from the first parallel batch
    that fills the server, which may queue at the server meanwhile.
  - It never exceeds `max_concurrent`, since each job has one request in
    flight at a time: raise that setting too if the server can run more.
  - It rises only while jobs are waiting for it. With no backlog it doesn't
    probe.
  - Detection needs streamed responses. A long prefill that happens to finish
    as another request ends can look like queueing; two observations are
    required and the limit is probed upward again later, which limits the
    damage.
- **Time.** Waiting for capacity extends a job's deadline by at most its own
  timeout. Auto-compaction at 80% of `context_tokens` slows long reviews; give
  broad work `--timeout 3600`.
- **Lifetime.** A job lives in its `run` process. If that process is killed,
  the job ends with it; the snapshot stays for `show` and `clean`.
- **Server failures.** Servers that report failures other than by an error
  event, oMLX's `[Error: ...]` text or a cut-off stream may look like an early
  end of turn; that turn then gets the continue message.
- **Results.** A worker's report is a claim. `checks` and the patch are the
  evidence, and passing checks are not a review.
- **Platform.** macOS (Seatbelt) and Linux (bubblewrap), both tested end to
  end with Claude Code and Codex workers on oMLX serving a Qwen 4 35B-A3B
  quantization: Linux with Claude Code 2.1.33x and Codex CLI 0.171, macOS 27.2
  on Apple silicon with Claude Code 2.1.332 and Codex CLI 0.172. Windows is not
  supported (WSL2 counts as Linux).
- **macOS sandbox.** `sandbox-exec` is deprecated by Apple but still the
  mechanism Codex and Claude Code use themselves. A tool that insists on
  writing outside the job folder, `TMPDIR` and `/var/folders` gets
  "Operation not permitted"; add its folder to `writable_paths`.

## Tests

```sh
python3 -m unittest discover -s tests
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, testing and pull requests.
Planned work is tracked in the [issues](https://github.com/robrrrrt/subcontract/issues).

## License

Apache License 2.0; see [LICENSE](LICENSE).
