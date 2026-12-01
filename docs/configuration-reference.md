# Configuration Reference

All settings are configured via environment variables. No config files needed.

---

## Ollama environment (NOT `FLEET_`-prefixed — but herd's behaviour depends on it)

These belong to Ollama, not herd. They are documented here because getting them
wrong degrades the fleet in ways that look like herd bugs, and because two of them
interact multiplicatively.

**Set them where Ollama reads them**: `launchctl setenv` on macOS, `sudo systemctl
edit ollama` (an `Environment=` line) on Linux, a system environment variable on
Windows, then restart Ollama. herd-node reads `OLLAMA_NUM_PARALLEL` and
`OLLAMA_MAX_LOADED_MODELS` from the same places (its own environment first), and
`OLLAMA_NUM_PARALLEL` from the `-np` Ollama started each loaded model's runner with,
which wins. The router sends each node at most that many requests per model at once,
so a value herd cannot see means one at a time: the `parallelism_unknown` health check
says when that is happening. Ollama overrides the setting for some models, by version
(MLX models are parallel only from Ollama 0.40.17; see "Capped at what the backend will
actually decode" in the operations guide), and herd follows the node's reported version.
On a Mac with Ollama 0.40.17+, set the variable explicitly: unset, the MLX engine picks
its own slot count, which herd cannot see. **A herd-node in a container** sees neither the host's
services nor its processes: pass `-e OLLAMA_NUM_PARALLEL=<the same value>` to it.

| Variable | Recommended | Why |
|----------|-------------|-----|
| `OLLAMA_CONTEXT_LENGTH` | **the largest per-slot context the fleet needs** (e.g. `131072`) | See the warning below. Setting it *low* is the trap. |
| `OLLAMA_NUM_PARALLEL` | `4` | Becomes llama-server's `-np`. Also multiplies the context (below). |
| `OLLAMA_KEEP_ALIVE` | `-1` | Never unload. Note `-1` IS valid here, unlike `OLLAMA_MAX_LOADED_MODELS`. |
| `OLLAMA_MAX_LOADED_MODELS` | a positive integer (e.g. `10`) | `-1` is parsed as unsigned, fails, and silently falls back to a 3-model cap. |
| `OLLAMA_FLASH_ATTENTION` | `1` | |
| `LLAMA_ARG_CACHE_RAM` | measure first; `0` where it gets no hits | llama.cpp's own variable, read by the `llama-server` Ollama spawns. Caps its host-RAM prompt cache, default **8 GiB per loaded model**, which no size figure includes. See below. |

### ⚠️ `OLLAMA_CONTEXT_LENGTH` overrides herd's per-request `num_ctx`

Ollama launches llama-server with **`-c NumCtx × OLLAMA_NUM_PARALLEL`**, and
`OLLAMA_CONTEXT_LENGTH` sets `NumCtx`. Despite being documented as the value used
"unless otherwise specified", in practice it wins over the `num_ctx` herd injects
per request.

**It is also what fills an absent `num_ctx`** — which made it the active cause of
a model reverting its own configured context on every request until 2026-10-09.
Any request herd sends without the field gets this value, and Ollama reloads the
model when it differs from what is resident. See § Context Protection below.

Setting it *below* what a model needs is a silent, expensive mistake. Measured on
the reference fleet (2026-09-22 → 09-28), setting `32768` while `gpt-oss:120b`
needed `131072`:

| | before | after |
|---|---|---|
| per-slot context | 131,072 | 32,768 |
| llama.cpp prefix-cache hits | 5,772 | **770** |
| TTFT | ~1,010 ms | **~6,300 ms** |
| total latency | ~5,300 ms | ~10,500 ms |
| decode throughput | 76.2 tok/s | 76.1 tok/s — **unchanged** |

Decode was untouched, so every throughput metric stayed green while mean latency
doubled. It went unnoticed for six days. **Pin this to the largest context the
fleet needs and express per-model sizes via `FLEET_NUM_CTX_OVERRIDES`**, which herd
injects per request and which works correctly — a 131072-default box happily runs
`gpt-oss` at 131,072/slot and `gemma3:27b` at 32,768/slot simultaneously.

### Verifying the context a model actually got

`ollama ps` is **not** authoritative — it reported `CONTEXT 131072` for a model
whose launch args were `-c 524288 -np 4` (i.e. 131,072 per slot) *and* for one at
`-c 131072 -np 4` (32,768 per slot). Read the launch args:

```bash
ps -Ao args | grep llama-server | grep -oE '\-c [0-9]+ \-np [0-9]+'
# per-slot context = -c divided by -np
```

### `LLAMA_ARG_CACHE_RAM`: llama-server's prompt cache, up to 8 GiB per model

Every model Ollama loads runs in its own upstream `llama-server`, and each one keeps a
host-RAM **prompt cache**: saved KV states of earlier prompts, restored when a similar
prompt returns. The default limit is `--cache-ram 8192` MiB per process. Ollama never
passes the flag, `/api/ps` does not count the cache, and herd's resident estimates do
not either. On the Mac mini it was 7.8 GB of a 29 GB gemma3:27b, and got **0 hits in
100 lookups**.

Ollama passes its environment through to `llama-server`, which reads
`LLAMA_ARG_CACHE_RAM` (MiB; `0` disables it). **Measure the hit rate before choosing a
value.** A fleet whose conversations alternate on one slot may profit:

```bash
grep -c "found better prompt" ~/.ollama/logs/server.log        # hits
grep -c "looking for better prompt" ~/.ollama/logs/server.log  # lookups
```

Apply it like any `OLLAMA_*` variable (below), then confirm the load log says
`prompt cache is disabled` (or shows the new limit). Verified on the Mac mini
2026-10-04: gemma3 went from 29 GiB to 21.8 GiB, flat over distinct prompts.

**Making it survive a reboot takes two places, because two things can start Ollama at
login:**

1. **The Ollama app**, which reads launchd's user environment. `launchctl setenv` does
   not survive a reboot, so `docs/examples/launchd/com.geeksaccelerator.ollama-env.plist`
   re-applies it at every login. launchd may start Ollama first, and `setenv` only
   reaches processes started later, so 30 seconds in the agent also restarts Ollama's
   login job if its server lacks the variable.
2. **`herd-node` itself.** If Ollama is not up yet, it starts `ollama serve` with *its
   own* environment. That environment is fixed when launchd spawns `herd-node`, so
   whether it includes the `setenv` value depends on which login agent launchd starts
   first. Put the variable in the node plist's `EnvironmentVariables` as well, which
   does not depend on order:

   ```bash
   /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:LLAMA_ARG_CACHE_RAM string 0" \
     ~/Library/LaunchAgents/com.geeksaccelerator.ollama-herd.node.plist
   ```

   Then `bootout` + `bootstrap` the node agent; `kickstart` does not re-read the plist.

Verified by simulating the worst case, without a reboot: `launchctl unsetenv` (agent
not yet run), Ollama stopped, then the node agent started. `herd-node`, the `ollama
serve` it spawned, and gemma3's `llama-server` all carried `LLAMA_ARG_CACHE_RAM=0`.

**The app raced the agent and won on the first real reboot** (2026-11-23, Ollama 0.40.17
on macOS 27.2.1): both started in the same second, and Ollama ran without the variable.
The agent only set it then; the restart is the fix. Reproduced and verified: with Ollama
started without it, the agent restores it at the cost of about 1 second of Ollama
downtime, and leaves an Ollama that already has it alone. Not yet through another real
reboot. Check about a minute after login:

```bash
ps -E -ww -o command= -p $(pgrep -f "ollama serve" | head -1) | tr ' ' '\n' | grep LLAMA_ARG
```

### Applying a change

`launchctl setenv` only affects **newly launched** processes, and on macOS the Mac
app is the parent. Killing `ollama serve` is not enough — the Electron parent
(`Ollama.app/Contents/MacOS/Ollama`) inherited the old value at *its* launch and
re-passes it to every child it respawns. Quit the app itself, and reap orphaned
`llama-server` processes (they reparent to launchd, `ppid=1`, and keep serving at
the old context):

```bash
osascript -e 'quit app "Ollama"'
pkill -9 -f "Ollama.app/Contents/MacOS/Ollama"
pkill -9 -f "Ollama.app/Contents/Resources/llama-server"
open -a Ollama
curl -s localhost:11434/api/version     # ALWAYS re-verify; see below
```

Re-verify the version because anything that can bind `:11434` first will be served
transparently — a stray `homebrew.mxcl.ollama` agent once won that race and served
a six-month-old `0.16.3`. Also note a reboot silently self-updates the Mac app
(observed `0.32.9 → 0.32.13 → 0.32.15 → 0.33.0 → 0.34.2 → 0.34.4`), so check the
version after any restart, not just after a deliberate upgrade.

---

## Server Settings (`FLEET_` prefix)

### Network

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_HOST` | `0.0.0.0` | Bind address for the router |
| `FLEET_PORT` | `11435` | Listen port (Ollama default + 1) |
| `FLEET_CORS_ORIGINS` | `""` (off) | Browser CORS allow-list, Herd's equivalent of `OLLAMA_ORIGINS`. Comma-separated origins; `*` inside an origin is a wildcard (`http://localhost:*`, `chrome-extension://*`) and a bare `*` allows every origin. **Empty = no CORS handling at all** (no `Access-Control-*` headers, preflight `OPTIONS` returns 405), which is the behavior before this setting existed. See below. |

#### Browser clients and CORS (`FLEET_CORS_ORIGINS`)

Browser-based clients (Hollama, TypingMind, Chatbox web, Page Assist) call the router from a web page, so the browser sends a preflight `OPTIONS` and refuses to hand the page any response that lacks CORS headers. Desktop apps, CLIs and server-side integrations are unaffected by CORS either way.

```bash
# Allow one hosted client plus anything on localhost:
FLEET_CORS_ORIGINS=https://hollama.fernando.is,http://localhost:*
# Allow a browser extension:
FLEET_CORS_ORIGINS=chrome-extension://*
```

- **Default is off on purpose.** The router listens on `0.0.0.0` for the whole LAN, and its dashboard APIs can change settings. `*` lets any page you open in a browser on a machine that can reach the router read fleet data and call the API. Prefer naming origins.
- **One difference from `OLLAMA_ORIGINS`:** Ollama always allows a built-in set of localhost and app origins on top of your list. Herd adds nothing implicitly: only origins you list are allowed.
- Credentials are not allowed (Ollama doesn't allow them either). All `X-Fleet-*` response headers are exposed to the page.

### Heartbeat Monitoring

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_HEARTBEAT_INTERVAL` | `5.0` | Seconds between heartbeat checks |
| `FLEET_HEARTBEAT_TIMEOUT` | `15.0` | Seconds before a node is marked degraded |
| `FLEET_HEARTBEAT_OFFLINE` | `30.0` | Seconds before a node is marked offline |

### Scoring Weights

These control the 7-signal scoring engine. Each incoming request is scored across all candidate nodes. Higher total score wins.

| Variable | Default | Signal | Description |
|----------|---------|--------|-------------|
| `FLEET_SCORE_MODEL_HOT` | `50.0` | Thermal | Points for model currently loaded in memory |
| `FLEET_SCORE_MODEL_WARM` | `30.0` | Thermal | Points for model loaded within last 30 min (likely OS-cached) |
| `FLEET_SCORE_MODEL_COLD` | `10.0` | Thermal | Points for model on disk but not recently used |
| `FLEET_SCORE_MEMORY_FIT_MAX` | `20.0` | Memory | Max points for comfortable memory headroom |
| `FLEET_SCORE_QUEUE_DEPTH_MAX_PENALTY` | `30.0` | Queue | Max penalty for saturated queues |
| `FLEET_SCORE_QUEUE_DEPTH_PENALTY_PER` | `6.0` | Queue | Penalty per queued request (pending + in-flight) |
| `FLEET_SCORE_WAIT_TIME_MAX_PENALTY` | `25.0` | Wait | Max penalty based on estimated wait time |
| `FLEET_SCORE_ROLE_AFFINITY_MAX` | `15.0` | Affinity | Max points for device-model role match |
| `FLEET_SCORE_ROLE_LARGE_THRESHOLD_GB` | `20.0` | Affinity | Models above this size prefer large machines |
| `FLEET_SCORE_ROLE_SMALL_THRESHOLD_GB` | `8.0` | Affinity | Models below this size prefer small machines |
| `FLEET_SCORE_AVAILABILITY_TREND_MAX` | `10.0` | Capacity | Max points for node availability (capacity learning) |
| `FLEET_SCORE_CONTEXT_FIT_MAX` | `15.0` | Context | Max points (or penalty) for context window fit vs estimated tokens |

**Tuning guidance:**
- Increase `SCORE_MODEL_HOT` to more aggressively prefer hot models over empty queues
- Decrease `SCORE_QUEUE_DEPTH_PENALTY_PER` to tolerate deeper queues before spreading load
- Increase `SCORE_ROLE_AFFINITY_MAX` to more strongly enforce "big models on big machines"
- Increase `SCORE_CONTEXT_FIT_MAX` to more strongly prefer nodes with larger context windows for long inputs

### Rebalancer

The rebalancer runs continuously, moving pending requests from overloaded queues to better alternatives.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_REBALANCE_INTERVAL` | `5.0` | Seconds between rebalancer scans |
| `FLEET_REBALANCE_THRESHOLD` | `4` | Queue depth that triggers rebalancing |

### Auto-Pull

When a requested model doesn't exist on any fleet node, the router can automatically pull it onto the best available node and serve the request seamlessly.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_AUTO_PULL` | `true` | Auto-pull missing models onto the best available node |
| `FLEET_AUTO_PULL_TIMEOUT` | `300.0` | Max seconds to wait for a model pull to complete (5 min) |

The router selects the online node with the most available memory that can fit the estimated model size. Concurrent pulls of the same model are deduplicated. Disable with `FLEET_AUTO_PULL=false` to get a 404 for missing models instead.

### Context Protection

Prevents clients from triggering expensive Ollama model reloads by sending `num_ctx` in request options. When Ollama receives a `num_ctx` different from the loaded model's context window, it unloads and reloads the entire model — which can cause multi-minute hangs or deadlocks on large models.

**An absent `num_ctx` is not exempt from that.** Ollama fills a missing value from `OLLAMA_CONTEXT_LENGTH`, or from its GPU-memory heuristic when that is unset, and reloads the model when the result differs from what is resident. So "don't send it" is not the safe option — it delegates the choice to the environment. This is why `strip` mode **replaces** rather than removes (changed 2026-10-09; before that the override set by `FLEET_NUM_CTX_OVERRIDES` could not survive a single request after a correct cold load — see `docs/issues.md`).

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_CONTEXT_PROTECTION` | `strip` | How to handle client `num_ctx` values: `strip`, `warn`, or `passthrough` |

Modes:
- **`strip`** (default — "pin" would be the better name now): any request whose `num_ctx` is ≤ the resident context, *or absent entirely*, is sent with `num_ctx` set to the resident context. The client's smaller value is still not honoured; the field is just never left empty. Logs `Context protection: pinned/raised num_ctx=…` and records a `pinned` event. If `num_ctx` exceeds the resident context it is preserved with a warning, and the router first looks for a larger loaded model to switch to (whose own resident context is then pinned).
- **`warn`**: Keep `num_ctx` but log warnings about potential reload triggers. No pinning.
- **`passthrough`**: No intervention — pass `num_ctx` through to Ollama as-is, including leaving it absent.

A model with no heartbeat yet has no known resident context, so nothing is pinned and the request passes through untouched.

**Applies to every request format**, including OpenAI (`/v1/chat/completions`), Anthropic (`/v1/messages`) and Responses (`/v1/responses`) — herd calls `/api/chat` downstream regardless, so it sets `num_ctx` there on the client's behalf even when the client's own protocol has no field for it.

> **Corrected 2026-10-11.** This section previously said protection applied *only* to Ollama-format requests, on the reasoning that an OpenAI-format request has no `num_ctx` field. That was accurate about the client protocol and wrong about herd: `_apply_context_protection` was only called on the Ollama/Anthropic/Responses branch of `_build_ollama_body`, so OpenAI-format requests reached Ollama with **no `num_ctx` at all** and got whatever `OLLAMA_CONTEXT_LENGTH` or the GPU heuristic chose. Measured: a cold load of `glm-4.7-flash` over `/v1/chat/completions` came up at 131072/slot instead of its configured 32768 and sat at **48 GB resident for a 19 GB model**. Fixed, and `tests/test_server/test_context_protection_every_format.py` now parametrizes every format so one surface cannot silently miss the call again.

**One gotcha in the override keys.** `FLEET_NUM_CTX_OVERRIDES` is looked up against the **normalized** model name, and herd normalizes `glm-4.7-flash` to `glm-4.7-flash:latest`. A bare key therefore never matches, silently, and the model cold-loads at Ollama's default. **Write the key exactly as `ollama list` shows it, tag included** — or list both spellings, which is what this reference fleet does. `TestOverrideKeyNormalization` pins the current behaviour.

### Pre-Warm

Pre-warm proactively loads models on runner-up nodes before they're needed.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_PRE_WARM_THRESHOLD` | `3` | Winner's queue depth that triggers pre-warm on runner-up |
| `FLEET_PRE_WARM_MIN_AVAILABILITY` | `0.60` | Minimum node availability score to receive pre-warm (capacity learning) |

### Retry & Reaper

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_MAX_RETRIES` | `2` | Max retry attempts on node failure (before first chunk). Ollama's queue-full 503 (`maximum pending requests exceeded`) is **not** retried — it surfaces as `429` + `Retry-After` so a saturated node isn't piled higher. |
| `FLEET_STALE_TIMEOUT` | `600.0` | Seconds before in-flight requests are considered zombied and reaped (10 min) |
| `FLEET_CLIENT_MAX_IN_FLIGHT` | `0` | Max requests one client (by IP) may have in flight across all queues. `0` = unlimited (no production change). Set a positive value so one caller flooding the herd (e.g. an unthrottled benchmark) can't monopolize the box — excess is shed with `429` + `Retry-After` instead of queued. Anonymous callers (no IP) aren't capped. |
| `FLEET_CLIENT_CONCURRENCY_RETRY_AFTER` | `2` | `Retry-After` seconds returned on a client-concurrency `429`. |
| — | — | `FLEET_VRAM_FALLBACK` was **removed** (2026-11). A model that isn't loaded is loaded on a node with room; only when every node would have to evict a resident model is it served by a loaded model of the **same category** (never another). Per request, `X-Fleet-No-Fallback: true` or `"fallback": false` demands the exact model. |

### Device-Aware Scoring

When on (the default), the scorer uses each node's detected chip and memory bandwidth to rank candidates — an M3 Ultra Mac Studio (800 GB/s) outscores a MacBook Pro (300 GB/s) for big models even when both have plenty of free RAM. Nodes with unknown bandwidth fall back to the original memory-tier behaviour, so older agents and unrecognized chips keep working without any operator action.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_BANDWIDTH_AWARE_SCORING` | `true` | Signal 5 (role affinity) scales with memory bandwidth instead of flat memory tiers |
| `FLEET_QUEUE_PENALTY_BANDWIDTH_NORMALIZE` | `true` | Signal 3 (queue depth) divides penalty by each node's bandwidth share of the fleet — a queue of 4 on a 4× faster node is treated like a queue of 1 |

See `docs/plans/device-aware-scoring.md` for the math and expected
steady-state distribution under load (roughly proportional to each
node's bandwidth share of the fleet).

### Debug Request Capture

**DISABLED BY DEFAULT.** When enabled on an internal fleet, every inference request's full lifecycle is appended as one JSON line per request to `~/.fleet-manager/debug/requests.<date>.jsonl` on the router. Captures: original client body, translated Ollama body, reconstructed response, prompt/completion tokens, latency, TTFT, error, status, tags. Intended for reproducing failures on trusted fleets where you own every caller. **Never enable on a public gateway** — this records user prompts and responses verbatim.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_DEBUG_REQUEST_BODIES` | `false` | Set to `true` to enable full request/response capture |
| `FLEET_DEBUG_REQUEST_RETENTION_DAYS` | `7` | Auto-prune daily log files older than this. `0` disables pruning |

Replay captured requests with `scripts/replay-debug-requests.py` — e.g. `--list`, `--failures-only --since 1h`, or `--request-id <id>`.

### Dynamic Context Management

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_DYNAMIC_NUM_CTX` | `false` | Enable dynamic num_ctx injection on requests. When enabled, the router injects per-model num_ctx overrides to reduce KV cache waste. Note the override sets what a *cold* load comes up with; a resident model is pinned at its current context rather than reloaded (§ Context Protection) |
| `FLEET_NUM_CTX_AUTO_CALCULATE` | `false` | Auto-calculate optimal num_ctx from trace data. The context optimizer analyzes p99 total token usage (prompt + completion) and updates overrides every 5 minutes |

Per-model overrides are set at runtime via `POST /dashboard/api/settings` with `{"num_ctx_overrides": {"model-name": 16384}}`. When `dynamic_num_ctx` is enabled and `num_ctx_auto_calculate` is true, the optimizer auto-initializes overrides from 7-day trace history on startup.

**The optimizer only manages overrides it set itself.** An entry you put in `FLEET_NUM_CTX_OVERRIDES` (or set by hand through the API) is treated as a decision and left alone — `num_ctx_auto_calculate` will never reduce it. Before 0.9.7 it would: the periodic pass overwrote any override every 5 minutes, which meant enabling the toggle could silently reset a deliberate value and queue an Ollama restart to apply the reset. On this reference fleet that would have reverted `gpt-oss:120b=131072`, the value set specifically to end a six-day TTFT regression, to 16384.

**Treat a trace-derived context recommendation as a hypothesis, not an answer.** The arithmetic is sound — `prompt_tokens` is the full prompt length, not just the cache-missed part — but prompt size is not the only thing allocated context buys. Cutting gpt-oss:120b's per-slot context to 32768 left its p99 prompt fitting 23x over and *still* collapsed prefix-cache reuse (5,772 → 770 hits), taking TTFT from 1.0s to 6.3s for six days while decode throughput never moved. **After any context change, verify prefix-cache hits and TTFT — not decode throughput**, which is the one metric a bad context change leaves untouched. See the `OLLAMA_CONTEXT_LENGTH` section below and `docs/observations.md` (2026-09-28, 2026-10-02).

**Tuning guidance:**
- Enable `FLEET_DYNAMIC_NUM_CTX` when a model's allocated context far exceeds actual usage (check `/dashboard/api/context-usage`)
- The recommended context is p99 of total tokens (prompt + completion) with 50% headroom, rounded to next power of 2
- Overrides only affect cold loads — already-loaded models keep their current context until Ollama restarts

### Image Generation

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_IMAGE_GENERATION` | `false` | Enable `/api/generate-image` endpoint for mflux routing |
| `FLEET_IMAGE_TIMEOUT` | `120.0` | Max seconds to wait for image generation |

### Transcription (Speech-to-Text)

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_TRANSCRIPTION` | `false` | Enable `/api/transcribe` endpoint for Qwen3-ASR routing |
| `FLEET_TRANSCRIPTION_TIMEOUT` | `300.0` | Max seconds to wait for transcription |

### Native Text Embeddings (fastembed / nomic-embed-text)

Serves text embeddings via a FastAPI server on `:11439` using [fastembed](https://github.com/qdrant/fastembed) (ONNX Runtime, no PyTorch). Intercepts `nomic-embed-text` and `nomic-embed-text:latest` requests in `/api/embed` before they reach Ollama — embed requests never consume `OLLAMA_NUM_PARALLEL` inference slots and cannot be queued behind LLM inference.

**Without it, Ollama serves them.** Until a node in the herd has served `nomic-embed-text` natively, those requests go to Ollama's copy like any other embedding model. Once one has (recorded in the trace store, so it survives a router restart) they stay native: fastembed's and Ollama's vectors for the same model differ, and one index must not mix them. Switching an existing herd to the native backend means re-embedding what was indexed with Ollama's copy.

**Setup:** `uv sync --extra embedding` (fastembed is included in the `embedding` extra alongside onnxruntime). Restart `herd-node` — the server starts automatically. The 130 MB model weights (`nomic-ai/nomic-embed-text-v1.5-Q`, int8 ONNX) download on the first request and cache to `~/.fleet-manager/models/text-embedding/`.

No environment variables needed — the server starts whenever fastembed is importable. Performance: ~4ms inference (model hot), 768-dimensional embeddings, 2048-token context — inputs are truncated there, as Ollama truncates to the model's context (`"truncate": false` returns a 400 instead).

**Port:** `ollama_port + 5` (default **11439**). Confirmed unused by any other herd service.

**Health checks:**
- `text_embedding_ollama_bypass` (WARNING) — nomic-embed-text in Ollama but native server not running
- `text_embedding_backend_missing` (WARNING) — model weights cached but fastembed not installed
- `nomic_loaded_in_ollama` (INFO) — native server running but nomic still occupies an Ollama slot
- `parallelism_unknown` (INFO) — requests keep waiting in herd's queue on a node that reports no `OLLAMA_NUM_PARALLEL` (see the Ollama environment section above)

**Adding more models:** add an entry to `src/fleet_manager/node/text_embedding_models.py` with the fastembed model name and dimensions. No other code changes needed.

### Vision Embeddings (DINOv2, SigLIP2, CLIP)

Serves image embeddings via `/api/embed-image` on `:11438` internally (proxied through the router on `:11435`).  Used for frame deduplication, image similarity, and visual search.

**Accepted image formats: JPEG, PNG and WebP.** Anything else gets a `400` before any decoder runs. There's no setting for this: the server takes unauthenticated bytes from the LAN, and the other Pillow decoders (EPS via Ghostscript, TIFF, GIF, ...) carry most of Pillow's security advisories. Convert other formats on the client. Every request leaves a row in `request_traces` with the tag `vision-embed`.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_VISION_EMBEDDING` | `true` | Enable `/api/embed-image` endpoint |
| `FLEET_VISION_EMBEDDING_TIMEOUT` | `30.0` | Max seconds to wait for embedding generation |
| `FLEET_EMBEDDING_USE_COREML` | `false` | Opt-in to CoreMLExecutionProvider on macOS. **Not recommended** — can trigger macOS TCC permission dialogs that block the Python process indefinitely. CPU inference is fast enough (~60ms/image on M-series). |

### Thinking Models

Thinking models (deepseek-r1, gpt-oss, qwq) split `num_predict` between internal reasoning and visible output. Small budgets result in empty responses. The router auto-detects thinking models and inflates the budget.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_THINKING_OVERHEAD` | `4.0` | Multiply client's `num_predict` by this factor for thinking models |
| `FLEET_THINKING_MIN_PREDICT` | `1024` | Minimum `num_predict` sent to Ollama for thinking models (floor) |

Only applies when the client explicitly sets `num_predict` / `max_tokens`. If omitted, Ollama uses the model's default. See [Thinking Models Guide](guides/thinking-models.md).

### mDNS Discovery

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_MDNS_SERVICE_TYPE` | `_fleet-manager._tcp.local.` | Zeroconf service type |
| `FLEET_MDNS_SERVICE_NAME` | `Fleet Manager Router` | Advertised service name |

### Storage

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_DATA_DIR` | `~/.fleet-manager` | Directory for SQLite databases and logs |
| `FLEET_ENV_FILE` | `~/.fleet-manager/env` | Path to the env file loaded at process start. Shell env always wins; this is a fallback for non-interactive shells (nohup, launchd, Bash subshells that don't source `~/.zshrc`). Plain `KEY=value` syntax. See `docs/examples/fleet-env.example`. |

### Model Preloader + Pins

Pinned models are always kept hot — if evicted, the preloader reloads them at its next refresh cycle. Env-level pins are fleet-wide; per-node pins live in `<data_dir>/pinned_models.json` and are toggled from the Recommendations dashboard. See `server/model_preloader.py`.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_PINNED_MODELS` | `""` | Comma-separated fleet-wide pin list, e.g. `"gpt-oss:120b,gemma3:27b"`. Per-node pins from the dashboard union with these. |
| `FLEET_MODEL_PRELOAD_MAX_COUNT` | `3` | Total-slots budget the preloader will use. Should be ≤ Ollama's hot cap (3 on macOS 0.20.4) to avoid self-inflicted LRU thrash. |
| `FLEET_DISABLE_MODEL_PRELOADER` | `false` | Disable the preloader entirely — models load on demand on first request. |

### Context Hygiene Compactor

Shrinks bloated `tool_result` blocks (Read/Bash/WebFetch) before main-model inference. Off by default. See `server/context_compactor.py` and `docs/research/` for the design doc.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_CONTEXT_COMPACTION_ENABLED` | `false` | Enable the compactor middleware on `/v1/messages`. |
| `FLEET_CONTEXT_COMPACTION_BUDGET_TOKENS` | `20000` | Requests under this token count pass through unchanged. |
| `FLEET_CONTEXT_COMPACTION_MODEL` | `gpt-oss:120b` | Default curator model. Used when no better candidate is hot + idle. |
| `FLEET_CONTEXT_COMPACTION_PRESERVE_TURNS` | `3` | Recent turns passed through verbatim — never compacted. |
| `FLEET_CONTEXT_COMPACTION_CURATOR_TIMEOUT_S` | `60.0` | Per-summary timeout; failure → fail-open (original content passes through). |
| `FLEET_CONTEXT_COMPACTION_IDLE_WINDOW_S` | `120` | How far back to look for "is this candidate busy?". Set to `0` to always use the default curator model. An idle pinned model scores highest; a busy one gets penalized. |
| `FLEET_CONTEXT_COMPACTION_CURATOR_MIN_PARAMS_B` | `7.0` | Minimum model size (billions) to be considered a viable curator. Below this, summary quality is unreliable — we'd rather skip compaction than use a tiny model. |

### MLX Backend (Apple Silicon)

Opt-in backend that runs `mlx_lm.server` as an independent subprocess alongside Ollama, letting a single node serve models too large for Ollama's 3-model hot cap. Requires `./scripts/setup-mlx.sh` (installs pinned `mlx-lm==0.32.0`, which has `--kv-bits` natively). See [`docs/guides/mlx-setup.md`](guides/mlx-setup.md).

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_MLX_ENABLED` | `false` | Enable the MLX proxy on the router. |
| `FLEET_MLX_URL` | `http://127.0.0.1:11440` | Fallback base URL for the MLX proxy when the registry has no live match (single-host colocated fleet). Normally the router resolves MLX endpoints from node heartbeats; this is only the fallback. |
| `FLEET_MLX_MAX_QUEUE_DEPTH` | `10` | Admission control: max queued requests (1 in-flight + this many waiting) against the MLX backend. Enforced by the router's `MlxProxy` via an asyncio semaphore — unrelated to Ollama's own caps. Overflow returns HTTP 503 + `Retry-After`. Default bumped from 3 → 10 on 2026-04-24 after real Claude Code sessions (main turn + `/compact` + tool expansions + any concurrent production scripts) regularly overflowed at 3. |
| `FLEET_MLX_MAX_INFLIGHT_PER_MODEL` | `1` | Concurrent in-flight requests cap **per MLX model**. Default `1` matches historical strict-serialization behavior. `mlx_lm.server v0.31.3` actually supports batching multiple requests in one inference pass (verified 2026-04-27 — 3 concurrent requests batched in wall-time ≈ max-of-individual instead of sum), so `2` or `3` captures real throughput on bursty workloads (multiple Claude Code sessions, parallel tool calls). Default stays at `1` because each in-flight request carries its own KV cache state — concurrent 100K-token prefills multiply memory pressure, and concurrent paths in mlx_lm.server have been historically bug-prone. Tune up only when you've measured headroom. Values <1 are clamped to 1 (typo-safe). See `docs/research/mlx-lm-stability-and-concurrency.md`. |
| `FLEET_MLX_RETRY_AFTER_SECONDS` | `10` | `Retry-After` header value when admission control rejects. |
| `FLEET_MLX_READ_TIMEOUT_S` | `1800.0` | HTTP read timeout for requests to `mlx_lm.server`, in seconds. Applies per-byte-chunk because the proxy internally streams even "non-streaming" calls (via `completions_non_streaming`'s stream-and-collect path) so the timer resets on every token. A large value bounds a truly-stuck server without cutting off legitimate long-prefill work on big models like the 480B. |
| `FLEET_MLX_WALL_CLOCK_TIMEOUT_S` | `300.0` | Total wall-clock bound per MLX request from admission → final byte, in seconds. Catches wedged-request syndrome: `mlx_lm.server` at long context has been observed to enter internal decoding loops where it keeps emitting tokens slowly but never hits a stop condition. The per-byte `read_timeout` doesn't catch that (bytes ARE flowing). When this limit fires, the admission slot is released and the route returns HTTP 413 with a `try /compact` hint. **Tune up to `600` if you run long Claude Code sessions (2000+ messages) on 80B-class MoE models**: Qwen3-Coder-Next-4bit on that workload routinely takes 200-245s per turn, so 300s hits edge-case timeouts. See `server/mlx_proxy.py::MlxWallClockTimeoutError`. |

### Anthropic Messages API Compat (Claude Code)

See [docs/guides/claude-code-integration.md](guides/claude-code-integration.md) for the full setup walkthrough.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_ANTHROPIC_MODEL_MAP` | `{}` (empty) | **Optional** JSON map of `claude-*` model id → local model, used as per-alias overrides. With auto-routing on (below), unmapped ids resolve to the best loaded model automatically, so no map is needed. A `"default"` key is the last-resort catch-all. Real model names pass through unchanged. See [`docs/reference/anthropic-auto-routing.md`](reference/anthropic-auto-routing.md). |
| `FLEET_ANTHROPIC_AUTO_ROUTE` | `true` | When a `claude-*` id has no explicit `FLEET_ANTHROPIC_MODEL_MAP` entry, resolve it to the best currently-loaded (else best on-disk) local model for its tier — coding models preferred, embedding/image models excluded, vision models chosen for image requests. Set `false` to require an explicit map (pre-0.9 behaviour). |
| `FLEET_ANTHROPIC_REQUIRE_KEY` | `false` | If true, validate the `x-api-key` header against `FLEET_ANTHROPIC_API_KEY`. Default off — local trust boundary like the rest of the router. |
| `FLEET_ANTHROPIC_API_KEY` | `""` | Shared secret for `/v1/messages` when `require_key` is true. Set the matching value as `ANTHROPIC_AUTH_TOKEN` in Claude Code. |
| `FLEET_ANTHROPIC_DEFAULT_MAX_TOKENS` | `4096` | Used when the client omits `max_tokens` from the request. |
| `FLEET_ANTHROPIC_TOOL_SCHEMA_FIXUP` | `"inject"` | Workaround for Qwen3-Coder's long-context tool-call bug ([llama.cpp#20164](https://github.com/ggml-org/llama.cpp/issues/20164)) — at ~30K tokens, tool-call generation starts silently omitting optional parameters and looping. Modes: `"off"` (don't touch schemas), `"promote"` (only promote properties that already have `default` — currently a no-op on Claude Code, which doesn't emit defaults), `"inject"` (use the built-in Claude Code defaults table + promote; the actual fix). See `docs/research/why-claude-code-degrades-at-30k.md` for the full reasoning. |
| `FLEET_ANTHROPIC_AUTO_CLEAR_TOOL_USES_TRIGGER_TOKENS` | `100000` | Mechanical tool-result clearing — the cheap first layer of context management, matching hosted Claude's [Context Editing API](https://platform.claude.com/docs/en/build-with-claude/context-editing). When the estimated prompt exceeds this threshold, older `tool_result` bodies get replaced with a short placeholder before the request reaches the model — no LLM call, microsecond-scale. Set to `0` to disable and rely solely on the LLM-based compactor. |
| `FLEET_ANTHROPIC_AUTO_CLEAR_TOOL_USES_KEEP_RECENT` | `3` | How many most-recent `tool_result` blocks to preserve verbatim when clearing fires. Matches hosted Claude's observed behavior of keeping the last 3–5 exchanges intact. `tool_use` blocks (the model's own output) are never cleared regardless of this setting — conversation structure is always preserved. |
| `FLEET_CONTEXT_COMPACTION_FORCE_TRIGGER_TOKENS` | `150000` | Session-level rescue for the LLM-based compactor. If the prompt is still larger than this *after* Layer 1 mechanical clearing, pass `force_all=True` to the compactor so it summarises EVERY `tool_result` regardless of the per-strategy `min_bloat` gates. Matches Anthropic's default compaction trigger. Set to `0` to disable and rely only on the per-block thresholds. |
| `FLEET_ANTHROPIC_MAX_PROMPT_TOKENS` | `180000` | Hard pre-inference cap. If the prompt is STILL above this after both Layer 1 clearing and Layer 2 compaction (with force-all), the request is refused with HTTP 413 before it ever reaches the model. Better to surface the error to the client — which can run `/compact` and resubmit — than to let the request wedge for 5+ minutes on MLX prefill. Set to `0` to disable. `180000` leaves headroom under Qwen3-Coder-Next's 256K native context while staying inside effective-context bounds. |
| `FLEET_ANTHROPIC_TOOLS_DENY` | `""` | Comma-separated list of Claude Code tool names to strip from every request before translation to Ollama/MLX (e.g. `"WebSearch,WebFetch,NotebookEdit"`). Saves ~200-600 prompt tokens per turn depending on which tools are removed. Pair with client-side `permissions.deny` in `.claude/settings.json` for belt-and-suspenders — client-side only blocks execution, this removes the definitions from the wire entirely. Empty string disables. Names are matched exactly (case-sensitive). |
| `FLEET_ANTHROPIC_SIZE_ESCALATION_TOKENS` | `0` | Token threshold above which a request auto-routes to a larger/stronger model. Use with `FLEET_ANTHROPIC_SIZE_ESCALATION_MODEL`. Example: set to `50000` to escalate long prompts to MLX while short ones stay on Ollama. `0` disables. |
| `FLEET_ANTHROPIC_SIZE_ESCALATION_MODEL` | `""` | Local model name to escalate to when a request exceeds `FLEET_ANTHROPIC_SIZE_ESCALATION_TOKENS` (e.g. `"mlx:mlx-community/Qwen3-Coder-Next-4bit"`). Empty disables escalation. Bypasses the normal `FLEET_ANTHROPIC_MODEL_MAP` lookup for over-threshold requests only. |

---

## Node Settings (`FLEET_NODE_` prefix)

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_NODE_NODE_ID` | *(hostname)* | Stable node identifier. **Set this** — the hostname fallback is network-derived on macOS (unset static `HostName`), so it changes between networks and orphans pins. Overrides `--node-id`'s empty default correctly as of the 2026-07-28 CLI fix; before that, only the `--node-id` flag worked. |
| `FLEET_NODE_OLLAMA_HOST` | `http://localhost:11434` | URL of the local Ollama instance |
| `FLEET_NODE_GPU_MEMORY_GB` | *(detect)* | GPU memory, in GB, that models can load into and the OS does **not** report as RAM: an AMD APU's BIOS carve-out ("UMA frame buffer"), or a discrete card's VRAM. The router adds what is free of it to the node's free RAM when deciding whether a model fits ([#9](https://github.com/geeks-accelerator/ollama-herd/issues/9)). **Unset (the default): detected on Linux**, from the amdgpu driver (`/sys/class/drm/card*/device/mem_info_vram_*`, no extra tools, works in a container) and from `nvidia-smi` (in a container only under `--gpus`); free is the devices' measured use, so other programs on the GPU count too. AMD's GTT pool is never counted (it is already RAM), nor are unified-memory parts (Apple Silicon, NVIDIA DGX Spark). **A number** replaces detection, for anything it cannot read (Windows, other drivers) or reads wrong; free is then that number less what Ollama's loaded models hold in GPU memory (`size_vram`). **`0`** turns it off. The node's dashboard card shows the figure ("GPU … free of …", "(set)" when it is yours). Fit decisions only: RAM figures and usage stats still report RAM. |
| `FLEET_NODE_ROUTER_URL` | *(auto-discover)* | Router URL; set to skip mDNS discovery |
| `FLEET_NODE_HEARTBEAT_INTERVAL` | `5.0` | Seconds between heartbeats to the router |
| `FLEET_NODE_POLL_INTERVAL` | `5.0` | Seconds between local metric collection cycles |
| `FLEET_NODE_ENABLE_CAPACITY_LEARNING` | `false` | Enable adaptive capacity learning (see [Adaptive Capacity](adaptive-capacity.md)) |
| `FLEET_NODE_DATA_DIR` | `~/.fleet-manager` | Directory for capacity learning state and logs |
| `FLEET_NODE_MDNS_SERVICE_TYPE` | `_fleet-manager._tcp.local.` | Zeroconf service type to search for |

### MLX Backend — Node side (Apple Silicon only)

Counterparts to the router's MLX vars. The node agent manages `mlx_lm.server`'s lifecycle (spawn, health-check, auto-restart on crash) when `AUTO_START` is true. Prerequisite: `./scripts/setup-mlx.sh` has been run.

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_NODE_MLX_ENABLED` | `false` | Enable the MLX backend on the node. When true, the node spawns + supervises one `mlx_lm.server` per `FLEET_NODE_MLX_SERVERS` entry and merges each healthy server's model into the heartbeat with an `mlx:` prefix. |
| `FLEET_NODE_MLX_SERVERS` | `""` | **The single MLX config surface.** JSON array; each entry spawns one supervised `mlx_lm.server` subprocess. A single-model deploy is a one-entry array. Required keys per entry: `model`, `port`. Optional: `kv_bits` (`0`\|`4`\|`8` — `4`/`8` need the `setup-mlx.sh` patch; the supervisor preflights and fails fast with a remediation hint if missing), `prompt_cache_size`, `prompt_cache_bytes`, `draft_model`, `num_draft_tokens`. **Distributed (multi-node)** keys: `backend` (`ring`\|`jaccl`\|`mpi` — omit for standalone), `hosts` (comma-separated PEER IPs; the node prepends its own — `ring` only), `hostfile` (path to JSON hostfile — `jaccl`/`mpi`), `pipeline` (`true` = pipeline parallelism for memory pooling, `false` = tensor). `ring` works over plain LAN today; `jaccl` needs Thunderbolt 5 + macOS 26.2. See [`docs/plans/distributed-mlx-inference.md`](plans/distributed-mlx-inference.md). Example: `'[{"model":"mlx-community/Qwen3-Coder-Next-4bit","port":11440,"kv_bits":8},{"model":"mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit","port":11441,"kv_bits":8}]'`. Ring example: `'[{"model":"mlx-community/Kimi-K2.6","port":11440,"backend":"ring","hosts":"192.168.1.11","pipeline":true}]'`. Duplicate ports are deduplicated (second entry dropped with ERROR log). **Per-entry `draft_model`** must share the main model's tokenizer family (e.g. `mlx-community/Qwen3-1.7B-4bit` for Qwen3-main) and works on standard transformer MoEs but ❌ fails on hybrid linear-attn MoEs like `Qwen3-Coder-Next-4bit` (non-trimmable `ArraysCache`, [mlx-lm#1081](https://github.com/ml-explore/mlx-lm/issues/1081)) — see `docs/issues/mlx-speculative-decoding-blocked.md`. See [`docs/issues/multi-mlx-server-support.md`](issues/multi-mlx-server-support.md). |
| `FLEET_NODE_MLX_BIND_HOST` | `127.0.0.1` | Host that each `mlx_lm.server` **binds** to. Leave at default for single-node deploys where the router and MLX live on the same machine. Set to `0.0.0.0` to expose MLX to the LAN so a router on another machine can reach it — required for multi-node MLX aggregation. Health checks always dial loopback regardless of this setting, so a `0.0.0.0` bind never breaks local health polling. Note: `mlx_lm.server` has no auth, so `0.0.0.0` assumes a trusted LAN. |
| `FLEET_NODE_MLX_MEMORY_HEADROOM_GB` | `10.0` | Free-RAM headroom the memory gate requires beyond a model's estimated weight size before spawning its `mlx_lm.server`. Prevents OOM crash-loops when more servers are configured than the box can host; a blocked server reports `memory_blocked` in the heartbeat and is retried on a slower cadence. |
| `FLEET_NODE_MLX_MEMORY_HEADROOM_GB` | `10.0` | Free-RAM headroom required before the supervisor will spawn each MLX server. The gate checks `(estimated_weights_size + headroom) <= psutil.virtual_memory().available` and skips with `memory_blocked` status if it won't fit. Set to `0.0` to disable the gate. The estimated size is computed by walking the HuggingFace cache on disk; if the model isn't cached, the gate proceeds (operator knows best). |

---

## Logging Settings

These control the JSONL structured logging system (see [Operations Guide](operations-guide.md#structured-logging)).

| Variable | Default | Description |
|----------|---------|-------------|
| `FLEET_LOG_LEVEL` | `DEBUG` | Log level written to JSONL file |
| `FLEET_CONSOLE_LOG_LEVEL` | `INFO` | Log level printed to console (Rich handler) |

---

## Example: Full Custom Configuration

```bash
# Server with tuned scoring
export FLEET_PORT=11435
export FLEET_SCORE_MODEL_HOT=60
export FLEET_SCORE_QUEUE_DEPTH_PENALTY_PER=8
export FLEET_REBALANCE_THRESHOLD=3
export FLEET_MAX_RETRIES=3
uv run herd

# Node with capacity learning enabled
export FLEET_NODE_ROUTER_URL=http://macstudio.local:11435
export FLEET_NODE_ENABLE_CAPACITY_LEARNING=true
uv run herd-node
```


## Anonymous community telemetry

Sent by the **router**, once a day, on by default. Everything that can be sent is
published at <https://ollamaherd.com/telemetry> — that page is the contract.

| Variable | Default | Notes |
|---|---|---|
| `FLEET_NODE_TELEMETRY` | `true` | Set `false` to disable. Honoured on the **first** run: a node that has opted out writes no files at all, not even the identifier. Also accepted as `FLEET_TELEMETRY`. |
| `FLEET_NODE_HERD_NICKNAME` | *(empty)* | A **second, separate** opt-in. Empty = anonymous, counted only in global totals. Setting it publishes the name on the leaderboard. Max 30 chars; letters, numbers, spaces, `-` `_` `.` only. |
| `FLEET_NODE_TELEMETRY_URL` | `https://ollamaherd.com/api/v1/telemetry` | Override the endpoint (testing / self-hosting). |

**Both are read by `ServerSettings` despite the `FLEET_NODE_` prefix.** The sender
moved from the node to the router, and these names are what the published page
documents and what the dashboard writes, so `ServerSettings` reads them via
`validation_alias`. Do not "tidy" that to `FLEET_*` — it silently breaks the
documented opt-out, because "off" and "unset" look identical in a bool default.
See `tests/test_models/test_telemetry_env_contract.py`.

Identity is a random UUID at `~/.fleet-manager/install_id`, never derived from the
machine. Delete it and you are a new install; delete it and opt out and you are gone.
