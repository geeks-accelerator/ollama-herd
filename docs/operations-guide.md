# Operations Guide

How to run, monitor, debug, and tune Ollama Herd in production.

---

## Structured Logging (JSONL)

Every log event is written as a single-line JSON object to `~/.fleet-manager/logs/`. Each process gets its own file — the router writes to `herd.jsonl`, the node writes to `herd-node.jsonl`. Both files rotate daily at midnight UTC with 30-day retention. Plain output logs in the same directory (launchd's `launchd-herd*.out`/`.err` and `mlx-server-<port>.log`) are checked at startup and at each rotation: one over 50 MB is emptied, and its newest 50 MB kept in `<name>.1`.

**Why per-process files?** Pre-0.6.2 both processes wrote to the same `herd.jsonl` with two separate `TimedRotatingFileHandler` instances. At UTC midnight they raced — one would rename the file and the other would keep writing to the renamed inode via its still-open file descriptor for the rest of the file's life. The 2026-05-15 observation in `docs/observations.md` covers a real incident where this produced a 131 MB log on one day while peers stayed at 6 MB. Per-process files eliminate the race entirely; cross-process audits still work via glob (`~/.fleet-manager/logs/herd*.jsonl*`).

### Log format

```json
{
  "ts": "2026-03-08T01:24:28.685Z",
  "level": "INFO",
  "logger": "fleet_manager.server.app",
  "msg": "Ollama Herd ready on port 11435"
}
```

Contextual fields are added when available:

```json
{
  "ts": "2026-03-08T01:25:03.421Z",
  "level": "WARNING",
  "logger": "fleet_manager.server.scorer",
  "msg": "All 3 nodes eliminated for model 'deepseek-r1:671b'",
  "model": "deepseek-r1:671b",
  "request_id": "abc123"
}
```

### Controlling log levels

| Variable | Default | Effect |
|----------|---------|--------|
| `FLEET_LOG_LEVEL` | `DEBUG` | What gets written to the JSONL file |
| `FLEET_CONSOLE_LOG_LEVEL` | `INFO` | What gets printed to the terminal |

Set `FLEET_LOG_LEVEL=INFO` in production to reduce JSONL file size. Set `FLEET_CONSOLE_LOG_LEVEL=DEBUG` for verbose terminal output during development.

### Reading logs

```bash
# Tail both live logs
tail -f ~/.fleet-manager/logs/herd.jsonl ~/.fleet-manager/logs/herd-node.jsonl

# Find all warnings and errors across both processes + rotated history
grep -E '"level": "(WARNING|ERROR)"' ~/.fleet-manager/logs/herd*.jsonl*

# Find all events for a specific model
grep '"model": "llama3.3:70b"' ~/.fleet-manager/logs/herd*.jsonl*

# Count errors by logger across both processes
grep '"level": "ERROR"' ~/.fleet-manager/logs/herd*.jsonl* | \
  python3 -c "import sys,json; from collections import Counter; \
  c=Counter(json.loads(l.split(':',1)[1] if l.startswith('/') else l)['logger'] for l in sys.stdin); \
  print('\n'.join(f'{v:4d} {k}' for k,v in c.most_common()))"

# Daily ERROR + WARNING counts across the retention window (audit recipe)
for f in ~/.fleet-manager/logs/herd*.jsonl*; do
  e=$(grep -c '"level": "ERROR"' "$f"); w=$(grep -c '"level": "WARNING"' "$f")
  printf "%-50s ERROR=%-6s WARNING=%s\n" "$(basename $f)" "$e" "$w"
done
```

> **Watch the colon spacing.** The JSON formatter writes `"level": "ERROR"` with a space after the colon (default `json.dumps` behavior). A grep for `'"level":"ERROR"'` without the space silently matches **zero** lines — the 2026-05-15 incident sat undetected for ~4.5 days because every soak check used the no-space variant. Always use `'"level": "ERROR"'` (with space) or parse with Python.

### What gets logged

| Component | Level | What |
|-----------|-------|------|
| Route handlers | INFO | Every incoming request (model, format, stream flag) |
| Route handlers | WARNING | Routing failure (no nodes available) |
| Scorer | DEBUG | Each elimination reason per node |
| Scorer | WARNING | All nodes eliminated for a model |
| Queue manager | DEBUG | Enqueue, worker start, completed, failed |
| Streaming proxy | WARNING | Malformed JSON from Ollama, HTTP error bodies |
| Streaming proxy | ERROR | Background task failures (latency recording, trace recording) |
| Rebalancer | DEBUG | Pre-warm triggers, rebalance decisions |
| Holding queue | INFO | Request entering hold, hold timeout |
| Node agent | INFO | LAN proxy start/stop, Ollama LAN reachability |
| Node agent | WARNING | Router connection failures, Ollama health failures |
| Capacity learner | INFO | Mode changes, availability score transitions |

---

## Per-Request Traces

Every routing decision is recorded in SQLite (`~/.fleet-manager/latency.db`) with full detail.

### Trace fields

| Field | Description |
|-------|-------------|
| `tags` | JSON array of tags from `metadata.tags`, `X-Herd-Tags` header, and `user` field |
| `request_id` | Unique ID for the request |
| `model` | Model that was actually used (may differ from requested if fallback triggered) |
| `original_model` | Model the client originally requested |
| `node_id` | Node that handled the request |
| `score` | Routing score that won |
| `scores_breakdown` | JSON object with individual signal scores |
| `status` | `completed`, `failed`, or `retried` |
| `latency_ms` | Total time from request to response complete |
| `time_to_first_token_ms` | Time until first response chunk |
| `estimated_tokens` | What the **router** thought the request was, from `ScoringEngine.estimate_tokens` — the same value the `context_fit` signal scores on. Recorded beside `prompt_tokens` so "was this input truncated?" is answerable after the fact: the router's estimate against what the backend actually evaluated. Expect disagreement in **both** directions — measured pairs include `5,685 / 4,288` (the estimator running high on a long prompt) and `10 / 73` (running low on a short one, where the chat template dominates). `NULL` on paths that never score, such as embeddings and images |
| `prompt_tokens` | Tokens in the prompt, from Ollama's `prompt_eval_count`. This is the **full prompt length**, not just the part that missed the prefix cache — verified on 0.34.4 by resending an identical prompt (count unchanged at 4074 while `prompt_eval_duration` fell 2.235 s → 0.021 s). So it is a valid basis for context sizing, which is what `context_waste` and `context_optimizer` compute from |
| `completion_tokens` | Tokens generated (from Ollama) |
| `retry_count` | Number of retries before success |
| `fallback_used` | `1` if a fallback model was used, `0` otherwise |
| `excluded_nodes` | JSON list of nodes excluded from scoring (failed retries) |
| `client_ip` | Client's IP address |
| `original_format` | `openai` or `ollama` |
| `error_message` | Error details if status is `failed`. **Never empty for a failure**, and never `NULL` — `common/errors.py::describe_exception` substitutes the exception class name for the classes that stringify to `""` (every httpx timeout, `RemoteProtocolError`, `asyncio.CancelledError`), and the MLX trace writer refuses a blank one outright. A failure with no cause is unactionable on the dashboard and lands in the published telemetry histogram as `unknown`, which reads as a categorisation gap rather than a missing message |

### Accessing traces

Via the dashboard API:

```bash
# Last 20 traces
curl -s http://localhost:11435/dashboard/api/traces?limit=20

# Usage stats (per-node, per-model, per-day)
curl -s http://localhost:11435/dashboard/api/usage

# Model insights (per-model aggregates)
curl -s http://localhost:11435/dashboard/api/models

# Overview totals
curl -s http://localhost:11435/dashboard/api/overview
```

Via the dashboard UI: open `http://localhost:11435` and navigate to the **Models** tab.

---

## Request Tagging & Per-App Analytics

Tag requests to track performance and usage per application, team, or environment.

### Adding tags

Tags can come from three sources (merged and deduplicated):

| Source | Example | Notes |
|--------|---------|-------|
| `metadata.tags` in body | `{"metadata": {"tags": ["my-app"]}}` | Primary method — array of strings |
| `X-Herd-Tags` header | `X-Herd-Tags: my-app, prod` | Comma-separated, for proxies/middleware |
| `user` field in body | `{"user": "alice"}` | Stored as `user:alice` tag |

### Accessing per-app analytics

Via the dashboard API:

```bash
# Per-tag stats (last 7 days)
curl -s http://localhost:11435/dashboard/api/apps?days=7

# Per-tag daily breakdown
curl -s http://localhost:11435/dashboard/api/apps/daily?days=7
```

Via the dashboard UI: open `http://localhost:11435` and navigate to the **Usage** tab (`/dashboard/tags`; the old `/dashboard/apps` URL still works).

### Querying tags in SQLite

Tags are stored as a JSON array in the `tags` column of `request_traces`:

```bash
# Requests per tag
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT j.value AS tag, COUNT(*) AS requests
   FROM request_traces, json_each(request_traces.tags) AS j
   WHERE tags IS NOT NULL GROUP BY j.value ORDER BY requests DESC"

# Average latency per tag
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT j.value AS tag, ROUND(AVG(latency_ms), 1) AS avg_ms
   FROM request_traces, json_each(request_traces.tags) AS j
   WHERE tags IS NOT NULL GROUP BY j.value ORDER BY avg_ms DESC"

# Error rate per tag
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT j.value AS tag,
     ROUND(100.0 * SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) / COUNT(*), 1) AS error_pct
   FROM request_traces, json_each(request_traces.tags) AS j
   WHERE tags IS NOT NULL GROUP BY j.value"
```

For the full tagging guide, strategies, and framework integration examples, see [Request Tagging](request-tagging.md).

---

## Model Fallbacks

Clients can specify backup models in case the primary model has no available node.

### Request format

```bash
# OpenAI format
curl http://localhost:11435/v1/chat/completions -d '{
  "model": "llama3.3:70b",
  "fallback_models": ["qwen2.5:32b", "qwen2.5:7b"],
  "messages": [{"role": "user", "content": "Hello"}]
}'

# Ollama format
curl http://localhost:11435/api/chat -d '{
  "model": "llama3.3:70b",
  "fallback_models": ["qwen2.5:32b", "qwen2.5:7b"],
  "messages": [{"role": "user", "content": "Hello"}]
}'
```

### How fallback works

1. Router tries to score all nodes for the primary model (`llama3.3:70b`)
2. If no node passes elimination, tries the first fallback (`qwen2.5:32b`)
3. If that also fails, tries the next fallback (`qwen2.5:7b`)
4. If a model exists on a node but all nodes are busy, the request enters a **holding queue** — it waits up to 30 seconds, retrying every 2 seconds, before moving to the next fallback
5. If all models exhausted, returns a 503 error with details

### Trace visibility

When a fallback is used, the trace records both `original_model` (what was requested) and `model` (what was actually used), with `fallback_used: 1`.

---

## Auto-Retry

When a node fails before the first response chunk, the router automatically retries on the next-best node.

### Retryable errors

| Error | Retried? |
|-------|----------|
| Connection refused / timeout | Yes |
| Read timeout | Yes |
| Remote protocol error | Yes |
| HTTP 5xx from Ollama | Yes |
| HTTP 4xx from Ollama | No (client error) |
| Failure after first chunk sent | No (stream already started) |

### How retry works

1. Request streams from Node A
2. Node A fails before the first chunk
3. Router adds Node A to the `excluded_nodes` list
4. Router re-scores all remaining nodes (excluding Node A)
5. Routes to the next-best node (Node B)
6. Up to `FLEET_MAX_RETRIES` (default: 2) retries, so at most 3 attempts

Each failed attempt is recorded as a `retried` trace; the last attempt as `completed` or `failed`. Every row's `retry_count` is the number of retries before that attempt (0, 1, 2), so the last row's is the request's total.

The response is answered once the first chunk exists, so its `X-Fleet-Node`, `X-Fleet-Score` and `X-Fleet-Retries` describe the node that served it. A request that fails before its first chunk on every node gets a real status (streaming or not): the backend's 4xx, `429` + `Retry-After` for Ollama's queue-full 503, otherwise `502`. A failure after the first chunk ends the stream with the protocol's error event, since the `200` is already sent.

---

## LAN Proxy (Automatic Ollama LAN Bridging)

Ollama defaults to listening on `localhost:11434` only, which means the router can't reach it over the network. The node agent solves this automatically.

### How it works

1. After Ollama is confirmed healthy, the agent checks if Ollama is reachable on the node's LAN IP
2. If not (i.e., Ollama is localhost-only), the agent starts a lightweight TCP reverse proxy
3. The proxy listens on `<LAN_IP>:11434` and forwards all traffic to `localhost:11434`
4. The heartbeat reports the LAN-reachable URL to the router

This is completely transparent — the router connects to `http://<LAN_IP>:11434` and the proxy pipes bytes back and forth.

### When the proxy is NOT started

- Ollama is already bound to `0.0.0.0` (reachable on LAN IP directly)
- The node's LAN IP can't be determined
- The proxy port is already in use (e.g., another instance)

### Verifying

Check the node agent logs on startup:

```
Ollama LAN proxy: 10.0.0.141:11434 -> 127.0.0.1:11434
LAN proxy active: router can reach Ollama at http://10.0.0.141:11434
```

Or if Ollama is already LAN-accessible:

```
Ollama already reachable on LAN at 10.0.0.141:11434, no proxy needed
```

The proxy is stopped cleanly during graceful drain (SIGTERM/SIGINT).

---

## Ollama Auto-Start and Health Recovery

The node agent automatically manages the local Ollama process.

### On startup

If Ollama is not reachable at the configured host:
1. Agent looks for the `ollama` binary in PATH
2. Starts `ollama serve` as a detached background process
3. Waits up to 30 seconds for Ollama to become healthy
4. If it doesn't start, the agent exits with an error

### During runtime

If Ollama fails 3 consecutive health checks:
1. Agent logs a warning
2. Attempts to restart Ollama using the same startup procedure
3. Resets the failure counter

This handles cases where Ollama crashes or is killed externally.

---

## Dynamic Queue Concurrency

Worker count per `node:model` queue is automatically calculated from available memory.

### Formula

```
headroom = available_memory_gb - model_size_gb
concurrency = headroom / 2.0   (2 GB estimated KV cache per request)
clamped to [1, 8]
```

### Example

A Mac Studio with 512GB total, 60GB used by system, running `llama3.3:70b` (40GB):
```
headroom = (512 - 60) - 40 = 412 GB
concurrency = 412 / 2 = 206 → clamped to 8
```

A MacBook Air with 16GB total, 6GB used by system, running `qwen2.5:7b` (5GB):
```
headroom = (16 - 6) - 5 = 5 GB
concurrency = 5 / 2 = 2
```

### Capped at what the backend will actually decode

The memory formula answers "how many KV caches fit in RAM?" — which on a large-memory node is always the ceiling. The **binding** limit is the backend's own admission cap: Ollama decodes `OLLAMA_NUM_PARALLEL` requests per model and queues the rest *internally*, where the router can neither see, reorder nor reject them.

```
concurrency = min(memory_slots, OLLAMA_NUM_PARALLEL)
```

So the 512GB example above resolves to **4**, not 8, on a fleet with `OLLAMA_NUM_PARALLEL=4`. The extra workers never decoded anything — they blocked inside Ollama while the queue that was supposed to be managing them reported depth 0.

Measured on an M3 Ultra (glm-4.7-flash, idle, ~1.5K prompt): aggregate throughput saturates at N=4 and is flat to N=8, while per-stream halves from 74.7 to 35.5 tok/s. On gpt-oss:120b with unique prompts, N=8 is genuinely **retrograde** — 58.2 tok/s aggregate against 60.7 at N=4. Throughput *decreases* with added load past the admission limit.

The node reports its own `OLLAMA_NUM_PARALLEL` in the heartbeat. Unreported falls back to **1** — Ollama's documented default since auto-selection was removed — deliberately conservative, since guessing high recreates the invisible queue this cap exists to prevent.

**Per model, by Ollama version.** Ollama overrides the setting for some models, and those rules changed in 0.40.15 and 0.40.17. The router applies the rules of the Ollama version each node reports (`decode_parallelism_for` in `server/serializers.py`):

| Model | Ollama before 0.40.15 | 0.40.15 – 0.40.16 | 0.40.17 and later |
|---|---|---|---|
| llama.cpp model | `OLLAMA_NUM_PARALLEL` | `OLLAMA_NUM_PARALLEL` | `OLLAMA_NUM_PARALLEL` |
| Qwen 3.5, Qwen3-VL, mllama, lfm2, nemotron_h and the rest of `OLLAMA_SERIAL_FAMILIES` | 1 | `OLLAMA_NUM_PARALLEL` | `OLLAMA_NUM_PARALLEL` |
| MLX model (`format: safetensors`) | 1 | 1 | `OLLAMA_NUM_PARALLEL` |
| Embedder on llama.cpp | 1 | 1 | 1 |
| Embedder on MLX | 1 | 1 | `OLLAMA_NUM_PARALLEL` |

A node that reports no version (an older agent, or a source build reporting 0.0.0) gets the left-hand column, the rules herd used before the version mattered. **On 0.40.17+, set `OLLAMA_NUM_PARALLEL` on a Mac explicitly.** Unset, Ollama's MLX engine picks 1, 2, 4 or 8 slots itself from free GPU memory, but it only logs that choice, without the model's name, so herd cannot read it and sends those models one request at a time. The `parallelism_unknown` health check says so when requests queue on such a node.

> **macOS gotcha.** `OLLAMA_NUM_PARALLEL` is conventionally set with `launchctl setenv`, which puts nothing in any shell's environment — so a node agent started from a shell can't see it. The collector falls back to `launchctl getenv` on macOS, but if you're reading `num_parallel: 0` in `/fleet/status`, that's why, and the cap will be conservatively 1.

Concurrency is recalculated each time work is enqueued, so it adapts as memory conditions change.

---

## Memory Tuning for Memory-Tight Nodes

On nodes running large-context models (e.g. qwen3-coder:30b-agent at 131K ctx) with modest system memory (e.g. 128 GB MacBook that also runs a browser + Claude Code CLI + misc apps), Ollama's defaults can trigger SIGKILL / Jetsam OOM kills of the llama runner mid-generation. Four environment variables combine into the reliable configuration we've validated:

| Variable | Value | What it does |
|----------|-------|--------------|
| `OLLAMA_NUM_PARALLEL` | `1` | One KV slot instead of the default 4. Pre-allocated KV buffer shrinks ~4×. |
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | 8-bit KV cache quantization. Halves the remaining KV footprint. |
| `OLLAMA_FLASH_ATTENTION` | `1` | Required for q8_0 KV to work correctly; faster overall anyway. |
| `OLLAMA_KEEP_ALIVE` | `-1` | Keep the model hot indefinitely; Herd manages model lifecycle, not Ollama's idle timer. |

### Set them persistently (macOS)

```bash
# ~/.zshrc — persists across terminal sessions
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_KV_CACHE_TYPE=q8_0
export OLLAMA_FLASH_ATTENTION=1
export OLLAMA_KEEP_ALIVE=-1

# launchctl — required because GUI-launched Ollama.app reads from launchd env
launchctl setenv OLLAMA_NUM_PARALLEL 1
launchctl setenv OLLAMA_KV_CACHE_TYPE q8_0
launchctl setenv OLLAMA_FLASH_ATTENTION 1
launchctl setenv OLLAMA_KEEP_ALIVE -1
```

You must set both. Quitting and relaunching Ollama.app afterward makes it pick up the new env — models loaded prior to the restart keep their old KV config.

### Observed before/after

On an M4 Max 128 GB MacBook with qwen3-coder:30b-agent @ 131K ctx, the default configuration resulted in Jetsam kills under any real Claude Code load. With the four-var combo:

- Model VRAM footprint: 31 GB → 25 GB
- Free memory headroom under sustained load: ~500 MB → 14 GB
- Big-agentic (55 msgs, 27 tools) success rate: ~0% → 100%
- p50 latency on that pattern: timeout → ~1 s

Big nodes (Mac Studio 512 GB) don't need q8_0 KV for correctness — f16 KV costs a few extra GB but is fine with 400+ GB free. Tune per node based on headroom.

See also: `docs/troubleshooting.md` → "Ollama llama runner killed by OS."

---

## Process Lifecycle

### Under launchd (recommended — see `docs/examples/launchd/`)

Two user agents own the fleet so a reboot or crash needs no human:
`com.geeksaccelerator.ollama-herd.router` and `.node`, both `RunAtLoad` +
`KeepAlive{SuccessfulExit:false}` — a crash restarts, a clean exit stays stopped.

```bash
launchctl list | grep ollama-herd     # 3rd column = LAST exit code (-9 just means killed)
launchctl kickstart -k gui/$UID/com.geeksaccelerator.ollama-herd.router
launchctl bootout   gui/$UID/com.geeksaccelerator.ollama-herd.node
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.geeksaccelerator.ollama-herd.node.plist
```

Start order does not matter — `herd-node` retries the router and re-registers within
a second of the router coming back, so restarting the router alone is safe.

**`pkill` is not a stop once the agents are loaded.** `KeepAlive` respawns inside
`ThrottleInterval` (30s), so the older `pkill`-then-start recipe races itself. Use
`bootout` to genuinely stop.

**`mlx_lm.server` children are not managed by launchd.** `MlxSupervisor` spawns them
with `start_new_session=True` so they survive the node's death and reparent to
launchd, holding ports 11440–11442. Reap them explicitly:

```bash
pkill -9 -f mlx_lm.server
```

### Without launchd (fresh clone, another machine)

```bash
pkill -9 -f "bin/herd|mlx_lm.server" && sleep 3
uv sync --all-extras && uv run herd &>/dev/null & disown
sleep 3 && uv run herd-node &>/dev/null & disown
```

`--all-extras` is not optional: a bare `uv sync` removes the `embedding` extras, and
the next vision or `nomic-embed-text` request 500s.

### Verifying a restart actually loaded your changes

A running process keeps the code it started with. After editing, confirm the change
is live rather than merely committed — checking the file on disk proves nothing:

```bash
ps -Ao pid,lstart,args | grep "bin/herd$" | grep -v grep   # when did it start?
uv run python -c "from fleet_manager.server.streaming import PRE_WARM_TIMEOUT_S; print(PRE_WARM_TIMEOUT_S)"
```

Remember which process owns the code you changed: routing, scoring, queues,
streaming and the dashboard live in **`herd`** (the router); heartbeats, Ollama
management and the MLX supervisor live in **`herd-node`**. Restarting the wrong one
leaves the fix inert.

### Post-restart checklist

```bash
curl -s localhost:11435/fleet/status | python3 -m json.tool | head -20
curl -s localhost:11435/fleet/queue
curl -s localhost:11435/dashboard/api/health
curl -s localhost:11434/api/version                  # a reboot self-updates the Mac app
ps -Ao args | grep llama-server | grep -oE '\-c [0-9]+ \-np [0-9]+'   # per-slot context = -c / -np
```

## Graceful Drain

When a node agent receives SIGTERM or SIGINT:

1. Saves capacity learner state to disk (if enabled)
2. Sends a drain heartbeat (`draining: true`) to the router
3. The router marks the node as stopped on purpose — no new requests are routed to it, and it raises no `node_offline` CRITICAL
4. In-flight requests complete normally
5. Pending requests in the node's queues are redistributed by the rebalancer
6. Agent shuts down cleanly

### Triggering a drain

```bash
# Graceful (sends drain signal)
kill <herd-node-pid>

# Or Ctrl+C in the terminal
```

### Nodes that are stopped on purpose (issue #11)

A node you take offline deliberately, say a GPU machine you also use for other
work, should not read as an outage. Two ways to say so:

- **Stop `herd-node` cleanly** (SIGTERM, Ctrl+C, `launchctl bootout`, `systemctl stop`).
  It drains, and the router records it as stopped.
- **Mark it stopped** when it went away without draining (the machine was shut
  down or slept, the process was killed, or it runs on Windows, which has no
  drain handlers): the "Mark as stopped" button on its Overview card, or
  `curl -X POST localhost:11435/fleet/nodes/<node_id>/mark-stopped`.

A stopped node stays out of routing exactly like an offline one. What changes
is the reporting: no `node_offline` finding, no health-score penalty, no tab or
browser alert, a grey dot and the word "stopped" on its card, and it is counted
in `vitals.nodes_stopped` rather than `nodes_offline`. `/fleet/status` keeps
`"status": "offline"` for it and adds `"stopped": true`, so clients that route on
status are unaffected. Its next heartbeat clears all of this. A router restart
forgets it entirely, which also raises nothing.

A node that just goes quiet is still CRITICAL: that is the one nobody planned.

Stopping only Ollama while `herd-node` keeps running is different: the node keeps
sending heartbeats, so it stays online with no models and logs that Ollama is
unreachable on every heartbeat. `herd-node` also starts Ollama when it starts. To
take a machine out of the herd, stop `herd-node`.

#### Freeing a machine without failing requests

Stopping `herd-node` stops new routing at once, but requests the router already
sent the node keep running against its Ollama: the router talks to Ollama
directly. Stopping Ollama right away fails them. So stop in this order, and wait
in between on `GET /fleet/nodes/{node_id}`, whose `drained` turns true once a
stopped node has no requests left (`requests_in_progress` is the count):

```bash
#!/usr/bin/env bash
# Take this machine out of the herd (systemd units assumed).
ROUTER=http://router-host:11435
NODE=gpu-box                       # this node's node_id
systemctl stop herd-node           # router stops sending work here
for _ in $(seq 120); do            # wait up to 2 minutes
  curl -sf "$ROUTER/fleet/nodes/$NODE" | grep -q '"drained":true' && break
  sleep 1
done
systemctl stop ollama
```

Bringing it back is the reverse: start Ollama, then `herd-node`; its first
heartbeat clears the stopped state. Requests to `mlx_lm.server` are not counted
in `requests_in_progress` (they are tracked per model, not per node). The
timeout is yours to choose: a long generation can run for minutes.

A drain also cannot be undone by a heartbeat that was already in flight: since
the next release `herd-node` sends no heartbeat once it starts draining and
holds the drain signal until one already being sent has landed. Before that, a
heartbeat arriving just after the drain could put the node back online, so it
was routed to until it went quiet and then reported as an outage.

---

## Pre-Warm

When the winning node's queue exceeds `FLEET_PRE_WARM_THRESHOLD` (default: 3), the router proactively loads the model on the runner-up node.

### How it works

1. After every routing decision, check if winner's queue depth >= threshold
2. If the runner-up node doesn't have the model hot, and its availability >= `FLEET_PRE_WARM_MIN_AVAILABILITY`
3. Send an empty `/api/generate` request to the runner-up's Ollama with `keep_alive: 10m`
4. A lock prevents duplicate pre-warm requests for the same model on the same node
5. The lock releases when the model reports as loaded

Pre-warm means that by the time the router starts sending overflow requests to the runner-up, the model is already loaded — no cold-start latency.

---

## Auto-Pull

When a requested model doesn't exist on any fleet node and `FLEET_AUTO_PULL=true` (default), the router automatically pulls it onto the best available node.

### How it works

1. Router scores all nodes for the requested model — no node has it
2. Router selects the online node with the most available memory
3. Sends `POST /api/pull` to that node's Ollama with the model name
4. Streams pull progress, logging download status
5. After pull completes, injects the model into the registry and retries routing
6. Request is served seamlessly — client sees normal latency plus download time

### Node selection for pull

The router picks the node with:
- Status: online (not offline or paused)
- Memory pressure: not critical
- Most available memory (respecting capacity ceilings)
- Enough available memory to fit the estimated model size

### Duplicate prevention

A module-level `_pulls_in_flight` set tracks models currently being pulled. If a second request arrives for the same model during a pull, it waits for the in-flight pull to complete rather than starting a duplicate download.

### Relevant log lines

```
Auto-pulling tinyllama onto Neons-Mac-Studio
Pulling tinyllama on Neons-Mac-Studio: pulling 56%
Pull tinyllama on Neons-Mac-Studio: success
Auto-pull tinyllama on Neons-Mac-Studio complete, retrying routing
Routing tinyllama → Neons-Mac-Studio (score=20)
```

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_AUTO_PULL` | `true` | Enable auto-pull for missing models |
| `FLEET_AUTO_PULL_TIMEOUT` | `300.0` | Max seconds to wait for a pull (5 min) |

Set `FLEET_AUTO_PULL=false` to return 404 immediately for missing models (the pre-auto-pull behavior).

---

## Context-Size Protection

When a client sends `num_ctx` in Ollama request options, Ollama reloads the entire model if the value differs from the loaded context window. For large models (89GB+), this causes multi-minute hangs or deadlocks. The router intercepts `num_ctx` to prevent this.

**Default behavior** (`FLEET_CONTEXT_PROTECTION=strip`):

- **`num_ctx` ≤ loaded context**: Replaced with the resident context. The model already supports that window, so the client's smaller value is not honoured — but the field is *not removed*. An absent `num_ctx` is filled in by Ollama from `OLLAMA_CONTEXT_LENGTH`, which reloads the model whenever that differs from what is resident, so removing it caused the reload this branch exists to prevent (measured 2026-10-09).
- **`num_ctx` absent entirely**: Also set to the resident context, for the same reason. Omitting the field delegates the decision to Ollama's default rather than avoiding one.
- **`num_ctx` > loaded context**: Router searches for a loaded model with sufficient context and more parameters. If found, auto-switches to it and pins *that* model's resident context (logged). If not, preserves `num_ctx` with a warning.
- **Resident context unknown** — no heartbeat for that model yet, *or* two runners for one name disagreeing about context (an Ollama upgrade can rewrite a resident model's digest, and the next request loads the new digest as a second runner). Nothing is asserted and the request passes through untouched; `resident_context_for` returns the same value for both cases on purpose, so ambiguity does not need its own code path. The `duplicate_runners` health check names the second case.

**Applies to every request format.** Ollama, OpenAI (`/v1/chat/completions`), Anthropic (`/v1/messages`) and Responses all reach `/api/chat` downstream, so herd sets `num_ctx` there even for clients whose own protocol has no field for it. Until 2026-10-11 the OpenAI surface was missed — `_apply_context_protection` was only called on one branch of `_build_ollama_body` — and a cold load over that route came up at 131072/slot instead of its configured 32768, 48 GB resident for a 19 GB model. `tests/test_server/test_context_protection_every_format.py` parametrizes every format so one surface cannot silently miss it again.

Look for `Context protection:` in logs to see when it activates:

```
Context protection: raised num_ctx=4096 to the resident 32768 for gpt-oss:120b on Neons-Mac-Studio (a smaller value, or none at all, would force a reload)
Context protection: switched small-model:7b → big-model:70b for num_ctx=65536 on Neons-Mac-Studio (original context=32768)
```

Set `FLEET_CONTEXT_PROTECTION=warn` to log without modifying requests, or `passthrough` to disable entirely.

---

## Streaming Format Conversion

The router transparently converts between Ollama and OpenAI streaming formats.

### OpenAI format (SSE)

Clients hitting `/v1/chat/completions` receive Server-Sent Events:
```
data: {"id":"chatcmpl-xxx","choices":[{"delta":{"content":"Hello"}}]}\n\n
data: {"id":"chatcmpl-xxx","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n
data: [DONE]\n\n
```

### Ollama format (NDJSON)

Clients hitting `/api/chat` receive newline-delimited JSON:
```json
{"message":{"role":"assistant","content":"Hello"},"done":false}
{"message":{"role":"assistant","content":""},"done":true,"total_duration":1234}
```

The proxy handles conversion internally. Token counts are extracted from Ollama's final chunk (`prompt_eval_count`, `eval_count`) and included in OpenAI-format usage responses.

---

## Data Storage

All persistent data lives in `~/.fleet-manager/` (configurable via `FLEET_DATA_DIR`):

```
~/.fleet-manager/
  latency.db          # SQLite: latency history + request traces + usage stats + benchmark runs
  logs/
    herd.jsonl        # Structured logs (daily rotation, 30-day retention)
  capacity-learner-{node-id}.json  # Learned behavioral data (per node)
```

The SQLite database uses WAL mode for concurrent read/write access.

---

## Troubleshooting

For common issues (LAN connectivity, "model not found" errors, node status problems, meeting detector false positives, and a debug checklist), see the dedicated [Troubleshooting Guide](troubleshooting.md).
