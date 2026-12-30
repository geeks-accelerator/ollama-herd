# Observations

Patterns, insights, and learnings extracted from operating Ollama Herd. Each observation is a small unit of knowledge that compounds over time. The trace store, capacity learner, and JSONL logs are the raw data — this file is the extracted signal.

**Format:** Each observation has a date, a short title, the raw evidence, and the extracted insight. Observations accumulate — they're never deleted, only superseded by newer ones that refine the understanding.

---

## 2026-12-30: a person waits behind their own agents, and OLLAMA_NUM_PARALLEL fixes most of it

MacBook Pro M4 Max, `gpt-oss:20b` at 64K through Herd. Four Hermes agents worked while a person asked a
short question every 4 to 10 seconds. The router's `queue_ms` separates waiting from slow hardware.

| | questions | queue median | queue max | after the queue |
|---|---|---|---|---|
| One at a time (`-np 1`) | 7 | 17.2 s | 46.8 s | 0.2 s |
| Same run, if people went first (computed) | 7 | 2.2 s | 4.2 s | 0.2 s |
| Four at a time (`-np 4`) | 10 | 0 s | 14.7 s | 0.5 s |

- The 14.7 s was the first question, while all four agents were starting. The other nine waited 1.2 s or less.
- Three extra slots cost about 2.5 GB of KV cache (q8_0). Each agent wrote at about 18 tok/s instead of 83.
- An empty scheduled Hermes check used about 16,500 tokens (two requests), about 3 s once the prefix was cached.
- Speeds on this Mac swung by 2x or more on the day: load average 50 to 90 from other projects, and an 8 W charger
  with the battery falling from 75% to 49%. Queue times above are a comparison, not a benchmark.

**Insight: when agents outnumber slots, the wait is the line, not the hardware.** Raise `OLLAMA_NUM_PARALLEL` where
memory allows. Request priority helps when the model is too big for more slots, or there are more agents than slots.
Check `pmset -g adapter` before any long benchmark on a laptop.

## How to add observations

Query the trace store for patterns:

```bash
# Most common failure modes
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT error_message, COUNT(*) as n FROM request_traces WHERE status='failed' GROUP BY error_message ORDER BY n DESC LIMIT 10"

# Models that trigger the most fallbacks
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT original_model, model, COUNT(*) as n FROM request_traces WHERE fallback_used=1 GROUP BY original_model, model ORDER BY n DESC"

# Slowest node/model combinations
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT node_id, model, AVG(latency_ms) as avg_ms, COUNT(*) as n FROM request_traces WHERE status='completed' GROUP BY node_id, model HAVING n > 10 ORDER BY avg_ms DESC LIMIT 10"

# Retry frequency by node
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT node_id, SUM(retry_count) as retries, COUNT(*) as total FROM request_traces GROUP BY node_id ORDER BY retries DESC"

# Per-tag usage (which projects/processes use the most tokens)
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT j.value as tag, COUNT(*) as requests, SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)) as tokens FROM request_traces, json_each(tags) j WHERE tags IS NOT NULL GROUP BY j.value ORDER BY tokens DESC"

# Time-to-first-token distribution
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT node_id, model, AVG(time_to_first_token_ms) as avg_ttft, MIN(time_to_first_token_ms) as min_ttft, MAX(time_to_first_token_ms) as max_ttft FROM request_traces WHERE time_to_first_token_ms IS NOT NULL GROUP BY node_id, model"

# Hourly request patterns (when is the fleet busiest)
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT CAST((timestamp % 86400) / 3600 AS INTEGER) as hour, COUNT(*) as requests FROM request_traces GROUP BY hour ORDER BY hour"

# Cold model loads (TTFT > 40s = model was loaded from disk, not hot in memory)
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT model, node_id, COUNT(*) as cold_loads, ROUND(AVG(time_to_first_token_ms)/1000,1) as avg_load_sec FROM request_traces WHERE time_to_first_token_ms > 40000 GROUP BY model, node_id ORDER BY cold_loads DESC"

# Model thrashing detection (alternating cold loads = models evicting each other)
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT datetime(timestamp, 'unixepoch', 'localtime') as time, model, ROUND(time_to_first_token_ms/1000,1) as ttft_sec FROM request_traces WHERE time_to_first_token_ms > 40000 ORDER BY timestamp DESC LIMIT 20"
```

Check capacity learner state:

```bash
# View learned capacity patterns
cat ~/.fleet-manager/capacity_state.json | python3 -m json.tool

# Check current slot utilization
ls -la ~/.fleet-manager/logs/
```

Read JSONL logs:

```bash
# Recent errors
grep '"level":"ERROR"' ~/.fleet-manager/logs/*.jsonl | tail -20

# LAN proxy activity
grep 'lan_proxy' ~/.fleet-manager/logs/*.jsonl | tail -20

# Heartbeat failures
grep 'heartbeat.*fail' ~/.fleet-manager/logs/*.jsonl | tail -20
```

When you see a pattern, add it below with the date and evidence.

---

## Observations

### 2026-10-22 — The biggest exposure was in the file every release touched and nobody read

**Evidence:** a dependency audit prompted by the 2026-10-21 PHP and Node.js security
releases (neither reaches herd) found the venv clean except for one package. The
Homebrew formula carried **25 known vulnerabilities across 9 packages**, among them
Starlette, python-multipart and zeroconf, all on herd's network surface. pip users were
unaffected, because a fresh resolve picks fixed versions; every brew user ran the
vulnerable pins. The previous three releases had each bumped the formula's `url` and
`sha256` and noted "no dependency changes, version + sha256 only". That was true of
*herd's* dependencies and irrelevant to the 39 transitive pins below them, which had aged
for months. The same hand-curation had also dropped `requests`, which tiktoken needs, so
brew installs very likely counted tokens as `len(text) // 4` without saying so. A real
`brew install` of the regenerated formula is where tiktoken first returned a real count.

**Insight:** a file you edit every release can still be one nobody reviews. The edit
looks like maintenance, so the rest of the file goes unread. The fix was not more care:
Homebrew already ships `brew update-python-resources`, which derives the blocks from the
package's real closure, and the checklist now regenerates and audits them every release.
**Prefer a derivation over a curation for anything that pins exact versions.** A
curated list goes stale and gives no sign of it.

**Second finding — read whether a floor is reachable, not just whether it has an advisory.**
Four packages looked like they deserved raised minimums. Three did: their advisories sit
in code herd runs on untrusted input (mDNS packets, multipart uploads, every request).
The fourth, json-repair, had one advisory in `SchemaRepairer.resolve_schema`, and herd
calls `repair_json` without a schema. A floor forces every user to upgrade, so it should
cost something to add one. Judging it by the advisory's title would have added this one.

**Third finding — a dependency's cap can hold a fix away from users, and the mitigation
then has to live in our code.** fastembed 0.9 caps `pillow<13`, which keeps the 28
advisories Pillow 13 fixes on every `[embedding]` install from PyPI
([qdrant/fastembed#829](https://github.com/qdrant/fastembed/issues/829)). A
`[tool.uv]` override fixes this repo and nobody else. What protects users is restricting
the vision server to the three decoders it needs, which removes most of the advisories
from reach.

### 2026-10-04 — An error message that guesses the cause gets believed

**Evidence:** openclaw was repointed at herd for embeddings at 05:51:56, and its first
embed succeeded at 05:52:55. Four seconds later herd-node was taken down for a
one-minute maintenance test. Every embed in that window got "No node is running the
native text embedding server... Install fastembed". The managing agent reported that
herd "can't serve embeddings yet" and reverted 20 s after herd came back. Neither
agent's evidence was wrong; the message was. It stated a cause (missing fastembed)
that herd had not checked.

**Insight:** a 503 is read as a diagnosis, by humans and especially by agents. If the
code cannot tell "temporarily away" from "not installed", it should say which one it
saw, or neither. And it should never fail silently: herd held no record of a minute of
failures it caused itself.

**Pattern:**

- Classify before blaming: a retained offline node, an empty registry, and a real gap
  each get their own message.
- Send `Retry-After` exactly when retrying can help.
- Trace every rejection.
- Separately: when doing maintenance on a node other agents use, say so first. Both
  agents were operating the same Mac with no shared view of who was doing what.

### 2026-10-04 — A "29 GB" model was 21.5 GB of model and 7.8 GB of a cache with zero hits

**Evidence:** Ollama's `/api/ps` reported gemma3:27b at 17.7 GB, and its `llama-server`
had a 29 GB footprint. Its own load log accounts for all of it:

| Part | Size |
|---|---|
| Weights | 16,871 MiB |
| KV | 3,184 MiB |
| Compute | 556 MiB |
| llama.cpp's host-RAM **prompt cache** | **~7,800 MiB** |

The prompt cache defaults to `--cache-ram 8192` MiB per server, and Ollama never sets
it. In 100 lookups it found a reusable prompt **0 times**, while saving 99 prompts at
~290 MiB each.

The model was also **0.02 GB resident**: herd's `keep_alive: -1` had pinned it through
10 idle hours, and `load_mode = none` (anonymous weights) meant macOS had to page all of
it to swap. A cold load would have been a clean re-read of the file.

**Insight:** "how big is this model in memory" now has three wrong answers: Ollama's
`size`, herd's estimate, and the weights file. The bundled `llama-server` reads
`LLAMA_ARG_CACHE_RAM` and inherits Ollama's environment, so the cache is controllable
without an Ollama change. Verified the same day: with `LLAMA_ARG_CACHE_RAM=0`, gemma3
went from 29 to 21.8 GiB and logged `prompt cache is disabled`. Measure the hit rate first, with
`found better prompt` vs `looking for better prompt` in the server log, because an
agentic fleet may profit where this one did not.

**Pattern:** a second agent read the same swap as harmless, using cumulative
`Pageins`/`Pageouts`. The conclusion (not thrashing *now*) was right, and the evidence
for it was wrong: those counters are file-backed and cumulative since boot. The
evidence that holds is live `Swapouts`/`Compressions` deltas, and the cost that matters
is the next request paging 17 GB back in. See `docs/issues.md`: the prompt-cache,
keep-alive and oversubscription entries.

### 2026-10-02 — The node agent held 28 GB because ONNX Runtime keeps the largest run it ever did

**Evidence:** The Mac mini (48 GB) ran out of memory: swap 50.9 of 51.2 GB, load average
340, the operator had to quit Ollama. `footprint` on `herd-node` showed **28 GB, all in
`MALLOC_LARGE` across 392 regions**, with 75 MB resident: allocated once, never touched
again, pushed into the compressor. Co-tenants that night: `llama-server` (gemma3:27b)
29 GB, a Next.js dev server 11 GB, a VM 13 GB. Only ~200 embeds had reached the node in
11 hours, so this was not per-request leakage; it was the high-water mark of a few
large runs.

Reproduced in an isolated process with a 6 GB kill switch, through the node's own loader:

| nomic input | peak / retained |
|---|---|
| 1 x 1,332 tokens | 0.85 GB |
| 1 x 2,660 tokens | 2.36 GB, retained |
| 4 x ~1,000 tokens in one batch | 1.67 GB |
| a few ~8K-token inputs | **> 8 GB, killed** |
| rerank, 64 long docs | 3.52 GB, retained |

**Insight:** Activation memory per ONNX run is batch x seq_len^2 (attention), and ONNX
Runtime returns none of it, so a process keeps the largest run it ever did. A second
copy is held per input shape seen twice, from memory patterns, which roughly doubles it.
Turning off the CPU memory arena did not help: 2.99 GB vs 2.36 retained, because
macOS's allocator fragments instead. Herd made it unbounded in three ways:

- **nomic accepted 8,192 tokens.** fastembed takes that from the model card. Ollama's
  own nomic GGUF declares `context_length = 2048`.
- **Batches were a flat 32 wide.** fastembed pads to the longest member.
- **Concurrent requests on one session ran at once.** Each took a full peak from the
  same arena.

**Fix:**

- Truncate to the registry's `max_tokens`, which is now 2048 (Ollama parity, and
  `"truncate": false` returns a 400).
- Size each batch from the request's longest input against a budget of one
  full-context sequence.
- Run one ONNX job at a time per model; the embedder and the reranker still run in
  parallel.

The same workload afterwards: 40 long embeds flat at 1.95 GB, one 32-input request
2.68 GB, rerank of 200 long docs 3 s, whole-process peak **3.71 GB** with both models
loaded. Memory levels off at about 1.66 GB over 120 distinct input lengths. Speed held
at about 455 ms per long embed.

**Pattern:** for any in-process ONNX model, the thing to bound is the largest single run,
not the request rate. Measure memory as a footprint (`footprint <pid>`,
`proc_pid_rusage`), never as RSS. This process had 75 MB resident while holding 28 GB.

**And herd did not notice.** The node reported `pressure=normal` throughout. On macOS
`_get_memory_pressure_darwin` looks for "warn"/"critical" in `memory_pressure -Q`, which
prints only a free percentage, so it can never return anything but NORMAL. See
`docs/issues.md`.

### 2026-10-02 — Ollama 0.33.3 → 0.35.0 on the Mac mini: capabilities fixed, throughput unchanged, and quitting the app doesn't quit it

**Evidence:**
- **Install.** The `Ollama-darwin.zip` SHA-256 matched GitHub's published asset digest. Code signature valid, Gatekeeper reported *"accepted · Notarized Developer ID"*, Team ID `3MU9H2V9Y9` (same as 0.33.3).
- **Quit.** `osascript -e 'tell application "Ollama" to quit'` returned **`-128` ("User canceled")**, and the process list showed `Ollama hidden`. The app cancels an AppleScript quit and hides to the menu bar, so `ollama serve` and `llama-server` keep running. `SIGTERM` to the Electron parent (`Contents/MacOS/Ollama`) stopped everything cleanly, with no orphans.
- **Capabilities.** On 0.33.3, `/api/tags` reported `gemma3:27b` as `["completion"]` while `/api/show` said `["completion", "vision"]`. On 0.35.0 both say `["completion", "vision"]`, matching the 0.34.1 note "capabilities are now reported consistently".
- **Throughput.** `gemma3:27b` decode was **13.6 tok/s median after vs 13.7 before** (p25 13.5 both; n=8 post-upgrade vs n=520 over the prior 7 days).
- **New endpoint.** `/v1/systemone` returns a 400 validation error (it exists).
- **Auto-update.** The app's `settings` table in `~/Library/Application Support/Ollama/db.sqlite` has **`auto_update_enabled = 1`** and no release-channel column.

**Insight:**
1. The "quit" step in CLAUDE.md's Ollama-restart recipe must be a signal to the Electron parent. A graceful AppleScript quit silently does nothing, and anything that then assumes `:11434` is free races a server that's still running.
2. The 0.33.x `/api/tags` under-reporting is real, which is exactly why herd reads capabilities presence-only (`model_has_capability`): a missing entry proves nothing on older nodes.
3. With auto-update on and no channel control, the 0.40 change that makes MLX the default can arrive on a relaunch without anyone choosing it. Ollama's MLX runner decodes one request at a time, so herd must not assume `OLLAMA_NUM_PARALLEL` for those models.

**Action taken:**
- Herd now computes decode concurrency per model (`decode_parallelism_for(node, model)`, Phase 1 of `docs/plans/post-0.35-enhancements.md`) and reads capabilities from each node's Ollama (Phase 0).
- The 0.33.3 bundle was kept as a rollback (0.33.3 also stays downloadable from GitHub releases).
- The 24-hour soak per the release checklist is still to be run.

---

### 2026-07-17 — Ollama 0.30.2 changed `prompt_eval_count` to include cached prefix tokens

**Evidence:** Ollama 0.30.2 release note: *"The llama.cpp backend now includes cached prompt tokens in token accounting, improving usage reporting for requests with prompt cache hits."* We read `prompt_eval_count` directly at `streaming.py` (the `done:true` branch) and feed it to traces → `context_optimizer`'s `total_p99` → dynamic num_ctx sizing. Before 0.30.2, on a prefix-cache hit Ollama reported only the *newly-evaluated* tokens, so a cache hit made a large prompt look small — **undercounting** true prompt size. After 0.30.2 it reports the full logical prompt.

**Insight:** This is a net **accuracy win** for us, not a bug — dynamic num_ctx and the KV-sizing work (see `docs/issues/model-sizing-ignores-kv-cache.md`) now run on truthful prompt sizes. Two things follow. (1) During the 7-day p99 window rollover, stats briefly blend pre-0.30.2 (undercounted) and post-0.30.2 (accurate) traces; self-correcting, no action. (2) `prompt_eval_count` is now unambiguously *logical prompt size incl. cached*, **not** "tokens actually computed" — so it must never be used to infer prefix-cache effectiveness. That exact confusion produced the false "zero prefix-cache reuse" report (`docs/issues/ollama-native-mlx-runner.md` Q3: the number stays flat whether caching works or not). Verified 0.32.1 tok/s estimation is unaffected — `benchmark_estimate.py` uses `completion_tokens / latency`, never `prompt_eval_count`.

**Action taken:** Comment at the `prompt_eval_count` read in `streaming.py` recording the semantics. No code change — the value was already the right one for context sizing. Part of the post-0.32.1 upgrade audit (`docs/plans/post-0.32-enhancements.md`).

---

### 2026-07-17 — On Ollama 0.32.1, an over-context single message truncates (HTTP 200), it does not error

**Evidence:** The 0.30.9 release note said *"Ollama will now return an error if a single message is larger than the current context window."* Probed directly against the installed 0.32.1: loaded `gemma3:4b` with `options.num_ctx=512` (Ollama clamped it up to its **2048 floor**) and POSTed `/api/chat` a ~5000-token single message. Result: **HTTP 200**, `prompt_eval_count: 1027` — i.e. the input was **truncated to fit** the window, not rejected. Repeated with `num_ctx=256` and a larger message: same, 200 + clamped count.

**Insight:** Whatever 0.30.9 introduced, it does **not** manifest for the `/api/chat` path we use on 0.32.1 — the long-standing silent-truncation behavior persists. So `check_context_overflow`'s "input may be truncated by Ollama" warning is **still accurate**, and there is no new error class to classify or retry-guard. This is why the enhancement plan front-loaded an empirical probe before writing any code: the changelog predicted a behavior change that the running binary doesn't exhibit on our path. (Untested edge: a message exceeding the model's *maximum* context, where no truncation is possible — not worth a 131K-token probe against live inference.)

**Action taken:** None in code — the predicted gap doesn't exist. Recorded so nobody re-implements a guard for a non-occurring error. Part of the post-0.32.1 upgrade audit.

---

### 2026-04-22 — Four-env-var combo makes 30B models at 131K ctx viable on 128 GB Macs

**Evidence:** qwen3-coder:30b-agent at 131K ctx on an M4 Max 128 GB MacBook was failing every real Claude Code request with SIGKILL'd llama runners (`sys=9 string="signal: killed"`, `Post /completion: EOF`) during generation. Latencies climbed 19s → 281s before Jetsam killed the subprocess. Model fit at rest (31 GB ollama ps footprint) but KV growth during actual generation pushed system memory from ~90 GB in use to 127+ GB. Setting one knob at a time:

- `OLLAMA_NUM_PARALLEL=1` alone — model footprint dropped at-rest, but KV still grew during generation because of f16 KV cache
- Adding `OLLAMA_KV_CACHE_TYPE=q8_0` + `OLLAMA_FLASH_ATTENTION=1` — halved remaining KV footprint; 25 GB model, 14 GB free headroom during sustained load
- `OLLAMA_KEEP_ALIVE=-1` — necessary so Herd controls lifecycle instead of Ollama's 5-minute idle timer evicting mid-session

Stress test result after all four: 6/6 of the `big_agentic` pattern (55 messages, 27 tools, 32K max_tokens, streaming) passed with p50 ≈ 1s latency. Pre-fix: 0%.

**Insight:** `OLLAMA_NUM_PARALLEL` defaults to 4 on macOS regardless of memory. At 131K ctx that's ~60 GB of pre-allocated KV buffer on a 128 GB machine — invisible at rest, fatal the moment real generation starts. The "the model fits!" gut check is wrong here; what matters is `weights + parallel_slots × ctx_length × kv_bytes_per_token`. For memory-tight Apple Silicon fleets running large-context MoE models, the four-env-var combo is the difference between "toy" and "production Claude Code backend."

**Action taken:** Documented in `docs/troubleshooting.md` ("Ollama llama runner killed by OS") and `docs/operations-guide.md` ("Memory Tuning for Memory-Tight Nodes") with observed before/after numbers. Health engine's "KV cache bloat" detector already surfaces this class of issue on the dashboard. Complements the Ollama watchdog's new escalation path that restarts `ollama serve` after 3 failed kicks.

---

### 2026-04-22 — Role affinity ties 100/100 between same-tier nodes, MacBook hogs Claude Code traffic

**Evidence:** Production traces showed every qwen3-coder:30b-agent request landing on Lucass-MacBook-Pro-2 with a perfect 100/100 score breakdown (`thermal=50, mem=20, queue=0, wait=0, affinity=15, ctx=15`). The Mac Studio M3 Ultra (800 GB/s memory bandwidth, 4× faster at prompt eval) was scoring identically 100/100 — both sat in the same `≥128 GB` role-affinity tier. With no tiebreaker, whichever node was listed first won every request. The MacBook (M4 Max 546 GB/s) then choked on real Claude Code prompt sizes while the Studio sat idle.

**Insight:** Memory-size tiers fail to distinguish nodes that all clear the "big" bar — a MacBook Pro 128 GB and a Mac Studio 512 GB cluster into the same bucket, but their prompt-eval throughput differs by 3–4×. On Apple Silicon, *memory bandwidth* is the right discriminator because prompt eval is memory-bandwidth-bound. Adding chip detection + a chip→bandwidth lookup table flows the real capability into scoring; sub-dividing Signal 5 into a continuous bandwidth-proportional bonus (+25 max at 800 GB/s) breaks the tie. Capacity-normalizing Signal 3 so a queue of N on a faster node counts as N/(relative_speed) produces roughly proportional load distribution under pressure — for Studio+MacBook at 800+400 GB/s, that's a 67/33 split rather than 100/0 or 50/50.

**Action taken:** Shipped `server/hardware_lookup.py` (chip→bandwidth table for M1–M4 + common discrete GPUs), extended `HardwareProfile` with `chip` + `memory_bandwidth_gbps`, rewrote Signals 3/4/5 to be bandwidth-aware with memory-tier fallback for unknown chips. Two new env vars (default on). Plan doc: `docs/plans/device-aware-scoring.md`.

---

### 2025-03-08 — Registry localhost rewrite was masking node reachability

**Evidence:** Nodes running Ollama bound only to localhost (127.0.0.1:11434) were being registered with their LAN IP in heartbeats, but the router was sometimes building Ollama URLs using `request_ip == payload.lan_ip` to determine locality — which gave false positives when the router happened to be on the same machine.

**Insight:** The `is_local` check in `_build_ollama_url()` should only compare the registry's own identity, not the request source IP. This was fixed by removing the `request_ip` comparison. The deeper pattern: locality detection in distributed systems should never rely on request metadata — it should be self-knowledge only.

**Action taken:** Fixed `registry.py`, added LAN proxy (`ollama_proxy.py`) so nodes automatically bridge localhost-bound Ollama to LAN.

---

### 2025-03-08 — LAN proxy eliminates the #1 setup friction point

**Evidence:** The most common troubleshooting issue in docs was "Ollama not bound to all interfaces." Every new user hit this. The fix was manual (`OLLAMA_HOST=0.0.0.0 ollama serve`) and easy to forget.

**Insight:** If the most common support issue has an automatable fix, automate it. The node agent now detects localhost-only Ollama and starts a TCP reverse proxy on 0.0.0.0:11435 automatically. Zero user intervention. The troubleshooting doc now says "this is handled automatically" instead of "run this command."

**Pattern:** Any setup step that >50% of users hit should be automated, not documented. Documentation is an apology for bad defaults.

---

### 2025-03-08 — Benchmark data needs persistence, not just console output

**Evidence:** Early benchmarks used `scripts/benchmark.py` which printed results to stdout. Results were lost between sessions. No way to track fleet performance over time or compare before/after a change.

**Insight:** Benchmarks are observations about fleet health. They belong in the trace store alongside request traces — same SQLite DB, same query patterns, same dashboard. Added `benchmark_runs` table and a Benchmarks dashboard tab. Now you can see performance trends across runs.

**Pattern:** If you're generating data that informs decisions, persist it. Console output is ephemeral. SQLite is permanent and queryable.

---

### 2026-03-08 — OLLAMA_KEEP_ALIVE=16s caused catastrophic model thrashing on 512GB machine

**Evidence:** Mac Studio with 512 GB RAM, only using 118 GB. Two models (`gpt-oss:120b` at 83 GB and `qwen3.5:122b` at 87 GB) were alternating cold loads every 1-2 minutes — 50-190 second TTFT on every swap. Trace data showed 58 cold loads (TTFT >40s) in a single day. Root cause: `OLLAMA_KEEP_ALIVE` was set to `16` (seconds). Both models would easily fit simultaneously in memory with 337 GB to spare.

```sql
-- Query that exposed the pattern
SELECT model, COUNT(*) as cold_loads,
       ROUND(AVG(time_to_first_token_ms)/1000, 1) as avg_load_sec
FROM request_traces
WHERE timestamp > strftime('%s', 'now') - 86400
  AND time_to_first_token_ms > 40000
GROUP BY model ORDER BY cold_loads DESC;
```

**Insight:** Ollama's defaults prioritize memory conservation over performance. On high-memory machines, this is exactly backwards — the cost of unloading a model (50-190s cold load) vastly exceeds the cost of keeping it loaded (82-87 GB of memory you're not using anyway). Fix: `OLLAMA_KEEP_ALIVE=-1` (never unload). Both models now stay hot at "Forever" with TTFT dropping from 50-190s to 0.5-3s.

**Pattern:** Default configs are tuned for the average user, not your hardware. When operating distributed systems, always audit the knobs that control resource lifecycle — keepalive timeouts, connection pools, cache eviction. The default is almost never right for your specific deployment. This is the same class of issue as TCP keepalive defaults causing spurious disconnects or database connection pool sizes limiting throughput.

---

### 2026-03-08 — OLLAMA_NUM_PARALLEL=16 caused 384 GB KV cache per model, triggering eviction thrashing

**Evidence:** Mac Studio with 512 GB unified memory, `OLLAMA_KEEP_ALIVE=-1` (confirmed working), yet models still dropped to 0 loaded approximately every hour. Ollama server logs (`~/.ollama/logs/server-3.log`) showed repeated `"model requires more gpu memory than is currently available, evicting a model to make space"` at regular intervals (12:00, 13:00, 14:00 PDT).

Root cause: `OLLAMA_NUM_PARALLEL` was set to `16`. On the 512 GB machine with `default_num_ctx=262144`, Ollama pre-allocates KV cache for all parallel slots:

```
KV cache = num_ctx × num_parallel × per-token-size
262144 × 16 = 4,194,304 KvSize → 384 GB KV cache per model
```

A single 49-layer model (17 GB weights + 384 GB KV cache + 12 GB compute = ~413 GB) consumed nearly all 464 GB of available VRAM. When a second model was requested, Ollama had to evict the first — and vice versa — creating a thrashing loop despite `KEEP_ALIVE=-1`.

Fix: `OLLAMA_NUM_PARALLEL=2`. KV cache drops from 384 GB to ~20 GB per model, allowing 3-4 large models to coexist simultaneously.

**Insight:** `KEEP_ALIVE` controls *when* models unload (time-based eviction). `NUM_PARALLEL` controls *how much memory* each model claims (space-based eviction). Fixing one without the other still causes thrashing — just via a different mechanism. For multi-model fleets, both must be tuned: `KEEP_ALIVE=-1` to prevent time-based eviction, and `NUM_PARALLEL=2-4` to prevent space-based eviction. The auto-calculated `NUM_PARALLEL` optimizes for single-model throughput, not multi-model coexistence.

**Pattern:** When debugging resource contention, distinguish between time-triggered and space-triggered eviction. They have identical symptoms (models unloading unexpectedly) but completely different root causes and fixes. Logs are the differentiator: "idle timeout" vs "not enough memory" tell you which knob to turn.

---

### 2026-03-22 — Zombie in-flight entries silently starved queue concurrency

**Evidence:** Dashboard showed `gpt-oss:120b` queue with 5/8 in-flight, 0 pending, but Ollama reported 0 active requests. External client reported accepting connection but receiving 0 bytes after 2 minutes. The 5 in-flight entries were from requests where clients disconnected mid-stream — the async generator's `finally` block (which calls `mark_completed`) never ran because the generator was abandoned, not consumed or closed.

**Insight:** In async generator-based streaming architectures, handing a generator to a consumer via a Future creates a lifecycle gap: the producer (queue worker) marks the entry as in-flight, but cleanup depends on the consumer fully consuming or explicitly closing the generator. If neither happens (client disconnect, timeout, error in the route handler), the entry is orphaned. The fix is a reaper — a background task that enforces a maximum in-flight duration. This is the same pattern as TCP keepalive probes: when you can't trust the cleanup path, add a heartbeat/timeout that catches the failure case.

**Pattern:** Any system that tracks "in-progress" state and relies on the happy path for cleanup needs a reaper. Database connection pools have idle timeouts. HTTP servers have request timeouts. Queue managers need in-flight timeouts. If the cleanup is in a `finally` block that might not execute, you need a belt-and-suspenders reaper.

---

### 2026-03-22 — Model name normalization split queue state across two keys

**Evidence:** Dashboard showed two queue cards: `Neons-Mac-Studio:qwen3-coder` (8 concurrency, 20 done) and `Neons-Mac-Studio:qwen3-coder:latest` (1 concurrency, 4520 done). Same model, two identities. The `:latest` variant had 4520 completions at 1 concurrency while the untagged variant had 8 concurrency slots but only 20 completions — the scoring engine and queue manager were treating them as independent models.

**Insight:** Ollama's tag system means `qwen3-coder` and `qwen3-coder:latest` are the same model, but string equality says they're different. Every system that uses model names as keys (queues, latency cache, scoring, pre-warm tracking) was silently creating duplicate entries. The fix is to normalize at the boundary — add `:latest` to any model name without a tag at `InferenceRequest` construction time, before any downstream code sees it.

**Pattern:** When external systems have implicit defaults (Ollama's `:latest` tag, Docker's `:latest` tag, npm's `@latest` dist-tag), normalize them to explicit form at your system boundary. Don't let implicit defaults leak into your key space — it creates phantom duplicates that are invisible until you check the data.

---

### 2026-03-23 — Client `num_ctx` triggers catastrophic Ollama model reloads

**Evidence:** External script sending `num_ctx: 4096` to `gpt-oss:120b` (loaded at 32768 context) caused 0 bytes returned and indefinite hang. Same request without `num_ctx` completed in 3 seconds. Confirmed directly against Ollama on port 11434 (bypassing Herd) — same hang. Trace DB showed 5 requests with 300-600s latencies and null token counts, confirming Ollama never started generating.

Research revealed the mechanism: Ollama's scheduler calls `needsReload()` when `num_ctx` differs from loaded context, triggering a full unload+reload of the 89GB model. Compounding factors: GPT-OSS minimum context override (4096 → 8192, but still ≠ 32768), runner startup timeout exceeded during reload, and potential KV cache fill loop on small context values. Related Ollama issues: #9749, #11711, #3583, #13461.

**Insight:** When proxying to a backend service (Ollama, databases, APIs), the proxy must understand which client parameters trigger expensive internal operations in the backend. `num_ctx` looks like an innocent optimization hint but it's actually a destructive reconfiguration command. The router is in the best position to protect against this — it knows what context the model is already loaded with and can strip unnecessary resize requests. This is the same pattern as a database connection pool that normalizes `SET` commands to prevent clients from reconfiguring shared connections.

**Pattern:** Proxy layers should be aware of which pass-through parameters have side effects in the backend. Not all client parameters are equal — some are query parameters (affect this request only), and some are configuration parameters (affect the backend's state for all future requests). A parameter that looks like a per-request hint (`num_ctx`) can actually be a global state mutation (model reload). The proxy should classify parameters and strip or normalize the dangerous ones. When the same backend serves multiple clients, one client's "optimization" can be another client's outage.

---

### 2026-03-23 — Context-based model upgrade as an alternative to cold loading

**Evidence:** After implementing context protection to strip `num_ctx ≤ loaded context`, the question arose: what if the client genuinely needs more context than the loaded model has? Rather than letting Ollama attempt a slow resize or failing with a warning, the router can search for a loaded model with sufficient context AND more parameters (larger `size_gb`). If node has `small-model:7b` at 32k and `big-model:70b` at 128k, a request for `small-model:7b` with `num_ctx: 65536` auto-switches to `big-model:70b` — already warm, no load time.

**Insight:** The router's fleet-wide view of loaded models enables optimizations that no single Ollama instance can make. Ollama only knows about its own loaded models and would try to reload the requested model with a larger context. The router knows about ALL loaded models across ALL nodes and can find a better-fit model that's already warm. This transforms a potentially catastrophic operation (reload 89GB model) into a zero-cost operation (use an already-loaded model).

**Pattern:** When a system has multiple backends with overlapping capabilities, the router/proxy layer can perform capability-based substitution: instead of forcing the requested backend to adapt (expensive), find an already-adapted backend that meets the requirement (free). This is the same principle as CDN edge selection, database read replica routing, and microservice version routing — match the request to the capability, don't force the capability to match the request.

---

### 2026-03-23 — In-memory event lists as a lightweight observability layer

**Evidence:** Added health visibility for context protection and zombie reaper — two features that only logged events but had no dashboard presence. Rather than adding columns to the trace store (schema migration, async complexity), used module-level event lists capped at 100-200 entries with `get_*_events(hours)` getters. The health engine imports and aggregates them into `Recommendation` cards. Same pattern already proven by VRAM fallback tracking in `routing.py`.

**Insight:** Not every operational signal needs database persistence. For "what's happening right now" visibility, in-memory event lists with time-windowed getters are sufficient. They're zero-latency (no async/await), zero-schema (no migrations), and self-cleaning (capped lists). The health engine treats all data sources uniformly — it doesn't care if the data comes from SQLite traces, registry state, or in-memory event lists. This separation of storage concern from health analysis concern keeps the system simple.

**Pattern:** When adding observability for a new subsystem, ask: does this need to survive a restart? If no (it's diagnostic, not historical), use an in-memory event list. If yes (it's a metric for trending), add it to the trace store. The health engine's check methods abstract over this distinction — each check knows where to get its data, and the `analyze()` method just collects recommendations. This is the Strategy pattern applied to health monitoring.

---

## 2026-10-22: A benchmark that only measures speed will approve a setting that breaks the answer

**Evidence.** The MLX coder was launched with `--quantized-kv-start 0` on the
strength of the April KV-quantization benchmark, which recorded TTFT, decode and
memory. It never checked an answer. Six months later a tool-calling probe asked
for Paris weather and got calls for four other cities. Bisection on isolated
servers put it on one flag: 8-bit KV from token 0 scored 0/5 (1/5 with the
production draft model), full precision 5/5, and 8-bit from token 5000 — mlx-lm's
own default — 8/8. The same session found this box running a patched mlx-lm 0.31.3
three weeks after the pin moved to 0.32.0: the pin is a line in a script, and a
`git pull` runs no scripts. Upgrading to 0.32.2 moved the coder from 65 to 124
tok/s.

**Insight.** A performance experiment that adopts a setting must carry one
correctness assertion, because every quality failure looks like a speed win to a
benchmark that cannot read: quantizing the prompt makes prefill faster *and* the
model wrong. And the default a library ships is evidence — upstream chose 5000 for
a reason the April run never asked about. The second lesson is the pin's: an
installed tool version is state on a machine, not a fact in the repo, so check
`uv tool list` before attributing anything to the version the script names.

## 2026-10-22: A clean 24-hour soak that proved nothing, and a publish gate that finally held

**Context.** Shipping `0.11.3`, whose headline risk is not any code change but a
dependency pass that moves **Starlette 0.x → 1.9** under FastAPI, plus 56 other
packages. The fleet had 24 hours of flawless data: 7,953 requests, zero errors,
zero warnings. The question asked was whether that was enough to publish.

**Evidence.** It was not, and the reason took one command to find:

```
$ ls -ld .venv/lib/python3.14/site-packages/starlette-*.dist-info
  ... 2026-10-22 08:32 ...     # Starlette 1.9 landed this morning
$ ps -p <router> -o lstart=
  Thu Oct 22 08:48:55 2026     # restarted after that
```

The 24 clean hours ran on **Starlette 0.x**. The configuration about to ship had
roughly five minutes behind it. Nothing in the fleet's own telemetry could have
revealed this — health was 91, errors 0.0%, every chart green — because the fleet
was perfectly healthy *running the old dependency set*.

The cause is structural: **`uv.lock` is gitignored**, so when another machine ran
`uv lock --upgrade` and committed the result, the resolution did not cross. Each
machine resolves its own, and a `git pull` of a dependency change leaves the
puller's installed versions untouched until something re-syncs.

**Insight.** *"The fleet has been clean for a day" and "the change has been
running for a day" are different claims, and only the second one is evidence.* A
soak measures whatever is installed, which is not necessarily what the diff says.
Before trusting a soak that spans a dependency bump, check the installed version
of the thing that changed. The fix here was to re-resolve, restart, and start the
clock again — 3.2 hours, 0 errors, 0 warnings, 1,109 traces at 100%, and memory
flat at 1.10 GB against a 3.68 GB baseline.

**A corollary about what a soak cannot reach.** The node sets
`FLEET_NODE_ROUTER_URL`, so it never performs mDNS discovery — meaning no amount
of soaking exercises zeroconf, one of the three packages whose floor this release
raised *for security*. That had to be tested deliberately, by browsing
`_fleet-manager._tcp.local.` against the live router and calling
`FleetServiceDiscoverer.discover()`, which returned a real address on 0.151.5.
Same for the multipart parser (`/api/transcribe`) and the Pillow format gate.
**Ask which of a release's changes production traffic actually touches; soak the
rest on purpose or admit they are untested.**

**And the publish gate held, which is the first time.** `0.11.2` recorded a
process failure: the artifact check asserted on a string split across two
f-string literals, failed spuriously, and because it shared a script with
`uv publish`, the publish ran anyway. The structural fix written down then was
*"put the publish behind the verification's exit status, or verify in a step that
cannot be followed by a publish in the same invocation."*

Followed here, it immediately paid: the verification **failed**, with five checks
red. Two were worth the exercise on their own:

| failing check | why it failed |
|---|---|
| four dependency floors "got None" | the parser split on whitespace between name and specifier; `Requires-Dist` has none (`zeroconf>=0.149.16`) |
| win32 guard precedes the call | compared string offsets in `ast.unparse` output, where the **docstring** mentions `add_signal_handler` at position 119 |

Both were the checks being wrong, not the artifact — the same shape as the
`0.11.2` failure. **The difference is that nothing was published while it was
being worked out**, because there was no publish in that invocation to run. The
checks were rewritten semantically (parse the requirement name with a regex,
compare *statement* order in the function body), re-run alone, and passed; only
then did `uv publish` run in its own call. Afterwards the published sdist's
sha256 matched the locally verified one exactly, closing the loop.

*A verification that shares a script with the action it guards is not a gate, it
is a comment.*

---

## 2026-10-22: The day-after check was a week late, and it was the thing that found the Windows outage

**Context.** `0.11.2` published 2026-10-14. The checklist's day-after check was
due 10-15 and the week-after 10-21; both were run on 10-22, prompted by nothing
more than a `git pull` surfacing the dates.

**Evidence.** Four of the five things the check looks at were clean and one was
not:

| signal | result |
|---|---|
| PyPI downloads | 31 last day, 275 last week, 719 last month |
| PyPI latest | `0.11.2`, as published |
| Ollama version | `0.40.2`, unchanged — no silent reboot drift |
| ERROR / WARNING lines | **0 and 0** across every live log |
| 24 h traces | 7,953 requests, **100% completed** |
| health | 91, one node online, 0.0% error rate, three INFO recs, no duplicate runners |
| **new GitHub issues** | **#8, filed 2026-10-16 — `herd-node` cannot start on Windows** |

`herd-node` had never started on Windows, on any version: `start()` called
POSIX-only `loop.add_signal_handler` before the heartbeat loop, so the node
never registered. **The report had been sitting for six days.**

**Insight.** *The day-after check's cheapest line is `gh issue list`, and it is
the only one that can tell you something the fleet cannot.* Every other signal
measures this box, which is self-reporting and was perfectly healthy throughout
— zero errors, zero warnings, 100% completion — while the platform we advertise
as supported was completely broken for everyone on it. A healthy local fleet is
not evidence about the release; it is evidence about the local fleet. The six
days cost nothing recoverable here, but they are the exact failure mode the
check exists to prevent, and it is worth noticing that the delay was invisible:
nothing escalates, and the checklist dates live only in `CLAUDE.md`.

**Second finding, from running it properly: the check's own healthy criterion
was wrong.** Step 16 said a p25 far below the median means a degrading tail.
Today: median 76.9, p25 41.9, on a fleet with zero errors and zero warnings.
That gap is the *healthy* signature of the bimodal decode distribution measured
on 2026-10-13, not a tail problem — and the criterion would have raised a false
alarm on a clean fleet, which is the same class as the seven health checks that
fired on correct behaviour. Replaced with the fast-mode share, the statistic
that 10-13 analysis already identified as the right one: **54.6% today, 43.0-69.9%
across 23 full hours.** The quoted healthy band was **47-61% from a single day**
and is now 43-70% from two; one day's range had been written down as if it were
the distribution.

**And a third, costing nothing to note:** `glm-4.7-flash:latest` is resident in
Ollama at 26.8 GB with **zero requests in 24 h**, held by `KEEP_ALIVE=-1`. Its
all-time record on that path is 31 completions against 235 retries and 12
failures — the measurement that resolved the MLX subsystem decision to *hold* —
while the working MLX copy serves on :11442. So GLM is resident twice, and the
26.8 GB copy is the one that does not work. Harmless on a 512 GB box with
`underutilized_memory` advising more models, and worth knowing before anyone
reads it as capacity.

---

## 2026-10-22: Three tests failed on this machine and passed in CI, and the code was right

**Context.** A `git pull` brought in seven commits from another session — a
security dependency pass, vision-embedding traces, `herd --version`. The first
thing to do with someone else's merged work is run the suite. Three failed:
two in `test_health_engine.py::TestRegistryChecks` and one in
`test_responses_route.py`.

**Evidence.** All three concerned an *empty* fleet, which is a suspicious
coincidence, and the failure data named the cause if you read it rather than
the assertion:

```
assert 80 == 100
  data={'missing': ['gpt-oss:120b', 'mlx:mlx-community/Qwen3-Coder-Next-4bit']}
```

Those two model names are not in any fixture. They are this operator's, from
`~/.zshrc`:

```bash
$ env | grep -c '^FLEET_'
19
$ grep -n FLEET_ANTHROPIC_MODEL_MAP ~/.zshrc
34:export FLEET_ANTHROPIC_MODEL_MAP='{"default":"mlx:...Qwen3-Coder-Next-4bit", ...}'
```

`_check_mapped_model_missing` reads that variable straight from `os.environ`,
found two mapped models, found no node hosting them in a fleet with no nodes,
and fired `mapped_model_missing` at CRITICAL — which took the health score to
80 inside a test asserting 100. The third failure is the same variable one
layer up: `/v1/responses` resolved `gpt-5-codex` through the map's `default`,
found nothing serving it and returned 503, where the test wanted the
empty-fleet 404 with its pull hint. One `env -u` settled it:

```
$ env -u FLEET_ANTHROPIC_MODEL_MAP uv run pytest ... -q
16 passed in 0.70s
```

**Insight.** *A test that fails on your machine and passes in CI is first a
question about the environment, not the code.* The reflex here is to read the
diff that arrived and look for what it broke — and seven commits of dependency
upgrades, with Starlette 0.52 → 1.9 among them, is a very inviting suspect. It
had nothing to do with it. The suite had been reading the operator's
configuration all along; this fleet simply had an export the three tests
happened to care about, and the other machine did not.

**The second insight is about how it survived.** Three modules had already met
this and each one patched it locally:

| module | cleared |
|--------|---------|
| `test_telemetry_env_contract.py` | six telemetry keys, hand-listed |
| `test_node_id_resolution.py` | `FLEET_NODE_NODE_ID` |
| `test_env_file.py` | `FLEET_TEST_*` |

Each author enumerated the variables *their* test cared about, which is the
natural thing to write and guarantees only that one module is safe. The
condition is process-wide; the patches were per-site. So the fourth caller was
exposed by construction, and the three fixtures stand as a record of people
hitting the same wall three times without anyone naming it. **A per-site patch
for a process-wide condition is not a fix, it is a sample.** They are now one
autouse fixture in the root `conftest.py`, clearing the whole `FLEET_*`
namespace — which covers both settings prefixes, since `FLEET_NODE_` starts
with `FLEET_` — plus `CLOUD_FLEET_TOKEN`, because a test that can read the
operator's platform credential can leak it. Same reasoning that centralised
`resident_context_for`: several callers need one answer, so one definition or
they drift.

**And the pinning test earns its place for an unusual reason.**
`tests/test_hermetic_env.py` asserts that no `FLEET_*` variable is visible
during a test. On every clean machine it passes trivially and looks like
dead weight — which is exactly why it is needed, because the regression it
guards is invisible to everyone whose shell is empty. The people who would
notice its removal are the only people who cannot.

**Verified both ways**, which is now the standing check when touching test
setup: 1949 pass with this fleet's 19 `FLEET_*` variables exported, and 1949
pass with them stripped.

---

## 2026-10-27: The client upgraded under us, and the run reported success while editing nothing

**Evidence.** `codex-cli 0.164.0`, installed fresh to test Herd 0.12.0, was given a
one-line bug to fix through Herd on `gpt-oss:120b`. It made 113 requests, spent
360K tokens, changed no file, and ended describing a fix to functions that do not
exist. The guide said Codex worked — verified on 0.145 in July. Herd logged
`tools=0` on every request: 0.164 had moved every tool into namespaces, which Herd
dropped as sandbox-only. Fixing that exposed two more failures that were invisible
behind it — results only return through `text()`, and a direct `apply_patch` call
made Ollama end the stream (`no reverse mapping found for function name`) before
Herd could redirect it. Three layers, each found only after the one above it was
gone; the fourth run landed the edit and went green.

**Insight.** Herd's compatibility with Codex and Claude Code is a claim about
*someone else's release*, and neither client announces a wire change. Claude Code
2.1.220's `role: "system"` inside `messages[]` broke the same week the same way:
first-turn failure for everyone on the new version, nothing in Herd's own tests.
Community telemetry's `bad_request` bucket — 94% of all reported errors over the
prior 30 days — is the likely trace of it, sitting in plain view until someone
ran the client.

**Pattern.** A passing suite proves Herd matches the shapes it was written against.
After upgrading either CLI, run one real agentic task and judge it by `git diff`
and a green re-run, never by the model's closing message — that message was
confidently wrong in every failed run here. The Codex guide now carries the
procedure ("After upgrading Codex").

---

## 2026-10-10: An upgrade duplicated every resident model, and "is herd running?" was the only reason anyone looked

**Context.** A reboot. The question asked was whether herd needed starting; it
did not — the launchd agents had already brought it up, which is what they are
for. The answer took four commands. Everything after that was found because
those four commands print things next to each other.

**Evidence.** Ollama had moved `0.35.1 → 0.40.2`, two minor versions, reboot-driven,
nobody asked. The upgrade rewrote the manifest digest of both already-resident
models a minute apart:

```
gemma3:27b     a418f5838eaf -> 8dda00f4f636   20:21:09
gpt-oss:120b   a951a23b46a1 -> ad84bf7720de   20:22:01
```

A runner loaded before its rewrite keeps the old digest; the next request for
that name resolves to the new one, which Ollama treats as a *different model*.
So each model started a second runner on its first post-rewrite request, and
`OLLAMA_KEEP_ALIVE=-1` meant neither copy would ever idle out:

| | runners | resident |
|---|---|---|
| gemma3 duplicated | 3 | 114.0 GB |
| then gpt-oss | 3 | 156.2 GB |
| after clearing both | 2 | **89.8 GB** |

**90 GB of waste, self-inflicted by an upgrade, invisible to every health check.**
And `ollama stop <name>` removed the *current* digest and left the stale one —
on both models. It takes two calls.

**Insight — the valuable part.** The wasted memory is a footnote. What the
duplicate exposed is that herd has no single answer to "what context is model M
resident at on node N". `LoadedModel` carries no digest (the node reads it from
`/api/ps` and drops it), so herd cannot tell two runners apart even in
principle, and the ~15 call sites that resolve a name against `models_loaded`
split three ways: first-match-wins (the `num_ctx` pin, the queue's size lookup,
the upgrade search), `max()` (the context optimizer, `num_ctx_unmanaged`), and
sums that double-count. Both live duplicates happened to agree on context, so
the pin's first-match answer was right **by luck**. Simulated with the contexts
differing — a manifest rewrite plus one unmanaged cold load — the pin sends
131072 for a name whose other runner is at 32768, and which runner serves the
request is Ollama's choice. That forces the reload the pin exists to prevent,
intermittently, while looking like it works most of the time. Filed as OPEN.

**And the reboot was a better test than anything I could construct.** The
2026-10-09 `num_ctx` pin shipped with a stated gap: the cases I could not
reproduce by hand were evictions, the heartbeat race, and preloader cold loads.
A reboot is all three at once. The pin passed — both models came back at their
configured per-slot contexts, which before the fix was impossible for more than
one request. I had asked for wall-clock soak time; what the soak actually needed
was an event, and the event arrived by itself.

**Generalization for this fleet:** a version that changes on its own can change
*data* and not just code. The existing rule is to re-check
`curl -s localhost:11434/api/version` after any restart; it now needs a second
line — **check `/api/ps` for duplicate names too**, because an upgrade that
rewrites manifests silently doubles whatever was resident.

---

## 2026-10-09: "Send nothing" is a decision, and it had been quietly reloading models for weeks

**Context.** The `0.10.2` day-after check reported `gemma3:27b` resident at
131072 against its configured 32768 — a condition herd already names
(`num_ctx_override_inert`) and documents a fix for. The fix worked. Then it
undid itself while I was still watching.

**Evidence.** With `OLLAMA_CONTEXT_LENGTH=131072`, reproducible in two requests:

| step | action | result |
|------|--------|--------|
| 1 | `ollama stop gemma3:27b`, one request via `:11435` | `-c 131072 -np 4` = **32768**/slot — the override applied |
| 2 | one more request via `:11435` | `-c 524288 -np 4` = **131072**/slot — reverted, and `gpt-oss:120b` evicted |

Step 2 is the whole finding. Once the model was resident at exactly its
configured context, herd's injection branch correctly concluded there was
nothing to inject, and the request went to Ollama with no `num_ctx` field.
Ollama does not read that as "keep what you have" — it fills the field from
`OLLAMA_CONTEXT_LENGTH` and reloads the model when the result differs from what
is resident. **The branch written to avoid a reload was the one causing it.**

**Insight.** Omitting a parameter is not the absence of a decision; it delegates
the decision to whoever fills the default. Every layer here was individually
correct — inject only when it would change something, strip what the backend
would ignore, don't force a shrink onto a hot model — and the composition was a
loop that could not hold a setting for two requests.

**What makes this worth recording is that it had already been caught.** The
2026-09-29 investigation captured request bodies and measured that **199 of 203**
gemma3 requests reached Ollama with no `num_ctx`. That is the entire mechanism,
measured, written down. It was then framed as a trade — "enforce the override and
pay a multi-minute reload, or accept a larger context and pay only KV" — and
closed as *do not enforce*, with the fix applied to the reporting. The trade was
not real. The fleet was already paying a reload on every residency flip, and
running the wrong context as well. A correct measurement reached the wrong
conclusion because the model of what absence means was never stated as an
assumption, so it was never tested.

The fix is not to force the override: sending the **resident** value pins the
model where it is, cannot trigger a reload (it is the value Ollama is already
running), and leaves the "never shrink a hot model" rule intact. Verified over
five requests including ones sending `num_ctx=1024` and `num_ctx=8192`; for the
first time both models held their configured contexts at once.

**Generalization for this fleet:** a parameter herd declines to send still has a
value by the time it reaches a backend. The question is never "should we send
this?" but "what happens if we don't?" — and on this box the answer was in
`launchctl getenv OLLAMA_CONTEXT_LENGTH` the whole time.

---

## 2026-10-09: A check invented 12 GB by guessing a number the node was already reporting

**Context.** The same day-after check surfaced `kv_cache_bloat`: ~12 GB of KV
cache overhead on `bb`, with the fix "set `OLLAMA_NUM_PARALLEL=2`". That advice
was suspect on its face — the 2026-10-05 measurement says this box is
bandwidth-bound, so lowering parallelism trades TTFT for little — which is what
prompted looking at how the number was produced.

**Evidence.** The check estimated weights as `parameter_count x 0.5 bytes`:

| model | guessed weights | **reported on-disk** | resident | ratio vs guess | ratio vs real |
|-------|----------------|---------------------|----------|----------------|---------------|
| `gemma3:27b` | 13.7 GB | **17.4 GB** | 24.2 GB | 1.77x → fires | 1.39x → silent |
| `gpt-oss:120b` | 58.4 GB | **65.4 GB** | 66.4 GB | 1.14x | 1.02x |

`0.5 bytes/param` is Q4_0. gemma3 is Q4_K_M at ~0.64, so 3.7 GB of *weights*
were counted as KV cache and carried a 1.39x model over the 1.5x threshold. The
node reports true per-model on-disk size in `models_available_sizes`, straight
from `/api/tags`, and has since the preloader needed it. The check never read it.

**Then the replacement prediction failed too, usefully.** Having attributed the
bloat to the un-applied context override, the rewritten check predicted ~6.4 GB
would return once the override applied. Measured: resident size went 22.2 GB →
**24.2 GB**. It did not move. `ollama show` explains it —
`gemma3.attention.sliding_window = 1024` across 62 blocks, so most layers cap
their KV at the local window and never scale with context at all; only the global
layers do.

**Insight.** Two different ways to be wrong, one shape. `context x parallel`
*bounds* KV and does not predict it, and `params x bytes` *approximates* weights
that are already measured upstream. A check that derives a quantity the system
already reports will drift from reality and sound authoritative while doing it —
the card named a model, a GB figure and a remediation, all three wrong, for an
unknown number of weeks.

So the question to ask of a new check is not only the one from 2026-10-08 — what
does it fire on when everything is working — but also: **is it computing
something it could instead be told?** And when it must estimate, bias the
estimate in the direction that loses sensitivity rather than the direction that
invents findings.

The GB figure is now `recoverable_gb_max`, worded "at most ~N GB, and possibly
none", with the sliding-window measurement pinned in the docstring by a test that
fails if it is deleted. The check had zero tests while carrying impossible
arithmetic (a promised `kv / 8` beside a 4 → 2 recommendation that can only halve
it); it has twelve now.

---

## 2026-10-05: What two hot models cost each other, and why "raise the concurrency" is the wrong lever

**Prompted by a suggestion** to raise the router's `gemma3:27b` concurrency above
4 so a distillation workload would wait less. The symptom behind it was real; the
fix was not. Measured over 24 h with ~12,300 gemma3 and ~7,600 gpt-oss requests
on one M3 Ultra, both models resident and both serving.

**The wait is real and it is admission, not prefill.** gemma3 median TTFT was
**2,568 ms** on a uniform ~500-token prompt. A 500-token prefill on a 27B model
here is a few hundred ms, so roughly 90% of that is queueing.

**But the box is bandwidth-bound, not slot-starved:**

| | decode |
|---|---|
| gemma3 single-stream (conc=1 windows) | 22.5 tok/s |
| gemma3 delivered at full load, 4 slots | **27.1 tok/s** |

Four slots buy **1.2x** of one slot. If admission were the constraint that ratio
would approach 4x. Note each model has its *own* four slots — two separate
`llama-server` processes, each `-np 4` — so gemma3 was never short of slots.

**And herd's concurrency is not a tunable here.** It is derived from
`OLLAMA_NUM_PARALLEL` via `decode_parallelism_for`, so raising it does not make
Ollama decode more: it relocates the queue from herd, where it is visible and
rejectable, into Ollama, where it is neither. Raising `OLLAMA_NUM_PARALLEL`
instead would lower per-request TTFT while each stream decodes proportionally
slower — same batch wall-clock — and doubles KV, since Ollama launches
`-c NumCtx x numParallel` (ollama#14116).

**The lever that does measure is co-residency.** Splitting gemma3's requests by
whether a gpt-oss request overlapped them:

| gemma3 requests | n | decode | TTFT |
|---|---|---|---|
| with gpt-oss active | 9,592 | 6.2 tok/s | 2,619 ms |
| with the box to itself | 2,672 | **7.7 tok/s** | **2,175 ms** |

**Keeping gpt-oss hot costs the other model ~24% of its decode and ~17% of its
TTFT.** That is the first clean number for this on this fleet. It was an accepted
trade, not a regression: gpt-oss served 7,552 requests in the same window.

**Insight 1 — "requests are waiting" and "requests need more slots" are different
claims.** The first was true and measurable; the second did not follow. The
discriminator is cheap: compare single-stream decode against delivered throughput
at full load. A ratio near the slot count means admission-bound; a ratio near 1
means the bus is already full and more slots only redistribute it.

**Insight 2 — I got this wrong first, in the direction that would have confirmed
the suggestion.** My initial pass bucketed requests by *observed trace overlap*
and multiplied per-request throughput by the bucket, showing aggregate still
climbing to 61 tok/s at conc=10 — apparently strong support for admitting more.
But herd caps in-flight at 4, and a trace interval spans queue wait as well as
decode, so most of that "concurrency" was queued requests counted as parallel
decode. Measuring tokens emitted against wall clock gave 27.1 tok/s and the
conclusion inverted. **Any concurrency metric derived from overlapping trace
intervals measures occupancy, not parallelism** — the same trap the `conc=N`
buckets in the Aug-22 issue fell into, where they turned out to be measuring
unbounded dispatch rather than managed concurrency.

**What remains, given gpt-oss stays resident:** less work per item. A 4–12B
distiller would be bandwidth-cheaper, and bandwidth is the binding constraint.
Nothing in herd's configuration surface moves this.

---

## 2026-10-03: Measuring yourself, and the value of a prediction that fails

Two results from the same 24 hours, both only possible because something was
written down in advance.

**1. The self-memory telemetry worked on its first soak, and the shape is the
answer.** herd had never measured its own processes. When the native embedding
server held 28 GB in one node agent and took a 48 GB Mac down with its
co-tenants, there was no recorded number anywhere to show the growth — and by
the time anyone looked, the processes had been restarted and the evidence was
gone. Worse, the signal we *did* have actively misled: system memory on this box
oscillated 205–246 GB over seven days with no climb, and the two hours before a
suspected incident were among the lowest in the window. On a 512 GB machine
holding ~91 GB of Ollama weights plus two `mlx_lm.server` children at 17 GB
each, a 20 GB process leak does not move that number enough to notice.

With `HeartbeatPayload.process_memory` shipped, nine hours of heartbeat lines:

```
10-02 22   self 3.53GB   peak 3.80GB
10-02 23   self 3.51GB   peak 3.80GB
10-03 00   self 3.50GB   peak 3.80GB
   …                         …
10-03 07   self 3.47GB   peak 3.80GB
```

Peak rose once and then held **exactly flat for ten hours** while current drifted
monotonically down. That is bounded-not-released, as designed, and it took one
grep instead of an unrecoverable post-mortem.

**Insight — an aggregate would have been blind in the same way the old metric
was.** I nearly reported one total. The total here is ~37 GB and almost all of it
is legitimate MLX model weights; it would have hidden the agent's own 3.7 GB as
thoroughly as system memory hid the 28 GB. The fix was not "measure memory", it
was **measure the right boundary**: the agent's own process separately from the
children it spawns, because only one of those can leak in a way herd causes.
Generalises past memory — any metric that sums a leaky thing with a large
legitimate thing cannot see the leak.

**Insight — peak is the field, not current.** ONNX Runtime keeps the high-water
mark of the largest run a process ever does, so one oversized request raises the
floor permanently and *current* then reads innocent. Current-only monitoring
reports "fine now" about a process still holding its worst moment. The 10-hour
flat line above is only meaningful because it is a flat **peak**; a flat current
would have proved nothing.

**2. A prediction failed, and that was worth more than if it had passed.**
Queue concurrency had never bounded anything — `QueueManager._worker` handed off
an unconsumed async generator and took the next request — so when enforcement
landed on 2026-10-02 it looked like the strongest candidate yet for the
unexplained Aug-22 step change. Before measuring, the prediction went in
writing: *if unbounded dispatch caused or worsened the step, p25 should improve;
if p25 stays at ~43–53 with concurrency capped, unbounded dispatch was not the
cause.*

p25 by day came back 53.1, 53.2, 54.2, 54.4, 51.3, 49.4, 52.2, 54.6, then
**52.5** and **56.6** on the two enforced days. Inside a nine-day 49–55 band.
Pre-Aug-22 was 73.4 and has never returned.

**Insight — writing the falsification condition first is what made the null
result usable.** 56.6 is the highest p25 in nine days. Read without the
pre-registered band it is a tempting recovery story, and I would have had every
incentive to tell it, having just shipped the change. Read against "~43–53 means
not the cause", it is noise and the hypothesis is dead. The step change is now
*more* tractable than before, because the candidate list is shorter and the
surviving hypothesis has to explain something quite specific: a one-day step
that survives Ollama upgrades, reboots, a co-tenant's removal and a concurrency
semantics change, while leaving `conc=1` and the median untouched and depressing
only the lower quartile.

**Reinforced:** this fleet has now had three confident inferences reversed by
measurement in two days — "openclaw removal restored the fleet", "`prompt_tokens`
counts cache misses", and "unbounded dispatch explains Aug-22". The pattern is
not carelessness, it is that plausible mechanisms are cheap and measurements are
not. Record the eliminated hypotheses as carefully as the findings; `docs/issues.md`
now carries an explicit **do not re-propose** list for exactly this reason.

---

## 2026-10-02: A documented gotcha was wrong, and I nearly "fixed" a working check to match it

**Evidence.** Auditing why `context_waste` had been a standing WARNING, I started
from CLAUDE.md's claim that `prompt_tokens` records `prompt_eval_count`, "i.e.
cache misses, NOT full context". If that held, every context-sizing number herd
computes is deflated by however well prefix caching is working, and the better the
cache performs the more "waste" the check invents. I was two edits from rewriting
the check on that basis. The test that stopped me was four lines — send an
identical prompt twice to Ollama 0.34.4:

```
run 1 (cold): prompt_eval_count=4074  prompt_eval_duration=2.235s
run 2 (warm): prompt_eval_count=4074  prompt_eval_duration=0.021s
```

Prefill duration fell 106x, so the cache was unambiguously hit, and the count did
not move. `prompt_eval_count` is the **full prompt length**. The original note had
conflated "absent from traces" (a bypassing client's request never reaches
`request_traces` at all — which was the actual 2026-08 finding) with "deflated in
traces" (herd's own requests). Same gotcha, second wrong claim: it said
fully-cached prompts may emit no `new prompt` line in Ollama's log. Both runs
emitted one. That is why 674 traces reconciled against 679 backend lines over the
same 2.4 h window — 0.7% apart, not the loose agreement the note led me to expect.

**Insight 1 — a wrong fact in CLAUDE.md is more expensive than a missing one.**
Every agent on this repo reads that file and treats it as settled. A missing fact
gets measured; a wrong one gets *built on*. This one would have produced a
"fix" that broke a correct check, with a confident commit message citing the
documented rationale. Three things made it survivable: the claim was specific
enough to test, the test was cheap, and the instinct to run it before editing.
**When a CLAUDE.md gotcha is load-bearing for the change you are about to make,
re-derive it first.** Both corrections now carry their reproduction inline, so the
next agent can re-check in thirty seconds rather than trusting me.

**Insight 2 — the measurement being right does not make the recommendation
right.** With `prompt_tokens` vindicated, gpt-oss:120b really does see p99 ~5.3K
prompts against 131,072 allocated, and `context_waste` really does compute 16,384.
But that reduction had already been tried: on 2026-09-22 the per-slot context went
131072 -> 32768, still 23x the p99 prompt and comfortably fitting by the check's
own arithmetic, and TTFT went 1.0s -> 6.3s for six days. So the check's arithmetic
was sound and its advice was still the thing that caused the incident. A metric can
be measured correctly, be the right metric, and still not support the decision
being made from it.

**Insight 3 — and the automation would have reverted the fix for that incident.**
`context_optimizer._check_and_optimize` overwrote *any* override every 5 minutes
when `num_ctx_auto_calculate` was on, including the hand-set
`gpt-oss:120b=131072` that ended the regression. Simulated against live trace
data, it would have reset it to 16384 and queued an Ollama restart to apply it.
The tell that this was a bug and not a decision: `_auto_initialize_overrides` had
always skipped a model with an existing override, and only the periodic path did
not. **Two code paths that read the same config and disagree about whose data it
is are a bug even before you find the scenario** — the asymmetry is the evidence.
herd now tracks what it set itself (`_auto_set`) and manages only that.

**Insight 4 — a WARNING nobody can act on is how a board stops being read.**
`context_waste` had been WARNING for as long as anyone looked, on two models both
pinned on purpose. That is indistinguishable from noise, and this fleet has now
lost six days (the 32768 regression) and four days (the trace-write failures) to
things hiding behind exactly that. Severity now follows what is *actionable*, not
what is true: INFO when every oversized model is deliberately pinned. The card
still reports the memory cost — it just stops demanding a change it cannot justify.

---

## 2026-09-28: `OLLAMA_CONTEXT_LENGTH` is not a fallback — it silently overrode a per-request `num_ctx` and cost 6x prefill

**I caused this one.** On 2026-09-22 I set `OLLAMA_CONTEXT_LENGTH=32768` to stop a model-load deadlock. It worked, and it also quadrupled prefill latency on the model serving 99% of traffic. I verified the thing I fixed and did not measure the thing I might have broken.

**What the var actually does.** Ollama launches llama-server with `-c NumCtx x OLLAMA_NUM_PARALLEL`. `OLLAMA_CONTEXT_LENGTH` sets `NumCtx`, and it is documented as "context length to use **unless otherwise specified**" — but in practice it won over the `num_ctx=131072` the router injects on every request. gpt-oss went from `-c 524288 -np 4` (131,072/slot) to `-c 131072 -np 4` (**32,768/slot**).

**The damage, and the giveaway:**

| | before | after |
|---|---|---|
| gpt-oss per-slot context | 131,072 | 32,768 |
| prefix-cache hits in the Ollama log | **5,772** | **770** (over a longer window) |
| TTFT | ~1,010 ms | ~6,300 ms |
| total latency | ~5,300 ms | ~10,500 ms |
| decode (conc=1) | 76.2 tok/s | 76.1 tok/s — **unchanged** |

Decode was untouched, which is exactly why this hid: the fleet's mean latency doubled while every throughput number looked fine. The router was even logging the conflict every single request and losing:

```
Dynamic num_ctx: injected num_ctx=131072 for gpt-oss:120b
Context protection: client wants num_ctx=131072 but gpt-oss:120b on bb only has context=32768
```

Shrinking the per-slot context collapsed prefix-cache reuse, so every request re-prefilled its full ~1,440-token prompt instead of reusing a warm prefix.

**The fix is to pin the var to the largest per-slot context the fleet needs (131072 here), not to the smallest.** Per-model contexts belong in `FLEET_NUM_CTX_OVERRIDES`, which the router injects per request and which demonstrably works: after the revert, gpt-oss runs `-c 524288 -np 4` (131,072/slot) and gemma3 runs `-c 131072 -np 4` (32,768/slot), simultaneously.

**And the deadlock I was originally chasing never needed this var.** It was Ollama predicting 341.7 GiB for a 16 GB model (`predicted_num_ctx=524288`), deciding it had to evict, being unable to (gpt-oss is `KEEP_ALIVE=-1`, `expires_at: 2319`), and then **hanging forever instead of erroring**. With the var reverted, gemma3 loads in 3.7 s and the scheduler reports `predicted="99.6 GiB" ... "fits alongside existing models"` — because the load request carries its own `num_ctx=32768`. The global cap was never the fix; a load request without `num_ctx` was the trigger.

**Insight — the shape of this mistake generalises.** A config change that fixes a rare failure can pay for it continuously in the common path. The deadlock affected one model with ~12 requests/day; the cap taxed ~8,000 requests/day. **Before accepting a config workaround, ask which path pays for it and how often, then measure that path.** A one-line check (`TTFT` before vs after) would have caught this in minutes instead of six days.

**Trap: an env var read by a GUI app needs the app restarted, not the child.** `launchctl setenv` only affects newly-launched processes. Killing `ollama serve` is not enough — the Electron parent (`Ollama.app/Contents/MacOS/Ollama`) inherited the old value at ITS launch and passes it to every child it respawns. The serve process came back with the stale `32768` twice before I killed the parent. Also kill orphaned `llama-server` processes (they reparent to launchd, `ppid=1`, and keep serving models at the old context).

**Trap: the stray Homebrew ollama can win the port race and serve a 6-month-old build.** During one restart `/api/version` briefly reported `0.16.3` instead of `0.34.4`. `homebrew.mxcl.ollama` is now `bootout`'d and `disable`d. Always re-check the version after an Ollama restart — and note the brew CLI at `/opt/homebrew/opt/ollama/bin/ollama` reports its own stale client version, which is not what is serving.

**Also fixed here (`server/streaming.py`):** `pre_warm` logged `f"... error: {e}"`, and httpx timeout exceptions stringify to `""` — producing the literal `"Pre-warm gemma3:27b on bb error: "`, a 12-minute retry loop that never said why. It now logs `type(e).__name__` too. Its `timeout=120.0` also aborted mid-load (a 65 GB cold load takes 45-60 s warm-cache, minutes cold), so a progressing load was logged as a failure and retried against a backend still busy with the previous attempt; now `PRE_WARM_TIMEOUT_S = 900`. Both pinned by tests in `tests/test_server/test_streaming_failures.py`.

**Two retractions from this stretch, recorded so they are not re-derived:** the "transient `herd-node` at `up 00:00`" I flagged twice was my own `ps` invocation mixing `-A` with `-p` and printing an unrelated shell — there has only ever been one herd-node. And the earlier "pre-warm omits `num_ctx`" hypothesis was wrong; `pre_warm` passes it correctly.

---

## 2026-08-23: The 15% decode "regression" was a second client bypassing the router

**Root cause: the globally-installed `openclaw` CLI daemon was configured to call `http://127.0.0.1:11434` directly, not herd.** It contributed **27% of Ollama's load that herd could not see**, and it only started doing so because of an *auth failure cascade*.

**Identifying it took one wrong turn worth recording.** `ps` showed the client as `openclaw-gateway` — but that is a node `process.title`, not a path, and `cwd` was `/`. Asking the obvious owners was misleading: the `~/Desktop/projects/openclaw` and `news-community` projects genuinely do not call Ollama, and their maintainers correctly said so. The real identity came from the file descriptors:

```bash
lsof -p <pid> | awk '$4=="txt"{print $NF}'   # -> ~/.nvm/.../lib/node_modules/openclaw/...
lsof -p <pid> | grep -E '\.json$'            # -> ~/.openclaw/openclaw.json
```

It was the **global npm package** (`~/.nvm/versions/node/v24.13.1/lib/node_modules/openclaw`) driven by `~/.openclaw/openclaw.json`, entirely separate from the same-named project folder. The offending line:

```json
"models": { "providers": { "ollama": { "baseUrl": "http://127.0.0.1:11434", "api": "ollama" } } }
```

**Why it started at the reboot — and this is the part worth generalising.** openclaw's own `gateway.err.log` shows the trigger:

```
model fallback decision: decision=candidate_failed requested=openai-codex/gpt-5.5
  reason=auth next=ollama/gpt-oss:120b detail=No API key found for provider "openai-codex"
model fallback decision: decision=candidate_succeeded requested=openai-codex/gpt-5.5
  candidate=ollama/gpt-oss:120b
```

Its configured cloud model lost its credentials, and its **fallback chain silently redirected the entire workload onto the local fleet** — thousands of `ollama/gpt-oss:120b` calls, including 3,299 auth failures, 8,340 `error=503`, and 708 timeouts. Nobody chose to point that traffic at the herd; an auth error did. **When a neighbouring tool has a local model in its fallback chain, any upstream auth or quota failure becomes load on your fleet, with no announcement on either side.**

Resolution: the daemon was stopped and its launch agent disabled (`launchctl bootout gui/$UID/ai.openclaw.gateway` + `launchctl disable`), since the project was no longer in use.

**Symptom:** fleet decode on `gpt-oss:120b` fell ~69 → ~59 tok/s (−15%) and stayed there, arriving fully formed at the first traffic after the reboot.

**The proof, on complete days only** — llama-server tasks (from `~/.ollama/logs/server.log`) versus herd's own trace count:

| day | ollama tasks | herd traces | invisible | % of load |
|-----|--------------|-------------|-----------|-----------|
| 08-16 | 7821 | 7687 | +134 | +1.7% |
| 08-17 | 7617 | 8018 | −401 | −5.3% |
| 08-18 | 8113 | 7738 | +375 | +4.6% |
| 08-19 | 8261 | 8011 | +250 | +3.0% |
| 08-20 | 7832 | 8137 | −305 | −3.9% |
| **08-22** | **8189** | **5959** | **+2230** | **+27.2%** |

Before: zero within ±5% noise. After: a quarter of the machine's work is from a client herd never scheduled.

**Confirmed live.** Watching `~/.ollama/logs/server.log` for an oversized task while sampling `lsof -nP -iTCP:11434 -sTCP:ESTABLISHED` caught it in the act at 13:48:56:

```
=== BIG TASK DETECTED 13:48:56 ===
slot operator(): id 2 | task 2746195 | new prompt, task.n_tokens = 77088
  node      pid=33999  127.0.0.1:61620 -> 127.0.0.1:11434   <-- openclaw-gateway
  python3.1 pid=14841  [::1]:61284     -> [::1]:11434       <-- herd
  python3.1 pid=14853  [::1]:61615     -> [::1]:11434       <-- herd-node
```

Handy fingerprint on this box: **herd connects over IPv6 (`::1`), the stray client over IPv4 (`127.0.0.1`)** — so `lsof -nP -iTCP:11434 -sTCP:ESTABLISHED` alone separates router traffic from bypass traffic at a glance. The job runs on a 30-minute cadence (12:18:53, 12:48:52, 13:18:55, 13:48:56).

**Confirmed by removal.** openclaw was stopped and its launch agent disabled at 14:09. The next 30-minute oversized task (due ~14:18:54) never fired, and 25 minutes of clean production traffic (n=114) measured:

| metric | healthy Aug 15–21 | broken Aug 22–23 | after removal |
|--------|-------------------|------------------|---------------|
| mean | 69.5 | 58.9 | **72.7** |
| median | 76.2 | 71.7 | **74.7** |
| **p25** | 74.2 | **41.7** | **74.2** |
| p10 | — | 34.3 | **73.7** |
| conc=3 | ~68 | ~50 | **74.6** |
| conc=4 | ~51 | ~42 | **73.4** |

p25 returned exactly to the healthy baseline and the concurrency cliff disappeared — conc=3 and conc=4 now match conc=1, which they never did even during the "healthy" period. That residual pre-existing tail (p10 ≈ 43 back then) is worth noting: some co-tenancy cost was present all along and simply below the threshold of notice. Caveat on this measurement: 25 minutes at a quieter concurrency mix than a full day, so treat a 24-hour comparison as the real confirmation.

**CORRECTION (2026-09-29).** The recovery table above is wrong, and the error is instructive: it was measured over 25 minutes (n=114 overall, n=12 at conc=3) during a quiet period, then reported as a restored baseline. Seven months of daily data say otherwise. p25 went 43.0 on the day of removal to 44–49 over the following week — never back to Aug 21's 73.4 — and conc=3 stayed flat at ~52 against 68.0 before the step. **openclaw was worth roughly 5 points of p25, not 30.** The Aug 22 step change is still unexplained and is now tracked as an OPEN issue.

The wider lesson is about baselines, not about openclaw: conc=3 has oscillated between ~46 and ~75 continuously since March while conc=1 held steady at 70–76. Anchoring on Aug 15–21 — one of the high phases — made a month of stable ~52 look like ongoing decay, and that false trend was repeated in several reports. **Plot the whole history before calling anything a regression.**

**Why it hurts so much more than 27% of extra requests should.** Two compounding effects:

1. **herd's concurrency cap is computed against a slot count it does not exclusively own.** `QueueManager` caps `bb:gpt-oss:120b` at 4 to match llama-server's `-np 4`. With a second client also filling those same 4 slots, herd's "conc=2" is really occupancy 3–4 at the backend. Every scoring and queueing decision is made against a number that is now wrong. Measured effect: the share of traffic herd *observes* at conc≥3 went 23% → 44%, and per-request rate at conc=3 fell from ~68 to ~50 tok/s.
2. **181 of the invisible requests carry 8K–77K token prompts that re-prefill from scratch.** Pre-reboot, in 51,099 tasks over 6.5 days, **not one** task exceeded 8K tokens. After: 181 over 8K, 103 over 30K, max 77,088. The log shows `restored context checkpoint (… n_past = 1)` — nothing reused — then 2048-token prefill chunks grinding for **80+ seconds** (30.09 s at only 48% progress). Chunked prefill monopolises the unified batch, so every co-resident slot's decode is starved for the duration. Total logged prefill time went from **25–84 s/day to 1,795–2,471 s/day — a 30–50× jump.** Requests within 60 s of one of these are over-represented in the slow quartile by **2.6×**; within 120 s they run at 43.8 vs 72.3 tok/s (−39%).

**The regression is a tail effect, not a shift.** This is why the headline number misleads:

| day | mean | median | **p25** | slowest-5% |
|-----|------|--------|---------|------------|
| Aug 15–21 | 69.5 | 76.2 | **74.2** | 35.0 |
| Aug 22–23 | 58.9 | 71.7 | **41.7** | 24.7 |

The typical request lost 6%. The **bottom quartile lost 44%** — the slow tail grew from ~10% of traffic to ~25%. Quoting the mean made this look like a uniform engine slowdown, which sent the investigation chasing the engine for hours.

**Architectural lesson: herd's scheduler assumes it is the only client of its backends.** Every signal it scores — queue depth, free slots, session affinity, context fit — is derived from what herd itself dispatched. Direct-to-Ollama traffic is not merely unmeasured, it silently invalidates the scheduling math. Anything on the box configured with a bare `OLLAMA_BASE_URL`/`OLLAMA_HOST` default (`http://localhost:11434`) will do this. **Point such clients at the router (`:11435`) — herd is Ollama-API compatible, so it is usually a one-line env change.** A health check comparing llama-server's task count against herd's dispatch count would have caught this in minutes rather than hours; see `docs/issues.md`.

**Wrong turns worth remembering — every one of these looked convincing:**

1. **"It's the Ollama version."** The reboot moved 0.32.13 → 0.32.15, whose notes advertise a TTFT halving and "llama.cpp dependency updates" (b10380 → b10488), and our TTFT did improve 850 → 665 ms. Killed by extracting 0.32.13's *bundled* `llama-server` from its release zip and A/B-ing it against 0.32.15's on the real blob with identical flags — 82.65 vs 82.95 tok/s at conc=3, 16.04 vs 16.40 on a mixed workload. **A downgrade would have changed nothing.** (Also: 0.33.0-rc1/rc2 pin the same b10488 — check `LLAMA_CPP_VERSION` before assuming a release changes the engine.)
2. **"It's upstream llama.cpp bug #27126/#27084."** Real, similar-sounding, and *not ours* — CPU/OpenMP-specific, fixed by #27133 before b10488.
3. **"The workload is identical."** Concluded from *median* prompt tokens (858 → 866). The median was genuinely unchanged; the p99 went 4,724 → 12,454 and the max 7,651 → 77,088. **Medians cannot see a tail.**
4. **"Requests are serialising."** A 100-second `/slots` poll showed never more than one slot busy. Firing 3 concurrent requests on purpose showed 2–4 busy. That poll had simply landed in a quiet window.
5. **"Concurrency rose, so the clients changed."** Per-bot self-concurrency was flat (botbook 1.08→1.12, inbed 1.15→1.15) and Aug 17 served *more* traffic at better throughput. Observed concurrency was an *effect* — of invisible co-tenancy plus longer service times, which feed back into more overlap.
6. **A single-stream benchmark reported 75 tok/s** — faster than the pre-regression fleet average — because one request alone never meets the invisible traffic.

**Diagnostic that actually worked, and should be first next time:** compare backend-side task counts with router-side dispatch counts.

```bash
grep -c "new prompt, n_ctx_slot" ~/.ollama/logs/server.log     # what the backend really did
sqlite3 ~/.fleet-manager/latency.db \
  "SELECT date(timestamp,'unixepoch'), COUNT(*) FROM request_traces GROUP BY 1"
```

If the **backend** count sustainedly exceeds the router count, stop tuning the engine and go find the other client. The reverse (`router > backend`) is benign — backend lines are dated by the nearest preceding `[GIN]` line, logs rotate, and fully-cached prompts may emit no line at all. This is a tripwire, not an audit; confirm any trip with `lsof -nP -iTCP:11434 -sTCP:ESTABLISHED` before drawing conclusions.

---

## 2026-08-14: The newest MLX models don't run on a 512 GB box — and forcing one hard-crashed it

**Context:** Evaluating whether to add the biggest 2026 open models to the fleet. Two — DeepSeek-V4-Flash and GLM-5 — are the leaderboard darlings. Neither runs on the M3 Ultra 512 GB, for two *different* reasons, and chasing the second one **hard-crashed the machine**.

**DeepSeek-V4-Flash — arch not in the runtime.** `mlx-community/DeepSeek-V4-Flash-4bit` downloads fine but `mlx_lm.generate` fails with `Model type deepseek_v4 not supported`. `deepseek_v4` is in *no* released mlx-lm and not on git main either (only an unmerged PR); the community runs it by hand-dropping a `deepseek_v4.py` into `mlx_lm/models/` — a monkeypatch, not a supported install — and even then it has a decode-time Metal leak (mlx-lm #1332, crash at ~11K tokens). Not deployable.

**GLM-5-4bit — too big to *load*, though it fits on disk.** The `mlx-community/GLM-5-4bit` build is **419 GB** (744B params). On the first inference (lazy load), RSS climbs to ~290 GB then the process is **SIGKILLed with no traceback** — even on an empty box with ~510 GB free and `iogpu.wired_limit_mb` raised to 448 GB. Root cause: **MLX's mmap load transient** — `load_safetensors` maps the file and the first forward pass forces those pages resident *while* copying them into Metal buffers, so peak ≈ ~2× the loaded portion, crossing physical RAM → macOS jetsam kills it. **Raising the wired limit does NOT help** — the trigger is total physical RAM (wired buffers + not-yet-evicted mmap pages), not the wired cap. A model's on-disk size fitting in RAM says nothing about whether it *loads*.

**Forcing it crashed the box.** With `iogpu.wired_limit_mb` raised to 448 GB (leaving only 64 GB for the OS) + a 279 GB HF download flooding the file cache + the bots running, the machine **hard-locked and force-reset** (`shutdownStall` + `ResetCounter`, no `.panic` file, and the pre-crash unified log did not survive — the signature of a total lockup, not a graceful panic). Cause is **undeterminable** from the surviving logs; most consistent with a GPU/Metal or memory-pressure deadlock under the combined heavy-MLX + wired-raise + disk-cache load. Notably only ~110 GB was actually wired at crash time, so simple wired-exhaustion doesn't fully explain it — the honest verdict is *unknown*, and heavy MLX work on this box can lock it up without a trace.

**Insight:** On 512 GB Apple Silicon, **runtime maturity and the mmap load ceiling gate model availability far more than RAM quantity or benchmark score** — verify a model *loads and generates*, don't infer it from disk size or a leaderboard. Smaller GLM-5.2 quants (256–360 GB, isolated venv + the PR #1410 `glm_moe_dsa.py`) are the theoretical path, but the DeepSeek-sparse-attention decode path *also* crashes at ~6.5K tokens on this exact hardware (mlx-lm #656), so even a loadable build is decode-unstable. **`iogpu.wired_limit_mb` is a footgun** — raising it to fit an oversized model removes the OS's memory safety margin and can hard-lock the machine; the reward (a decode-unstable model) isn't worth risking a serving box. **What we run instead:** GLM-4.7-Flash and GLM-4.7 full (~180 GB) co-reside cleanly with the bots. See also the 2026-07-17 "I kernel-panicked the box by ignoring a number" entry — same family of lesson: respect the memory numbers.

**What actually shipped from this evaluation:** four new *runnable* models tested and added to the catalog (`qwen3-vl:32b` vision, `qwen3.6:27b`, `qwen3.6:35b-a3b`, `muse-glimmer:30b`), the Ollama upgrade that unlocked muse-glimmer, and the `is_thinking_model` fix so muse-glimmer's `thinking` budget gets inflated. The big two were correctly *rejected* — a real outcome, not a failure.

---

## 2026-07-31: A DHCP lease change orphaned the co-located node — mDNS cached a dead router IP

**Evidence:** A client (`Sable`) hammered the router with `Ollama 503 ({"error":"model 'gpt-oss:120b' exists but no node can serve it right now"})`, retrying every 10s. Everything looked healthy locally: `herd`, `herd-node`, and Ollama were all up, `gpt-oss:120b` + `gemma3:27b` + `deepseek-r1:70b` resident, both MLX servers healthy. But `/fleet/status` showed **both nodes offline**, and the node log was repeating `WARNING Cannot reach router at http://10.0.0.224:11435: All connection attempts failed`. The machine's current IP was **10.0.0.100** (en1); `10.0.0.224` was a dead address — the box's *previous* DHCP lease. The node had discovered the router via mDNS back when the router advertised `.224`, cached it, and never refreshed after the lease changed. Router alive, node alive, zero online nodes, every request 503s. Fix: pinned `FLEET_NODE_ROUTER_URL=http://localhost:11435` in `~/.fleet-manager/env` and clean-restarted both — `bb` re-registered online and a live `gpt-oss:120b` generate returned 200.

**Insight:** This is the **router-URL sibling of the 2026-07-30 node-id drift** — same root cause (a network-derived value that DHCP/roaming silently mutates), different field. Pinning `FLEET_NODE_NODE_ID=bb` fixed identity but did nothing for *discovery*: mDNS still resolved the router to a stale LAN IP. On a box that runs **both** the router and a node, the node should never route through the LAN to reach its own local router — pin `FLEET_NODE_ROUTER_URL=http://localhost:11435` and mDNS drops out of the loop entirely, DHCP-proof. (Only effective since `0.9.1` fixed the kwarg-shadowing bug that made this exact env var inert.) General rule for this fleet: **any value derived from the network — hostname, LAN IP, mDNS advertisement — will drift the moment you change networks; pin the ones that anchor identity or discovery.** The tell was in the first two commands: node process up + `Cannot reach router at <an-IP-that-isn't-ours>` = stale discovery, not a crash.

---

## 2026-07-17: Two false alarms from one bug — the log timestamps are UTC, the fleet isn't

**Evidence:** Scanning `herd.jsonl` for errors twice produced confidently wrong answers in the same session. First: `0 ERRORs in 8h` on a fleet that had logged 399 — the parser used `timestamp`/`message`, but `JSONLFormatter` writes `ts`/`level`/`logger`/`msg`, so every record silently failed the filter. Second, after fixing the field names: `218 warnings in the last 3 minutes` — which nearly blocked a green-light to resume production work. The real number was **0**. Cause: `ts` is ISO-8601 *with* a `+00:00` offset (`2026-07-17T10:22:21.109982+00:00`) while the box runs UTC-8. `time.mktime(time.strptime(ts[:19], ...))` treats that UTC string as **local**, yielding epochs **8 hours in the future** — so `ts >= now - 180` matched **every line ever written**. The tell was visible and ignored: a "last 3 min" query returning 218 rows from a log with ~91 lines in the window.

**Insight:** This is the same failure family as the 2026-05-15 grep-pattern miss (`'"level":"ERROR"'` without the space), and it fails in *both* directions — false-clean and false-alarm. A false-clean hides an incident for days; a false-alarm burns trust and blocks real work. Both come from asserting on a log's shape without verifying it. **Parse with `datetime.fromisoformat(ts).timestamp()`** (it honours the offset), use the real field names, and **always print the total line count alongside a windowed query** — if "last 3 minutes" returns thousands of rows, the clock math is wrong, not the fleet. Cheap invariant, catches the whole class.

---

## 2026-07-17: I kernel-panicked the box by ignoring a number I had already printed

**Evidence:** A `watchdog timeout: no checkins from watchdogd in 90 seconds` panic took down the M3 Ultra at 02:11 during Ollama upgrade testing. Not memory exhaustion — the machine was *starved* for 90 straight seconds. Cause was testing method: a `/fleet/pin` test on a 290 GB model fell through to a real load; curl gave up after 20 s, I checked the pin store, saw it hadn't persisted, and moved on — but the **load kept running server-side for minutes**, persisted the pin on completion (it reappeared after reboot), and the sustained memory/IO starved `watchdogd`. The warning sign was in my own output, unread: **a 19 GB model reporting a 394-second load time**. On a healthy box that load is seconds. I ran three more heavy tests after seeing it.

**Insight:** Three compounding lessons. (1) **A slow load is a stop signal, not a curiosity** — 394 s for 19 GB means the box is already thrashing, and everything after it is stacking onto a machine in distress. (2) **A client timeout does not cancel server-side work** — curl returning doesn't mean the 290 GB load stopped; it kept going and *persisted state*. Never infer "it didn't happen" from "my request gave up." (3) **The plan said "read-only first, do not disturb the soak"** and I wrote that sentence myself before ignoring it. Memory-heavy measurements belong on an idle fleet, one at a time, with `memory_pressure` + `vm.swapusage` checked between each. Following your own plan is the cheap version of this lesson; the expensive version is a kernel panic and a paused workday.

---

## 2026-07-17: Ollama 0.24 → 0.32.1 — the fix was llama.cpp, not the MLX we upgraded for

**Evidence:** We upgraded chasing Ollama's native MLX runner (real: `x/mlxrunner`, MLX C-API bindings, 6,925 `mlx` strings in the binary). Results on the same M3 Ultra: **glm-4.7-flash 13.7 → 77.8 tok/s (5.7×)**, gpt-oss:120b 50.9 → 74.5, prefix cache 568 ms → 38 ms cold-vs-warm (29×/token). But **MLX never ran**: 0 `mlx` mentions in a 5 MB server log, `ggml_metal_init` + `llama_model_loader` throughout, `OLLAMA_NEW_ENGINE` unset. The glm fix is visible upstream in llama.cpp: `handle_glm4moelite: detected Ollama-format glm4moelite GGUF; translating to deepseek2 (MLA conventions)` — it stopped CPU-offloading the experts. Meanwhile our own `mlx_lm.server` serves the same model at **59 tok/s**.

**Insight:** **Ollama's llama.cpp path is now 32% faster than our MLX subsystem — with Ollama's MLX still switched off.** Two years of local-inference strategy assumed "Ollama is the slow, convenient path; MLX is the fast path you bolt on." That inverted while we weren't looking, because we were 8 versions behind and documenting `0.20.4` while running `0.24.0`. Every piece of guidance built on the old premise ("use `mlx:` for GLM", "Ollama can't prefix-cache", "macOS hardcodes a 3-model cap") turned out false on 0.32.1. **A dependency's weaknesses are not permanent, and a documented constant can outlive its truth silently.** Pin the version *and* re-verify the beliefs attached to it — and put the dependency's version in the soak checks so the drift can't hide.

---

## 2026-04-02: shutil.which() blind spots in tool-installed binaries

**Evidence:** Image generation stopped working after every Herd restart. The node agent couldn't find `mflux-generate-z-image-turbo` even though `uv tool list` confirmed it was installed. Root cause: `uv tool install` puts binaries in `~/.local/bin/` via symlinks, but when `uv run herd-node` launches the Python process, `~/.local/bin` isn't in `$PATH`. `shutil.which()` only checks `$PATH`. The fleet status showed `image=none, port=none` — zero image capabilities reported despite mflux being fully functional if called with the full path.

**Insight:** Any system that discovers external tool capabilities via `shutil.which()` or `subprocess` is vulnerable to PATH blindness. The fix isn't to manipulate PATH (fragile, platform-specific) — it's to check known installation directories explicitly. We added `_which_extended()` that checks `~/.local/bin`, `/opt/homebrew/bin`, and `/usr/local/bin` as fallbacks. This pattern applies to any agent/collector that needs to discover installed CLI tools.

---

## 2026-04-02: Silent success is worse than loud failure

**Evidence:** Two bugs masked failures as successes for weeks: (1) Client disconnects (`GeneratorExit`) were caught and marked "completed" — 0 failures in the dashboard while the other agent reported 4 fetch failures. (2) Streams ending without Ollama's `done: true` (process crash, TCP drop) also marked "completed". The dashboard showed 24,650 completed, 1 failed. The real failure count was hidden.

**Insight:** In distributed systems, the most dangerous bugs aren't the ones that crash — they're the ones that silently succeed. A streaming proxy must distinguish between "stream completed normally (got done:true)" and "stream ended without error but without completion signal." The `GeneratorExit` exception in Python async generators is especially treacherous — it's the correct way for consumers to signal "I'm done" but it looks identical to "I crashed/timed out." Always check for a positive completion signal (`done: true`, final chunk, etc.) rather than assuming "no error = success."

---

## 2026-04-02: Thinking models break the num_predict contract

**Evidence:** Agent reported empty responses from `gpt-oss:120b` with `num_predict=200`. All 200 tokens went to chain-of-thought reasoning (`message.thinking`), leaving 0 for visible output. Ollama returned `done_reason: "length"` and empty `message.content`. From the client's perspective: successful completion, no error, no content. The fix was router-level: auto-detect thinking models and inflate `num_predict` by 4× (200 → 1024) before forwarding to Ollama.

**Insight:** Thinking models fundamentally change the token budget contract. `num_predict` no longer means "max output tokens" — it means "max thinking + output tokens." This is a breaking semantic change that no client-side code expects. The router is the ideal place to fix it because: (1) it sees all requests, (2) it knows which models are thinking models via the catalog, (3) it can inflate transparently without client changes. The pattern: when an upstream system changes semantics, the proxy layer should absorb the translation. Same principle as context protection.

---

## 2026-04-02: launchctl setenv is a lie (on macOS)

**Evidence:** Set `OLLAMA_NUM_PARALLEL=2` via `launchctl setenv` and confirmed it worked (`launchctl getenv` returned 2). Ollama restarted fine with the new value. But `~/.zshrc` contained `launchctl setenv OLLAMA_NUM_PARALLEL 16`. The next time any terminal opened, the zshrc re-ran and silently overwrote the value back to 16. Ollama kept running with 2 (already loaded), but the next Ollama restart would pick up 16 again. Another agent caught it.

**Insight:** `launchctl setenv` is session-scoped and overridden by shell profile scripts. For persistent macOS environment changes, you must update both `launchctl setenv` (immediate) AND the shell profile (`~/.zshrc`, `~/.bash_profile`). The KV cache bloat health check we added detects the symptom (VRAM > expected weights) but can't detect the env var revert itself. Defense in depth: fix the config file, apply the runtime change, and add monitoring for the downstream effect.

---

---

## 2026-04-08: Context window utilization is shockingly low

**Evidence:** `GET /dashboard/api/context-usage` on a fleet with 67K+ requests over 7 days showed gpt-oss:120b allocated at 131,072 context but actual total token usage (prompt + completion) was: p50=1,100, p95=4,120, p99=5,409, max=34,721. That's 4.1% utilization at p99. The model was using ~120GB VRAM (67GB weights + ~50GB KV cache) when it could have used ~70GB at 16K context — wasting 50GB that prevented other models from loading.

**Insight:** Default context windows are set for the model's maximum capability, not actual usage. In practice, 99% of requests use <5% of the allocated context. This KV cache waste is invisible without measuring actual token distributions. The fix is dynamic num_ctx management: measure p99 of total tokens (prompt + completion, not just prompt), add 50% headroom, round to next power of 2. Critical: use p99 of TOTAL tokens not just prompt — setting 8K based on prompt p99 caused output truncation because completion tokens need context space too. The 24h rolling max prevents quiet periods from under-sizing.

---

## 2026-04-08: Ollama evicts by VRAM pressure, not by model priority

**Evidence:** Smart benchmark tried to load codestral:22b alongside gpt-oss:120b (at 131K context). Despite 390GB "available" RAM, Ollama evicted gpt-oss to make room for codestral. The router didn't cause this — Ollama's internal memory manager decided what to evict. The smallest model (llama3.2:1b at 2GB) survived because it loaded last. After reducing gpt-oss to 16K context (freeing ~50GB KV cache), all three models coexisted.

**Insight:** Ollama's eviction is space-based, not priority-based. It doesn't know which model is "more important" — it just evicts whatever frees enough memory. `OLLAMA_KEEP_ALIVE=-1` prevents time-based eviction but not space-based eviction. The only way to prevent eviction is to ensure total VRAM fits: model weights + KV cache (context × parallel slots × overhead) for ALL loaded models must be < available unified memory. On Apple Silicon, "available" RAM reported by the OS includes memory that Ollama considers used for KV cache. The dynamic num_ctx feature directly addresses this by shrinking KV cache to actual needs.

---

## 2026-04-22: Ollama's llama.cpp engine with FA + Q8 KV beats raw mlx-lm on M3 Ultra (and has working prompt cache)

**Evidence:** Ran a head-to-head 25-turn multi-turn benchmark comparing `mlx_lm.server` (mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit) against Ollama's qwen3-coder:30b on identical M3 Ultra 512GB hardware. Both at 262144 native context. Simulated a Claude Code session where each turn extends the prior conversation by ~500 tokens.

Results:
- **Ollama median TTFT: 306ms** (steady state 315ms across turns 5-25)
- **MLX-lm median TTFT: 422ms** (steady state 488ms)
- Ollama max: 509ms | MLX max: 1,250ms
- Both stay FLAT through 50-message conversations — **prefix caching works on both**
- Growth from turn 1 → turn 25: MLX 0.75×, Ollama 1.21× (neither grows significantly)

Critical context for the comparison: **Ollama is NOT running MLX on this machine.** The ollama.log shows `WARN MLX dynamic library not available error="failed to load MLX dynamic library"` — the Mac App build can't find the MLX dylib. Ollama is using its native engine (`--ollama-engine` flag on runner process confirms llama.cpp-derived backend) with `OLLAMA_FLASH_ATTENTION=1` and `OLLAMA_KV_CACHE_TYPE=q8_0`. So the real comparison was raw-mlx vs a tuned llama.cpp, not mlx-vs-mlx.

**Insight:** Two important corrections to earlier assumptions about ollama-herd performance.

**(1) "Ollama has no prompt caching" was wrong.** For sequential requests sharing a common prefix (the exact shape of a Claude Code multi-turn session), Ollama's native engine caches the KV state and reuses it. TTFT stays flat across 50-message conversations. The 8-second TTFT we saw earlier in different contexts (e.g. laptop M5 Pro trace, initial large-context loads) was not "no prefix cache" — it was (a) cold load after context reallocation, or (b) underpowered hardware (M5 Pro's 20 GPU cores vs M3 Ultra's 80), or (c) cache miss from a different session shape.

**(2) Raw mlx-lm is NOT a faster alternative** for this model on this hardware. The llama.cpp tuning (flash attention + q8 KV cache + years of Apple Silicon metal-kernel optimization) outperforms raw mlx-lm.server. mlx-lm may still be worth using for a different reason — bypassing Ollama's 3-model cap (see previous observation) — but not for single-model speed. If we had Ollama's MLX backend working (the dylib is missing on this install), the comparison might flip, but only for Qwen3.5 models; qwen3-coder isn't covered by Ollama's MLX preview as of April 2026.

**Corollary lesson: don't re-allocate `num_ctx` between requests.** Every time `pre-warm with num_ctx=X` then `pre-warm with num_ctx=Y` runs, the KV cache resets and the prompt cache drops. To keep prefix caching working, pick a context size and stick with it. The clean way to lock it: create a Modelfile variant (e.g. `FROM qwen3-coder:30b\nPARAMETER num_ctx 40960` → `ollama create qwen3-coder:30b-agent -f ...`) and map Claude tiers at the variant, so the specific context size is part of the model identity and Ollama never reallocates it out from under you. Implemented 2026-04-22 as `qwen3-coder:30b-agent` at 40960 ctx.

**Trap if you try to match Ollama's `OLLAMA_KV_CACHE_TYPE=q8_0` on mlx-lm.server:** the server binary doesn't expose `--kv-bits`; that flag only exists on `mlx_lm.generate` CLI and the library API. And the library API itself doesn't do automatic prefix-matching — in our test, calling `stream_generate` with a shared `prompt_cache` object across 8 turns showed linear TTFT growth (452ms → 1320ms), because the library requires explicit cache-trim logic the server handles for you. So "mlx-lm + FA + Q8 KV + prompt cache" is not a one-flag combination today — it needs either a mlx-lm.server patch (~1 day, upstream-able) or a custom serving wrapper (~1 week). With defaults (no Q8 KV), mlx-lm.server still stays within 30% of Ollama's llama.cpp+FA+Q8KV perf. Worth doing for the 3-model-cap bypass, not for speed.

**Update (same day, hackathon patch landed):** Patched `mlx_lm/server.py` (~30 lines) to expose `--kv-bits` / `--kv-group-size` / `--quantized-kv-start` and forward them to `stream_generate`. With `--kv-bits 8` (matching `OLLAMA_KV_CACHE_TYPE=q8_0`), MLX's server median TTFT dropped from 422ms → **320ms**, essentially tied with Ollama's 306ms. The 25-turn benchmark shows both staying flat across 50-message conversations; max latency: MLX+Q8 539ms vs Ollama 509ms. Within measurement noise. KV quantization was the entire gap. Flash attention is already automatic in MLX's Metal kernels, no toggle needed. Patch saved at `docs/experiments/mlx-lm-server-kv-bits.patch`, full writeup + raw data at `docs/experiments/mlx-lm-q8kv-benchmark.md`. With this patch, MLX becomes a legitimate alternative backend for ollama-herd — not for speed (tied), but for architectural properties Ollama doesn't have on this hardware: no 3-model cap, reliable env var semantics, independent-process isolation per model.

**Upstream contribution lesson:** before writing a PR, grep existing open PRs for the same change. When we went to submit the patch upstream to `ml-explore/mlx-lm`, we found two open PRs already doing exactly this — [#934](https://github.com/ml-explore/mlx-lm/pull/934) (Feb 2026, approved by a contributor, sitting stale) and [#1073](https://github.com/ml-explore/mlx-lm/pull/1073) (Mar 2026, more complete — handles the `BatchQuantizedKVCache` NYI edge case). The right move wasn't a third PR; it was [commenting on #1073 with our independent benchmark data](https://github.com/ml-explore/mlx-lm/pull/1073#issuecomment-4299866597) to add merge-pressure signal. One-minute action, much higher leverage than a duplicate PR.

**Corollary: read all the competing implementations before shipping your own.** Once we'd decided not to open a duplicate PR, we diffed the two upstream PRs against our local patch to see what we missed. Two real safeguards came back: (a) PR #934's `choices=[4, 8]` argparse constraint prevents silent runtime failures from invalid `--kv-bits` values, and (b) PR #1073's `_is_batchable` guard prevents a crash when `--decode-concurrency > 1 --kv-bits N` is combined (because `BatchQuantizedKVCache` doesn't exist yet). Our 25-turn benchmark was sequential so we never hit the batching bug — but we would have shipped it to anyone running concurrent decoding. The differences between competing PRs are where the subtle correctness concerns live; that's the part worth reading carefully. In general, "write my version first, then look at others" loses every time to "look at others first, then write mine informed by what they got right."

---

## 2026-04-22: Ollama 3-model cap on macOS is hardcoded, not env-configurable

**Evidence:** On Ollama 0.20.4 / M3 Ultra 512GB, attempted to raise the concurrent-model cap via every standard path — `launchctl setenv OLLAMA_MAX_LOADED_MODELS 10`, plist `EnvironmentVariables`, `~/.zshrc` export, direct command-line env prefix, full kill + clean relaunch. In every case the process env reported `-1` (not what we set) and the cap remained at 3 models. Loaded 4 distinct-weight-blob models to rule out shared-blob conflict — the 4th evicted LRU even with 358 GB RAM available. Dashboard confirmed 292 GB used / 512 GB total, so memory was never the constraint. Root cause traced to Ollama source: `MaxRunners = Uint("OLLAMA_MAX_LOADED_MODELS", 0)` — `Uint` is unsigned, `-1` fails parse and falls through to default 0 (= `defaultModelsPerGPU = 3`). But setting positive integers didn't raise the cap either. Related upstream: `ollama/ollama#7041`, `#4855`, `#5722`, `#14953`.

**Insight:** Don't trust `OLLAMA_MAX_LOADED_MODELS` as a configurable knob on macOS. The effective cap must be inferred from observed behavior, not read from env. For ollama-herd: when `FLEET_ANTHROPIC_MODEL_MAP` references >3 distinct models on a single node, some will be evicted silently, and the router's VRAM-fallback logic will send Claude Code's tool-heavy requests to weaker models that can't emit `tool_calls` blocks. The user-visible symptom is "Claude Code started returning plain text instead of using tools." The only reliable detection today is the `x-fleet-fallback` response header or `original_model != model` in the trace DB. Workarounds: (1) limit map to ≤3 distinct models per node, (2) run a second Ollama daemon on another port (each gets its own 3-slot budget), (3) use `mlx-lm.server` directly for specific models, (4) wait for upstream fix. Also: Ollama env var semantics differ per variable — `OLLAMA_KEEP_ALIVE=-1` IS valid ("keep forever") while `OLLAMA_MAX_LOADED_MODELS=-1` is silently invalid. Don't assume `-1` means "unlimited" across Ollama envs. See `docs/issues.md` and `docs/plans/hot-fleet-health-checks.md`.

---

*Add new observations above this line. Date them. Link evidence. Extract the transferable insight.*

---

## 2026-04-23 — `uv tool install mlx-lm` silently wipes the `--kv-bits` patch

**Evidence**: During an operational fix on this machine, `mlx-lm` was reinstalled (via `uv tool install mlx-lm` pulling the latest 0.31.3). The node supervisor immediately started failing with:

```
mlx_lm.server: error: unrecognized arguments: --kv-bits 8 --kv-group-size 64
```

Supervisor logged "mlx_lm.server failed to become healthy within 120s" and gave up. The Qwen3-Coder-480B stopped running despite weights still being on disk and `FLEET_NODE_MLX_AUTO_START=true` set. Root cause: upstream `mlx_lm.server` doesn't expose KV-quantization flags — we depend on a local patch (`docs/experiments/mlx-lm-server-kv-bits.patch`). Any reinstall/upgrade overwrites the patched `server.py`.

**Insight**: The patch is a brittle external dependency. We've made the regression **loud** (supervisor errors are ERROR-level in the JSONL log) but not **prevented**. Fix shipped alongside this observation:

- `scripts/setup-mlx.sh` — idempotent installer that pins `mlx-lm==0.31.3`, applies all three patch hunks via Python (more robust than `patch -p1` against this patch file's formatting), and verifies `--kv-bits` is exposed after. Must be re-run after any `uv tool upgrade mlx-lm`.
- `docs/guides/mlx-setup.md` — canonical setup reference with env block + troubleshooting for this exact failure mode.
- CLAUDE.md updated with explicit "re-run after upgrade" warning.

Until upstream lands [PR #1073](https://github.com/ml-explore/mlx-lm/pull/1073) or equivalent, this stays as operational toil. A future improvement would be a startup-time check in `mlx_supervisor` that probes `mlx_lm.server --help` for `--kv-bits` before launching; if missing, log a fatal hint pointing at `./scripts/setup-mlx.sh` and skip auto-start rather than timing out at 120s.

---

## 2026-05-16 — "Longer timeout + retry" doesn't fix structural contention

**Evidence**: After shipping the 2026-05-15 trace_store fixes (busy_timeout 5s → 30s, retry-on-locked with exponential backoff, `wal_autocheckpoint=100`, new health check) and verifying the post-restart 30-minute soak was clean, the local fleet ran fine for ~11 hours.  Then between 06:48 → 19:00 UTC on 2026-05-16, **~4,470 background `record_trace` tasks failed with `database is locked` again** — same error message, same logger, same code path.  The new health check fired exactly as designed (WARNING, 38 failures in last 5 min), so this time we saw it inside an hour instead of four days.  But seeing it doesn't fix it.

Failure pattern was identical to the original incident, just lower amplitude:

| Metric | Original (2026-05-10) | Round 1 fix (2026-05-16) |
|---|---|---|
| Errors/day | ~9,650 | ~9,000 (peak in single hour: 440) |
| WAL peak | 2.5 GB over 4.5 days | 103 MB over 12 hours |
| Visibility | None (4 days hidden) | Health check WARNING within minutes |
| Symptom | Dashboard `reqs_24h=0` for days | Dashboard `reqs_24h` stuck at yesterday's count |

The retry layer + 30s busy_timeout was absorbing roughly two-thirds of the contention, but every transient stall longer than ~90s (busy_timeout × retry budget) still leaked through as a permanent failure.  The WAL was growing, just more slowly.

**Root cause analysis showed the contention was structural, not transient.** `TraceStore` opened a single `aiosqlite.Connection` shared between `record_trace` (write) and every dashboard analytics method (`get_recent_traces`, `get_overall_stats_24h`, etc.).  Two consequences:

1. aiosqlite serializes operations per-connection through a single background thread.  A 200ms dashboard query blocked all queued writes on that connection for 200ms.
2. Even with WAL mode (where readers don't *block* writers in the usual sense), the reader's transaction held a snapshot point — the checkpointer could only advance to the oldest reader's snapshot.  With dashboard polling every 15-30s across multiple endpoints, snapshots were continuously open, and checkpoints never caught up.

The first round of fixes treated symptoms — "wait longer for the lock," "retry the locked write," "shrink the autocheckpoint threshold."  All useful, none addressed the actual mechanism: a single connection being shared between two access patterns that should never have been sharing.

**The structural fix** (round 2, same day):

- Open `_db` and `_read_db` as separate `aiosqlite.Connection` instances per store.  Route every analytics/scoring read through `_read_db`; keep writes on `_db`.  `_read_db` gets `PRAGMA query_only=1` as defense-in-depth.  Two connections = two threads = no serialization between read and write, and independent snapshots that don't pin each other's WAL view.
- Add a periodic `PRAGMA wal_checkpoint(PASSIVE)` task in `app.py`'s lifespan, firing every 10s on each store's writer.  Wall-clock-triggered rather than volume-triggered, so it fires in the gaps between dashboard read snapshots regardless of write volume.

Verified the same day under live load: a 30-concurrent-chat + 120-dashboard-poll burst held the WAL at 410 KB peak vs 103 MB on the same workload before the change.  Health check stayed silent.

**Insight**: When a fix that hardens the safety net ("wait longer, retry more") reduces incident amplitude without eliminating it, the contention is structural — you're sharing something you shouldn't be sharing.  The fix isn't a bigger hammer, it's separating the shared thing.

This generalizes: a "wait + retry" pattern is the right tool for transient stochastic contention (network hiccups, brief lock collisions between independent writers).  It's the wrong tool for sustained structural contention (the same two access patterns competing for the same resource on every request).  When the metrics show your retry budget being exhausted at a steady rate rather than only on spikes, the access pattern is broken, not the load.

Plan: `docs/plans/trace-store-read-connection-and-checkpoint.md`.  Note in the plan that Part B (split `trace_store` onto its own `traces.db`) was intentionally deferred — the C+A combination addresses the actual mechanism, and shipping with smaller scope + real verification beats shipping a bigger change on speculation.  If a future workload shows the failure mode return despite C+A, B is the next step.

---

## 2026-05-15 — A wrong grep pattern hid a 4-day production incident from every soak check

**Evidence**: A "spotless 44h soak" report on Apr 29 said the local fleet had 0 ERROR and 0 WARNING in `herd.jsonl` since the latest restart.  Same conclusion at the day-after check (also Apr 29) and the week-after check (May 4) — all reported the fleet as clean.  On May 15, while doing a routine log review, parsing the file with Python instead of grep revealed: **39,792 ERROR lines on May 10 alone**, and 1,196 WARNING.  Spotted because the May 10 log file was 131 MB while every other day's file was ~6 MB — a 22× outlier I'd somehow not noticed before because I was only looking at error counts, not file sizes.

The root cause of the false-clean reports: the JSONL formatter writes `{"ts": "...", "level": "ERROR", ...}` — JSON with a default space after each colon.  Every soak check used `grep -c '"level":"ERROR"' herd.jsonl` (no space after the colon), which matches zero lines.  The same grep ran across ~14 days of rotated logs and dutifully returned 0/0 for every single file, producing perfectly defensible-looking "no errors" reports while the actual incident accumulated underneath.

The actual incident, once visible: starting 2026-05-10 14:21 PDT, **a long-running read transaction prevented SQLite WAL checkpoint** on `latency.db`.  The WAL grew to 2.5 GB over the next ~4.5 days while `record_trace` background tasks failed with `database is locked` after the 5-second `busy_timeout` expired — roughly 9,000 trace-record failures per day.  Requests themselves still succeeded end-to-end (`record_trace` is fire-and-forget; an exception only fails the trace, not the response), but observability quietly evaporated: the dashboard's `reqs_24h` showed 0 because it queries the same DB that wasn't getting writes, which I'd been reading as "fleet is idle, no traffic to soak" rather than the true reading "router is serving but its observability layer is broken."

Adjacent fact pattern hiding in the same blob: at UTC midnight on May 10/11, the `TimedRotatingFileHandler` in `herd-node` renamed `herd.jsonl` → `herd.jsonl.2026-05-10`, but the *router's* handler (a separate `TimedRotatingFileHandler` in a separate process writing to the same file) still had a file descriptor pointing at the renamed inode and happily wrote to it for the next five days.  That's how one rotated file ended up 131 MB while same-week peers stayed at the normal ~6 MB.  Two-process daily rotation against a single log file is a well-known footgun in `logging.handlers` and we walked straight into it.

**Insight**: Two distinct kinds of lesson here, and both are reusable.

The technical lesson: any observability layer that runs *in band* with the thing being observed will go dark in exactly the failure mode where observability matters most.  `record_trace` writes to the same SQLite file that `LatencyStore` writes to, with separate connections in the same process — they share WAL contention.  Whenever the WAL can't checkpoint (because a reader holds an old snapshot), writers stall, and the *first* thing to stall is the layer that's supposed to tell you something's wrong.  The fixes are layered: (1) longer `busy_timeout` (5s → 30s) absorbs short contention without dropping traces; (2) retry-on-locked with exponential backoff in `record_trace` covers longer stalls without the caller knowing; (3) `wal_autocheckpoint=100` bounds WAL growth so a slow reader can't *cause* the contention; and (4) a new `trace_store_write_failures` health check makes the previously-invisible failure mode dashboard-visible.  All four matter — none of them on their own would have caught the May 10 scenario, because every one of them was the safety net for a layer below it.

The process lesson — and this is the one I owe the user a real apology for: **never trust a count without validating the pattern that produced it.**  Four separate soak reports across two weeks (44h, day-after, week-after, "how's it going") all confidently asserted "0 errors" because a single bad grep returned 0/0 consistently.  The grep was wrong on day one and stayed wrong for fourteen days; once the wrong pattern was in my muscle memory it kept being reused.  The CLAUDE.md gotcha added in this commit pins down the correct pattern (`'"level": "ERROR"'` with the space), but the deeper rule is to **validate any clean-looking count with at least one other tool** — `wc -l` per file, file-size sanity check, a Python JSON parse, an explicit known-bad-line test — before reporting it.  Cheap counters across many files that all return the same uniform number are a smell, not a comfort.  Generalizable beyond this incident: when an automated check reports a uniformly clean result across many independent inputs over a long timeframe, the most likely explanation is that the check is broken, not that everything is fine.

Filed: `trace_store_write_failures` health check, retry-on-locked in `record_trace`, busy_timeout bump, per-process log files, and a CLAUDE.md "Gotchas" entry warning future scanners to use the right grep pattern.  All shipped in 0.6.2.

---

## 2026-04-27 — "Blocked on upstream" is architecture-specific, not version-specific

**Evidence**: `docs/issues/mlx-speculative-decoding-blocked.md` had been marked "blocked on mlx-lm#1081" for three days, with a reproduction matrix claiming `--draft-model` failed with `ValueError: Speculative decoding requires a trimmable prompt cache (got {'ArraysCache'})` on every flag combination we'd tried. Re-tested today on the **same pinned mlx-lm 0.31.3 we'd been on the whole time** — no version bump, no patch, no env change. Spawned a one-off `mlx_lm.server` on port 11442 with `--model mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit --draft-model mlx-community/Qwen3-1.7B-4bit --num-draft-tokens 4`. It worked: HTTP 200, ~94 tok/s on M3 Ultra, no `ArraysCache` error. Then tried the same flags against `Qwen3-Coder-Next-4bit` — failed exactly as the matrix said.

The original matrix had been built by testing on Qwen3-Coder-Next first, seeing `ArraysCache`, and concluding "every MoE on mlx-lm 0.31.3 produces ArraysCache." That was the wrong generalization. Qwen3-Next (the architecture, not just the model) is a hybrid attention design with Mamba/SSM-style linear-attn layers. mlx-lm represents that state with `ArraysCache`, which is **correctly** non-trimmable — you can't trim what isn't a sliding KV. Standard transformer MoEs (like 30B-A3B-Instruct, despite both being "Qwen3 family") use full attention, build a proper `KVCache`, and spec decoding rolls back rejections fine. The bug everyone had been calling "ArraysCache.is_trimmable() returns True but trim() doesn't exist" is misnamed: `is_trimmable()` returning False is the correct invariant; the real gap is that mlx-lm's spec-decode path requires rollback support that linear-attn caches don't and probably can't provide.

**Insight**: When something's "blocked on upstream," re-test on the actual hot path before assuming the block is total. Two failure modes look identical from the outside: "the bug applies to everything in this family" vs "the bug applies to one architecture in this family." The first one means wait. The second one means deploy on the subset that works while you wait for the rest. Three days of "no spec decoding" turned into "spec decoding live on the dedicated context compactor (which is where every Claude Code summarization pass lands)" because I tested the second-most-likely model after the first failed, instead of marking the family broken and moving on. Architecture matters more than version in MLX failure mode taxonomy — the same wheel can have completely different behavior on two models that differ in attention design but share a tokenizer family. Generalization: when blocked on a library, vary the inputs (model architecture, dtype, cache type, batch size) before assuming the block is total. Filed update to the issue doc replacing the "always fails" matrix with a per-architecture table; marked the issue 🟡 PARTIALLY UNBLOCKED rather than ✅ FIXED to reflect what's actually true. Shipped as the headline `Added` entry in 0.6.1.

---

## 2026-04-27 — Orphan mlx_lm.server processes survive their parent's death and pretend the supervisor is broken

**Evidence**: Audited the local fleet after 17 hours of "stable" operation post the quarantine guard ship. The supervisor logged 204 `mlx_lm.server(port=N) exited unexpectedly (rc=1); QUARANTINED — restarting in 600s` warnings, one every 10 minutes per port for 17 hours straight. Looked like the upstream mlx-lm bug had recurred and quarantine was steadily containing it. Drilled in:

- The mlx-server log on port 11440 had **zero crashes** in 17 hours — only `GET /v1/models 200` health-check responses.
- `ps aux | grep mlx_lm.server` showed PIDs 91773 (port 11440) and 91778 (port 11441) **both alive 17 hours, parent PID = 1 (launchd)**.
- `lsof -i :11440 -i :11441` confirmed those orphan processes were holding the ports.
- Yet the supervisor's herd.jsonl had 668 "restarted successfully" log lines — meaning it WAS spawning new processes successfully (they got past the initial health check).

The reconciliation: my supervisor uses `subprocess.Popen(start_new_session=True)`, which `setsid()`s in the child. When the child's parent (herd-node) dies, the child stays alive and gets reparented to launchd — it does NOT receive SIGHUP. Earlier in the previous session, I'd run `pkill -9 -f "bin/herd-node"` to restart the node without touching mlx_lm.server. The original mlx_lm.server children were orphaned. The new herd-node started its own supervisor, which spawned its own mlx_lm.server processes — but those failed to bind because the orphans held the ports, exited rc=1 in ~2 seconds, and the supervisor's quarantine logic kicked in. **For 17 hours, our supervisor was crash-looping against itself while the orphan it didn't know about did the actual serving.**

The dashboard showed `mlx_server_quarantined` (CRITICAL), the supervisor's view said "broken," and reality said "fine, just not under our supervision." 3 chat completions completed successfully during the window — all served by the orphans, never by our supervisor's failed spawns. The "successful restart" log lines were the orphan returning 200 on /v1/models during the brief health-check window before the doomed bind attempt.

**Insight**: `start_new_session=True` is correct for "child should survive a transient parent restart" but creates a recovery footgun for "parent restart that should also wipe children." A supervisor that owns a port-bound subprocess **must check for orphans on its port before spawning** — both because it can't bind otherwise AND because the orphan's behavior diverges from what the supervisor thinks is happening. Implemented `find_orphan_mlx_pids_on_port` (psutil-based, identity-strict — only kills processes whose cmdline mentions `mlx_lm.server` AND whose net_connections show binding to our port; an unrelated process on the same port is left alone). `MlxSupervisor.start()` now SIGKILLs those orphans before its own `Popen` and logs a loud WARNING explaining what was found.

Generalizable beyond this incident: any "supervisor manages a subprocess that binds a known port" pattern needs the orphan-check at spawn time, not just trust in the subprocess module's reaping. The contract `Popen` advertises ("when this object goes away, so does the child") is a lie under `start_new_session=True`. Document the limitation if you use it; better, scan for orphans at startup so a botched previous teardown can't silently break the next session.

Also: the operator restart recipe in `CLAUDE.md` was the tertiary cause — `pkill -f "bin/herd"` doesn't catch `mlx_lm.server`. Updated to `pkill -9 -f "bin/herd|mlx_lm.server"` so the manual path doesn't reproduce the same trap. Both fixes shipped together — the supervisor self-heals if a future operator forgets the right pkill, and the right pkill is now in the docs anyway.

---

## 2026-04-26 — A crashing supervisor with no upper bound is its own outage

**Evidence**: Local fleet ran the multi-MLX setup for 28 hours uninterrupted. Around 17:00 PDT on 2026-04-26 something — most likely a Claude Code session resuming with a 100K+ token prompt — pushed `mlx_lm.server v0.31.3` into a state where every chat-completion request crashed the process with `RuntimeError: cannot schedule new futures after interpreter shutdown` from inside `huggingface_hub.snapshot_download`'s `thread_map`. The supervisor's `_monitor` task did exactly what it was designed to do — restart the process after each crash with exponential backoff up to 60 s — and proceeded to do that **420 times over 2.5 hours** before I noticed. Each cycle:

- Spawned a fresh `mlx_lm.server` (~3-5 GB RAM allocation across the 42 GB model + tokenizer + cache structures)
- Loaded the model successfully (visible in `mlx-server-11440.log` as a few seconds of startup)
- Accepted exactly one HTTP POST `/v1/chat/completions` (logged as 200 in mlx-lm's access log)
- Crashed during `_generate → load_default → snapshot_download → thread_map → ThreadPoolExecutor.submit` with the threadpool shutdown error
- Was restarted by the supervisor 60 s later
- Repeat

Zero successful traces in the trace DB during the entire window — every request that came in saw the process die before its response stream completed, so the router's wall-clock timeout fired and the trace was never finalized as completed-or-failed. The dashboard kept showing "MLX server healthy" because the supervisor's `poll_health` saw GET `/v1/models` returning 200 between crashes — and it was, because there's a brief window after each restart where the server is alive but no chat-completion has been attempted yet.

**Insight**: A supervisor that never gives up on restarting is correct for transient failures and catastrophic for persistent upstream bugs. The same code that makes "transient crash → automatic recovery" graceful makes "persistent code path that crashes on every request → 2.5 hours of wasted CPU and log noise." The fix is a quarantine guard: track crash timestamps in a rolling window; if more than `_QUARANTINE_FAILURE_COUNT` happen within `_QUARANTINE_WINDOW_S`, switch to a much slower restart cadence (10 min) and emit a CRITICAL health-check recommendation. Quarantine clears automatically when a restart stays up for the full window — so genuinely transient bursts still recover automatically; only persistent failures get throttled. This is now in `mlx_supervisor.py::_record_crash_and_check_quarantine`. The dashboard surfaces it via the new `mlx_server_quarantined` health check.

Generalizable: any auto-restart loop needs a quarantine state. "Restart on failure" is not a complete strategy without a "stop trying so hard" partner. A health check that says "yeah we know this is broken, we're not going to keep slamming it" is more useful than continuing to flap with no signal that the operator should intervene. Underlying mlx-lm bug filed upstream as [ml-explore/mlx-lm#1208](https://github.com/ml-explore/mlx-lm/issues/1208) — local copy of the issue body in `docs/upstream-issues/mlx-lm-load-default-crashloop.md`.

---

## 2026-04-25 — Profile before optimizing: the cost was where I least expected it

**Evidence**: User asked whether dashboard polling needed caching to reduce model-perf impact. My first instinct said yes for `_detect_image_models()` and `_detect_transcription_models()` — they ran every 5s on the heartbeat and "felt" like binary-scanning could be slow. Profiled the static binary detection: **0.03 ms**. Already fast, would have been wasted effort to cache. Re-profiled with the static-vs-live parts split: the actual 16-17ms cost was `psutil.process_iter()` scanning ~500 processes for `mflux`/`diffusionkit`/`qwen3-asr` names (the live "currently generating?" check), NOT the binary detection.

Even bigger: `/dashboard/api/health` clocked **450 ms per call**. At the dashboard's 15s poll cadence, that's ~3% continuous CPU per active dashboard tab. Most of it is trace DB aggregation over 24h windows for the 18 health checks. This was nowhere on my radar before profiling because the endpoint "doesn't feel expensive" — it's just JSON.

End result: cached three things at 30s TTL, saving ~370 ms/min of agent CPU and ~1.4 sec/min of router CPU per active dashboard tab. The thing I would have cached on instinct (binary detection) wouldn't have helped. The thing I never would have looked at (the health endpoint) was the biggest win by 25×.

**Insight**: "feels slow" is a useless heuristic; "measurable" is the only one that pays. Two operating rules captured by this experience:

1. **Always split a function before benchmarking it.** The 16ms `_detect_image_models()` cost was mis-attributed for ~30 minutes because I profiled the function as a whole. As soon as I split static-vs-live, the answer was obvious. If a hot function does multiple things, time each one separately even if they look like they belong together — your hypothesis about which part is slow is going to be wrong about half the time.
2. **Profile endpoints by request, not just by call.** Anything the dashboard polls at a fixed interval becomes a continuous load proportional to `(per-call cost / poll interval)`. A 450ms endpoint at 15s polling is 3% CPU; the same endpoint at 60s polling is 0.75%. Either the endpoint OR the polling cadence is a knob — both are valid optimizations and both should be considered before assuming the implementation needs caching.

Generalizable beyond this incident: the dashboard polling cadence (15s for `/dashboard/api/health`) interacts multiplicatively with cache TTL choice. A 15s TTL with a 15s polling interval gives effectively 0% hit rate due to timing alignment — was actually the user's first instinct ("cache for 15 seconds") and would have been a no-op savings. 30s TTL gives a guaranteed 50% hit rate. Caching configuration must be calibrated against the consumer's polling rhythm or it's purely cosmetic. See `_HEALTH_CACHE_TTL_S` in `dashboard.py` and `_ttl_cache` in `collector.py` for how these chose their values.

---

## 2026-04-25 — A bumped Homebrew tap is *described*, not *tested*

**Evidence**: 0.6.0 shipped to PyPI + Homebrew on 2026-04-24. The Homebrew tap had been live for three releases (0.5.0 → 0.5.1 → 0.5.2 → 0.6.0), each release bumped via `url` + `sha256` edits to `Formula/ollama-herd.rb`. 24 hours after 0.6.0 went live, ran the *first ever* end-to-end install: `brew install ollama-herd` failed at the first Rust-extension dep (`pydantic-core`) with `error: can't find Rust compiler`. Inspection showed the same failure mode would have occurred in 0.5.x — neither the maintainer nor any user had ever actually executed the install path that the marketing site advertised.

Two bugs were lurking in the formula that no version-bump workflow would have caught:

1. **Missing `depends_on "rust" => :build`.** Homebrew runs `pip install --no-binary :all:` for source-build reproducibility. `pydantic-core`, `cryptography`, and `tiktoken` are Rust-extension Python packages — they need `maturin` to build, which itself needs Rust. Without a Rust toolchain available at build time, every install fails before producing a working venv.

2. **Six `pyproject.toml` deps with no matching `resource` block** (`cryptography`, `cffi`, `pycparser`, `tiktoken`, `regex`, `websockets`). Homebrew's `virtualenv_install_with_resources` doesn't transparently pull missing deps from PyPI — they have to be declared as resources or the install errors out. The formula listed pure-Python deps but skipped the Rust-extension chain entirely, presumably because someone generated the resource list when those deps were not yet in `pyproject.toml`.

There was also a latent third bug: pydantic-core was pinned to 2.45.0 while the formula's pydantic was 2.12.5, which requires `pydantic-core==2.41.5` exactly. Pydantic raises `SystemError` at import time when the versions disagree. So even if the Rust + missing-resources problems were fixed, the install would have produced a broken venv that crashes on first import.

**Insight**: A formula update workflow that touches only `url` + `sha256` carries no signal about whether the install actually works. The maintainer's confidence in the tap was a complete artifact of "the file looks plausible." The fix is procedural: **the release checklist now includes a non-negotiable step that runs `brew uninstall && brew untap && brew tap && brew install ollama-herd` against a fresh-clone of the published formula, plus an import-sanity check inside the produced venv.** Documented in `CLAUDE.md` → "Release checklist" step 13 and as a Gotcha entry. Generalizable principle: any distribution surface that touches transitive dependency resolution (Homebrew formulae, Conda recipes, Docker base-image Pythons, AUR PKGBUILDs) needs to be installed end-to-end on a clean environment as a release gate, not just version-bumped. "Bumped successfully" and "installs successfully" are independent claims; treating them as the same thing is how you get tap-shaped silence in support channels for months.

Bonus operational note: PyPI exposes no uninstall metric, and neither does Homebrew. The closest signals available for catching a botched release are (1) abrupt download dropoff vs the prior baseline and (2) GitHub issue volume. Both are soft and lagging — they will not catch a "the install just doesn't work" problem until someone files an issue, which most users won't bother to do (they'll just leave). The end-to-end install test is the *only* reliable signal.

---

## 2026-04-24 — Long Claude Code sessions on Next-4bit cluster at ~240s; `FLEET_MLX_WALL_CLOCK_TIMEOUT_S=300` is right at the edge

**Evidence**: Post-deploy traffic sample on `mlx:mlx-community/Qwen3-Coder-Next-4bit` with a 2167-message Claude Code CLI session, after Layer 1 clearing reduced the prompt from 103K → 62K tokens:

| Request | Status | Latency |
|---------|--------|---------|
| 11:07:12 | ✅ | 240s |
| 11:11:14 | ✅ | 241s |
| 11:15:16 | ✅ | 242s |
| 11:20:30 | ❌ | 300.5s (timeout) |

Four consecutive turns on the same session cluster within a 2-second band (240-242s), then one edge case fell 0.5s past the 300.0s `FLEET_MLX_WALL_CLOCK_TIMEOUT_S` and got killed. The 30B compactor on port 11441 was not concurrently active — this is pure single-model-long-context generation time, not multi-MLX contention.

**Insight**: On 80B-class MoE models serving long tool-heavy sessions, per-turn latency is remarkably consistent (~1-2% stddev over consecutive turns) because the dominant cost is prefill + KV cache evaluation, both of which scale deterministically with effective token count. **When a workload's p95 latency is ≥80% of the wall-clock budget, the timeout becomes a coin flip** — any momentary slowdown (OS scheduling jitter, memory-bandwidth contention from another process, a KV cache eviction that forces a recomputation) pushes a turn over the edge.

Rule of thumb: set `FLEET_MLX_WALL_CLOCK_TIMEOUT_S` to **at least 2×** your observed p95 turn latency for the worst-case legitimate workload. For our Studio+Next-4bit+2K-message-session pattern that means 600s, not 300s. The default stays 300s for small fleets and short sessions; operators running prolonged agentic workflows should bump it.

Transferable principle beyond MLX: any timeout set to the p95 of observed latency will fire on every adverse-tail request. Set timeouts to catch wedged behavior (orders of magnitude above p95), not to bound best-case behavior.

---

## 2026-04-24 — Dedicated compactor MLX server beats shared Ollama curator on a 3-model-capped host

**Evidence**: Before this, context compaction defaulted to `gpt-oss:120b`
via Ollama.  On a macOS host capped at 3 concurrent Ollama models, that
curator permanently occupied one of the three slots — which in practice
meant that opening a terminal and running `ollama run gemma3:27b` could
silently evict the mapped Claude Code MLX fallback.  The `x-fleet-fallback`
signal caught some of these, but the steady-state pressure was real: every
compaction invocation competed for the same slots the main coding model
depended on, and Ollama's LRU eviction gave us no say in what got dropped.

After shipping multi-MLX-server support, we moved the compactor to a
dedicated `mlx_lm.server` subprocess on port 11441 running
`mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit` (≈16 GB, 80B MoE w/
3B active) alongside the main `Qwen3-Coder-Next-4bit` on 11440 (≈42 GB).
Both stay hot continuously.  Compaction now has its own process, its own
prompt cache, its own admission control — and zero pressure on the Ollama
3-slot budget.

**Insight**: the "compactor uses shared Ollama" design made sense when
MLX was single-process-per-node — a dedicated MLX curator would have
forced destructive A/B swaps.  Once multi-MLX was viable, moving the
compactor there resolved three adjacent problems at once:
  1. Ollama eviction no longer threatens the MLX fallback chain.
  2. The compactor's prompt cache persists across invocations (MLX's
     process keeps it warm; Ollama's doesn't, by default).
  3. The main coding model's process never blocks on compactor work —
     they're now fully independent slots.

Generalizable principle: when a background workload (compaction,
embedding, classification) doesn't need the full quality of the main
model, give it its own dedicated process.  The RAM cost is a one-time
static allocation; the slot-contention avoidance compounds over every
turn.  On our 512 GB Mac Studio, 16 GB for a dedicated compactor buys
freedom from Ollama's 3-model cap indefinitely.

---

## 2026-04-24 — Model swaps drift `launchctl`/`~/.zshrc` out of sync, supervisor loads the wrong model silently

**Evidence**: Restarted fleet after shipping P1–P4 Claude Code enhancements. `~/.fleet-manager/env` correctly had `FLEET_NODE_MLX_AUTO_START_MODEL=mlx-community/Qwen3-Coder-Next-4bit` (matches the 2026-04-23 swap away from the 480B). Supervisor logs showed `mlx_lm.server exited unexpectedly (rc=1); restarting in 1.0s` in a tight loop — exponential backoff climbing through 1s/2s/4s/8s/16s/32s. Root cause: both `launchctl getenv FLEET_NODE_MLX_AUTO_START_MODEL` AND `~/.zshrc` still exported the old 480B model. Shell env + launchctl env both win over the env file (`env_file.py:load_env_file()` only sets keys *not already in env*), so the supervisor got the stale 480B string, tried to bind port 11440, collided with a leftover `mlx_lm.server` process from a prior session, exited with rc=1, restart loop.

**Insight**: The 2026-04-02 launchctl observation captured "launchctl setenv is a lie" — this is its sibling failure mode one year later. Whenever a model name, env var, or config value lives in *three* places (`~/.fleet-manager/env`, `~/.zshrc`, `launchctl setenv`), any partial update creates a silent divergence where the supervisor loads a model the operator thought they deprecated. Symptom was *not* "MLX won't start" but "MLX is crash-looping" — the supervisor correctly reported the failure, but the root cause was two directories away from the logs. Defense: when doing a model swap, a single command pattern must update all three locations atomically. A future hardening would be a `scripts/set-mlx-model.sh <model>` helper that writes to the env file, updates `launchctl setenv`, rewrites the `~/.zshrc` export line, and prints a diff — one-shot, no partial states. Also: the supervisor should log the *actual* model name it's launching on every spawn (currently it logs the intended `self.model` but not what ended up on the command line after all env resolution), so operators can catch mismatches from the first log line.

## 2026-06-01 — Embed ReadTimeout storm: software queue starvation, not hardware pressure

**Evidence**: 202 `Embed failed on bb: ReadTimeout` errors in `herd.jsonl` between 00:00–01:33 UTC. Machine metrics at the time: 14% CPU utilization, 221 GB used of 512 GB RAM. Zero hardware pressure. All errors were `nomic-embed-text` via Ollama. The storm stopped when the machine was shut down.

**Root cause**: `OLLAMA_NUM_PARALLEL=2` means Ollama processes at most 2 concurrent inference requests. With `gpt-oss:120b` (71 GB) and `gemma3:27b` (42 GB) both loaded and receiving traffic, both slots were occupied for long periods (120B model can take minutes per complex response). `nomic-embed-text` embed requests queued in Ollama's internal scheduler and eventually timed out on the client side — not from herd's 600s read timeout, but from the client's own patience limit.

**Silent failure dimension**: errors were invisible to the dashboard because the embed route in `ollama_compat.py` had no `record_trace()` calls. The `overall_error_rate_pct` in the health vitals showed 0% throughout. No alert fired. The incident sat undetected until a manual log scan with the correct grep pattern (`'"level": "ERROR"'` with the space that `JSONLFormatter` actually emits).

**Fixes shipped**:
1. **Trace recording**: all embed outcomes (success + failure) now write to the trace DB. `embed_error_rate` health check (WARNING ≥5/h, CRITICAL ≥25/h) surfaces storms within the hour.
2. **Retry on ReadTimeout**: embed route retries twice (1s + 3s backoff) before failing. Brief queue-full conditions clear in seconds.
3. **Native fastembed server** (port 11439): `nomic-embed-text` requests are intercepted before reaching Ollama entirely. fastembed uses ONNX Runtime on CPU — independent of Ollama's queue. The model (130 MB, int8) downloads automatically on first request; subsequent inference is ~4ms.
4. **OLLAMA_NUM_PARALLEL 2→4**: more slots reduce the probability that embed requests wait behind LLM inference if they ever do reach Ollama (e.g., for models not in the native registry).
5. **Health checks**: `text_embedding_ollama_bypass` (WARNING) fires when nomic-embed-text is in Ollama without a native server; `nomic_loaded_in_ollama` (INFO) fires when the native server is up but nomic is still occupying an Ollama slot.

**Insight**: "no failed requests" and "invisible failed requests" look identical on the dashboard. Software queue starvation is orthogonal to hardware utilization — a machine at 14% CPU with 291 GB free can still starve requests through application-layer concurrency limits. The grep pattern `'"level": "ERROR"'` (with space) is required; `'"level":"ERROR"'` (no space) matches zero lines in our JSONLFormatter output and produces a falsely clean result.

---

## 2026-07-11 — GitHub page looked abandoned for 3 months despite active PyPI publishing

**Evidence**: Routine adoption review found the GitHub releases page showing v0.5.2 (April 14, 2026) as the latest release. PyPI had 0.6.0, 0.6.1, 0.6.2, and 0.7.0 — all with full CHANGELOG entries, proper version bumps, and Homebrew tap updates. The gap was 13 weeks. GitHub traffic data confirmed the downstream effect: 17 total page views in the last 14 days, 14 unique visitors. No external forks, no external issues, no community discussion found on Reddit, HN, or similar venues. Any new visitor discovering the project on GitHub would see a repo that apparently hadn't shipped anything since April and has 3 fewer starred versions than PyPI.

**Root cause**: The release checklist covered every distribution surface (PyPI, Homebrew formula, local deploy verification) but never included `git tag` or `gh release create`. This wasn't caught for 13 weeks because all the quality gates were green — tests passed, PyPI accepted the build, Homebrew installed successfully — and none of those gates touch the GitHub releases page. The CLAUDE.md checklist is the only instruction set all agents (human and AI) follow when releasing; anything missing from the checklist simply doesn't happen.

**Fix**: Backfilled v0.6.0–v0.7.0 as GitHub releases (2026-07-11) with full CHANGELOG bodies as release notes. Added step 12 to the release checklist: `git tag -a vX.Y.Z HEAD`, `git push origin vX.Y.Z`, `gh release create` with notes extracted from CHANGELOG. The step is placed between PyPI verification and the Homebrew tap bump, with a note explaining why it matters for discoverability.

**Insight**: The GitHub releases page is the public face of the project's activity — it's what a prospective user, contributor, or integration partner sees when evaluating whether a project is alive. A project can be shipping high-quality work continuously while appearing completely dormant to the outside world if that work isn't surfaced through the release mechanism the platform provides. Checklist-driven release processes have a blind spot: they only enforce what's listed. Any distribution surface not represented by a numbered step will eventually fall behind when someone follows the checklist under time pressure. The fix is to represent every surface explicitly — not to rely on the releaser remembering.

---

## 2026-07-13 — Apple JACCL distributed MLX: asymmetric fleet (512GB + 128GB) has limited tensor-parallel benefit

**Evidence**: WWDC26 session 233 ("Explore distributed inference and training with MLX") + community benchmarks. Apple demonstrated 3× inference speedup on 4× M3 Ultra (512GB each) running Kimi K2.6 (1T param) via JACCL tensor parallelism. Setup: RDMA over Thunderbolt 5, macOS 26.2+, MLX 0.32.0, `MLX_METAL_FAST_SYNCH=1`.

**Key technical constraint**: Tensor parallelism splits model layers evenly across all nodes. The bottleneck is the **smallest node** — with 512GB + 128GB nodes, the effective tensor-parallel capacity is `2 × 128GB = 256GB`, smaller than the Mac Studio alone. Memory savings only come from pipeline parallelism (no inference speedup) or from adding a second identically-sized node.

**Fleet-specific takeaways**:
1. **Immediate value**: The Mac Studio alone already runs all current flagship models at Q4 (Kimi K2.6 ~500GB, Qwen3.5 ~214GB, etc.). The 128GB MacBook Pro adds asymmetric memory that tensor-parallelism can't efficiently use.
2. **EXO over LAN (pipeline)**: For loading models in the 512–640GB range that exceed Mac Studio capacity, EXO's pipeline parallelism over Ethernet works without Recovery mode or cables. The trade-off: zero inference speedup, just memory expansion.
3. **JACCL becomes compelling** with a second M3 Ultra (512+512=1TB): Kimi K2.6 INT8 (~1TB) runs at 28+ tok/s with tensor parallelism and 1 TB5 cable.
4. **RDMA setup gotcha**: enabling RDMA requires physical access (macOS Recovery, `rdma_ctl enable`). Cannot be done remotely. Must be done at each machine independently before the first cluster launch.
5. **`MLX_METAL_FAST_SYNCH=1` is mandatory**: without it, inference is 5–6× slower on JACCL clusters. Set in `mlx.launch` environment, not just the shell.

**Integration path with herd**: Transparent. Run `mlx_lm.server` behind `mlx.launch --hostfile cluster.json` and expose it on the normal port. The herd `MlxSupervisor` registers it as any other MLX server. Distributed cluster management is external to the herd.

**Insight**: Distributed ML inference speedup (vs memory pooling) requires symmetric node memory for tensor parallelism. Asymmetric pairs are better served by pipeline parallelism for memory expansion, or by EXO which handles asymmetry more naturally. The 3× WWDC number applies to 4× identical-capacity nodes — the real-world number for a 2-node asymmetric pair via tensor parallelism is closer to 1.5–1.8× on models small enough to fit the smaller node's shard.

Full research doc: `docs/research/apple-distributed-mlx-jaccl-2026.md`

---

## 2026-07-13 — MLX supervisor polled `http://0.0.0.0` for health when bind host was `0.0.0.0`

**Evidence**: While auditing the codebase ahead of the distributed-MLX work, found that `MlxSupervisor.base_url` was built as `f"http://{self.host}:{self.port}"` and used for *both* the `mlx_lm.server --host` bind flag and every local health poll / warmup request. `self.host` comes from `FLEET_NODE_MLX_BIND_HOST` — and `registry.resolve_mlx_url`'s own docstring instructs operators to set `FLEET_NODE_MLX_BIND_HOST=0.0.0.0` for multi-node MLX aggregation. So any multi-node deploy was polling `http://0.0.0.0:<port>/v1/models` for health. On macOS a client connect to `0.0.0.0` often falls through to loopback, so it "worked" by accident — but it's not a valid connect target and is unreliable/wrong across platforms. A latent bug hiding behind platform leniency, never surfaced because the local fleet historically bound loopback.

**Root cause**: One field (`self.host`) served two distinct roles — the address to *bind* (must be `0.0.0.0` for LAN/distributed) and the address to *dial for health* (must be a concrete loopback). They only coincide when binding loopback.

**Fix**: Added `MlxSupervisor.health_host` — returns `127.0.0.1` when `self.host` is a wildcard bind (`""`, `0.0.0.0`, `::`, `*`), else the concrete host. `base_url` now uses `health_host`; the `--host` flag still carries the real bind. Rank-0 is always local to the node, so loopback is always correct for polling. Startup log now shows `(bind 0.0.0.0, health-poll 127.0.0.1)` when they differ, so operators can see the distinction. Regression tests lock both the wildcard-fallback and concrete-host cases. Fixed as groundwork for `docs/plans/distributed-mlx-inference.md` (distributed mode *requires* a `0.0.0.0` bind, which would have made this bug mandatory).

**Insight**: When one variable encodes two roles that usually have the same value, the divergent case is a latent bug that waits for the configuration that splits them. "Bind address" and "health-probe address" look identical until you expose a service on the LAN. Grep for fields used in both a server's bind path and a client's connect path — they should almost always be separate. Adjacent cleanup shipped the same day: node MLX config consolidated to the single `FLEET_NODE_MLX_SERVERS` surface (legacy `mlx_auto_start_model` / poll-only `MlxClient` paths removed), and binary discovery unified into `common/binaries.py::which_extended` (was three near-duplicate copies across collector, image server, and the MLX supervisor).

---

## 2026-07-13 — MLX "crash burst" was an external kill, not model instability; restart path hardened against EADDRINUSE

**Evidence**: A 24h soak surfaced 5 `mlx_lm.server(port=11440) exited unexpectedly (rc=-9)` WARNINGs on the Qwen3-Coder-Next server. Initial read was "the known-finicky hybrid-attn model." Investigation disproved that:
- All 5 crashes clustered in a single 15-minute window (17:14–17:29), then 20h+ stable — a burst, not chronic.
- The model's own log showed the process was **idle** at every kill (0 chat completions in flight, only 5s health polls), with **no traceback, no OOM, no Metal error** — just a clean restart sequence each time.
- Heartbeat 30s before the first kill: `mem=187/512GB (normal)`, cpu 8% — ~325 GB free. No macOS jetsam events. Rules out memory pressure / OOM.
- The **other** MLX server (:11441, same box, same binary, larger model) had **zero** restarts in the window. Rules out a box-wide `pkill -f mlx_lm.server`, a redeploy, or a global jetsam sweep.
- The long-running supervisor logged "exited unexpectedly" (its monitor *detected* the exit), not an orphan-kill/terminate — so the supervisor didn't cause it.

**Conclusion**: an external, **targeted** `SIGKILL` of the idle port-11440 process (manual `kill -9` / `pkill -f Qwen3-Coder-Next` / a test harness / a model hot-swap) during a development day on the MLX code — not a production stability problem. The killer doesn't write to our logs, so it can't be named from them, but every *systemic* cause is excluded by evidence. Auto-recovery worked flawlessly on all 5 (restart within ~3s, never tripped quarantine).

**Secondary finding + fix**: several restarts logged `OSError: [Errno 48] Address already in use`. After a SIGKILL, TIME_WAIT entries left by the 5s health-check connections can briefly hold the listening port; the supervisor's 1s-later re-`bind()` (no `SO_REUSEADDR` — we don't control `mlx_lm.server`'s socket options) then hits EADDRINUSE, fails, and burns an extra restart cycle. Added `port_is_bindable(host, port)` (a plain no-`SO_REUSEADDR` bind probe mirroring what the child will attempt) + `MlxSupervisor._wait_port_free()`, called before the respawn `Popen` in `_monitor`. It polls (0.25s cadence, 10s cap, honors the stop event) until the port is actually bindable, then spawns — so a crash no longer races the kernel's port release. On timeout it spawns anyway and lets the health check surface a genuine failure.

**Insight**: "process exited unexpectedly (rc=-9)" reads as instability, but `SIGKILL` + *idle* + *no traceback* + *no memory pressure* + *one process while its sibling survives* is the signature of an **external, targeted kill**, not a self-inflicted crash. Before blaming a flaky model, check: was it doing anything, did it log a fault, was the box under pressure, and did peer processes on the same host survive? The blast radius (one process vs. all) is the fastest discriminator between "targeted kill" and "environmental sweep." Separately: any supervised subprocess that binds a fixed port needs a port-release wait on restart, because SIGKILL + short-lived client connections = TIME_WAIT that outlives the process.

---

## 2026-07-15 — A global fallback setting masked a broken request path (and faked a passing test)

**Evidence**: During the 0.8.1 restart verification, a request for `mlx:mlx-community/Qwen3-Coder-Next-4bit` on `/v1/chat/completions` returned HTTP 500 (`Ollama returned 400: "invalid model name"`). The *same* request had "passed" during the 0.8.0 verification ("MLX reply: ok"). Git confirmed `openai_compat.py` has **never** routed `mlx:` prefixes to the MLX proxy (zero `mlx` references at the 0.8.0 tag) — `/v1/chat/completions` always sent them to Ollama. The only thing that changed between the two tests: `FLEET_VRAM_FALLBACK` was ON (default) during the 0.8.0 test and OFF during 0.8.1 (set for a benchmark).

**Root cause**: With VRAM-aware fallback ON, the unservable `mlx:` request (invalid to Ollama) was silently substituted with a *loaded* model (gpt-oss) and returned 200. The 0.8.0 "MLX inference verified" was a **false positive** — it never touched the MLX server; it was a fallback. Turning the global flag off (for strict benchmarking) unmasked the real behavior: the request path was broken all along.

**Insight**: A resilience feature that substitutes on failure will **mask** a broken path *and* fake a green test — a request "succeeds" while doing something entirely different from what was asked. Two lessons: (1) when verifying a specific backend, assert on `X-Fleet-Served-Model` / `x-fleet-fallback: false`, never just on a 200 + plausible output — that's exactly the visibility gap 0.8.1's canonical headers close. (2) Run capability tests with fallback OFF (now a per-request `X-Fleet-No-Fallback: true`) so a substitution can't paper over a real failure. Corollary for operators: `mlx:` models are reached via `/v1/messages` (model-map) or the MLX proxy, not by passing a literal `mlx:` name to `/v1/chat/completions`.

---

## 2026-07-18 — A tok/s number measured under load is not a tok/s number

**Evidence**: Investigating "qwen is slow during the benchmark", `qwen3-coder:30b` measured **24.8 tok/s** and `gpt-oss:120b` **26.3**, while idle models on the same box measured 78.8 (`glm-4.7-flash`) and 80.3 (`gemma3:4b`). That correlation looked like a context-size story — the slow models were loaded at 262144/131072 ctx, the fast ones smaller. It wasn't. The two "slow" models were the only ones the benchmark was driving. Re-measured in isolation, `qwen3-coder:30b` does **108.4 tok/s** — the *fastest* of the three MoE models, not the slowest. `gpt-oss:120b` does 75.1, matching the 74.5 already recorded in CLAUDE.md.

Trace data isolated the real curve: 1 concurrent request → 56.3 tok/s/req, 2 → 31.0, 3 → 29.5 (and cleanly, 1 → 107.3, 2 → 80.2, 4 → 52.7). Aggregate still rises (107 → 160 → 211); per-request latency is what collapses.

**Insight**: Contention produces *plausible* numbers, not obviously broken ones — 24.8 tok/s looks like a config problem, and a tidy correlation (big context = slow) was available to explain it. Two guards: (1) **the contradiction is the tell** — CLAUDE.md already recorded gpt-oss at 74.5 and the fresh measurement said 26.3; reconciling that gap immediately, instead of reporting around it, would have caught this before a research task was launched on a false premise. (2) Before attributing a throughput number to configuration, check whether the model was *serving traffic* while you measured it — `SELECT model, COUNT(*) FROM request_traces WHERE timestamp > strftime('%s','now')-600 GROUP BY model` takes two seconds and invalidates most of the interesting-sounding hypotheses.

**Corollary, measured and source-verified**: allocated KV cache has **zero** effect on decode speed. A randomised, reload-verified A/B on the M3 Ultra gave median 108.1 tok/s at `-c=131072` and 108.1 at `-c=1048576` — 8× the allocation, identical throughput. Attention runs on a view sized by *used* KV (`n_kv`), not the allocation. Oversized context costs **memory, not speed**; `FLEET_DYNAMIC_NUM_CTX` should be justified on memory-reclamation grounds only. What does drive decode: used context (22 tok → 107.7, 18.7K → 75.0, 58K → 46.1) and concurrency.

---

## 2026-07-18 — A config knob that silently does nothing looks exactly like one that works

**Evidence**: `FLEET_NUM_CTX_OVERRIDES={"qwen3-coder:30b": 32768}` with `FLEET_DYNAMIC_NUM_CTX=true` logged **393 injections and 393 strips in 9 hours** — a 100% defeat rate. `_apply_context_protection` injected the override, then the strip branch immediately below removed it because the model was already resident at 262144 and shrinking would force an unload/reload (the multi-minute hang that method exists to prevent). Both lines logged at INFO, so the feature looked busy while doing nothing, and the `context_waste` health check kept recommending a value the system structurally could not apply.

**Insight**: The logic was correct — the override's real job is setting the context a *cold* load comes up with, and refusing to thrash a resident model is right. The defect was **narrative**: two INFO lines that read as "working" when composed they mean "no-op". Fixed by checking the loaded context *before* injecting and, when the override can't apply, saying so once per model at WARNING with the reason and the remedy. Generalisation: when a feature's effect can be cancelled by a later stage in the same function, the cancelling path needs to be as loud as the acting path — otherwise the logs actively argue against the bug.

---

## 2026-07-18 — Codex tells the model to narrate before acting; local models take that as permission to stop

**Evidence**: A Codex Desktop session ended mid-task after emitting *"Let me check for documentation files in the project root and docs directory:"* — 15 tokens, no tool call. Herd was blameless: tools reached the model every turn (`tools=3 custom=['exec']`), the stream completed, no errors. Codex's system prompt instructs *"Before making tool calls, send a brief preamble to the user explaining what you're about to do."* Frontier models satisfy that by emitting preamble **and** tool call in one response; `qwen3-coder:30b` emits the preamble and ends the turn — and a text-only response means "turn complete" in the Responses protocol. Measured on the real captured tool schema, 15 trials each: **15/15** turns called a tool with no preamble instruction, **7/15** with it, **15/15** with a counter-instruction appended.

**Insight**: Client system prompts are tuned for the models the client ships with, and a compatibility shim inherits prompts that assume behaviours local models don't have. The failure is invisible from the server side — every metric says success, because the request *did* succeed; it's the agentic loop that ended early. When a client-side agent "just stops", check whether its own prompt asks for something the local model will satisfy *instead of*, rather than *in addition to*, the action.

---

## 2026-07-18 — Codex's tool descriptions document an API its tool schema doesn't expose

**Evidence**: Two independent Codex failures, same root cause, found within an hour of each other while driving `codex-cli 0.145.0-alpha.18` against local models.

1. **`exec_command` called as a top-level tool.** In code mode the only callable tool is `exec`; everything else lives behind `await tools.exec_command(…)` inside the JavaScript it evaluates. The `exec` description is ~14 KB and dense with `tools.exec_command(...)`. Measured on gpt-oss:120b: **4/4** calls went to `exec_command`, a tool never offered — identically with and without our own guidance text, so this is the model reading Codex's prose. Codex gets a `function_call` it has no handler for and **the run stops with nothing displayed** — the transcript shows a tool call, then silence, then the user typing "continue".
2. **`apply_patch` called as a tool.** It isn't one. It's a binary Codex injects at the front of the sandbox PATH — confirmed live by having Codex run `which -a apply_patch` through the working exec path: `/Users/…/.codex/tmp/arg0/codex-arg0MrrzFR/apply_patch`. The instructions say *"Use the `apply_patch` tool to edit files"* while documenting an argv-array shell invocation. Models call it as a tool; Codex answers `error=unsupported call: apply_patch`. The session then reads and executes fine but **can never write** — 40+ turns of tool calls, zero edits.

Both fixed by rewriting at the response boundary: (1) → `custom_tool_call` on `exec` with equivalent JS, (2) → an `exec_command` heredoc. After the fixes, `codex exec` on qwen3-coder:30b ran pytest, read the source, patched it, re-ran pytest and reached `2 passed` — and added an empty-sequence guard nobody asked for.

**Insight**: A client's tool *descriptions* and its tool *schema* can disagree, and frontier models are tuned around the discrepancy while local models are not — they call exactly what the prose names. That makes a whole class of compatibility bug invisible from the server: every metric says success (stream completed, tokens generated, tool call emitted) because the request *did* succeed; only the agentic loop knows it received something unrunnable. Two practical consequences. First, **the client's error channel is where these show up** — `error=unsupported call: apply_patch` appeared only in Codex's stderr, never in ours, and finding it required driving the real client rather than replaying captures. Second, a shim's job includes bridging *documented-but-unoffered* names, and the safe form of that is narrow: rewrite only when the name genuinely wasn't offered and the payload is unambiguous, and pass through untouched otherwise — an empty known-tool set means "we don't know what was offered", not "nothing was offered", and getting that backwards turns legitimate calls into garbage.

**Corollary on method**: single-turn synthetic probes did not reproduce either bug — in a fresh context the model calls `exec_command` correctly, and the `apply_patch` call only emerges mid-conversation. Both were only visible under a real multi-turn client session. Captures are good for pinning schemas; they are not a substitute for running the actual client.

---

## 2026-07-18 — Codex's `/v1/models` schema is an undocumented decode chain, and a single probe lies about it

**Evidence**: Tool-coverage testing against a real `codex-cli 0.145.0-alpha.18` surfaced `failed to refresh available models: … failed to decode models response`. Codex decodes `/v1/models` against its own strictly-typed schema and fails the **entire** decode on the first problem, so each fix reveals exactly one more requirement. Walked in this order: `visibility: "public"` → *unknown variant, expected `list`|`hide`|`none`*; then missing `supported_in_api`, `priority`, `base_instructions`, `support_verbosity`; then `truncation_policy`, which turned out to be a **struct** (`invalid type: string, expected struct TruncationPolicyConfig`), needing `mode` (*expected `bytes` or `tokens`*) and `limit`; then `supports_parallel_tool_calls`; then `experimental_supported_tools`. Eight rounds in, still not converged.

**Insight, and the expensive part**: **a single probe after a restart reports a false clean.** The models refresh hasn't fired yet, so the log is empty and it looks solved — this produced three separate false "CLEAN" results, each of which would have been committed as done. A *dead server* produces the same false clean for a different reason: no response means no decode error, so `decode_err=0` can mean "fixed" or "nothing was listening". The reliable check is **three consecutive runs plus an explicit liveness assertion** (`curl -o /dev/null -w '%{http_code}'` on the endpoint in the same breath). Generalises past this endpoint: when a check's negative result and its "no data" result are indistinguishable, the check is not evidence until you separately prove the system was up and exercised.

**Practical stance**: the field set is unbounded and undocumented, so treat completing it as maintenance, not a milestone. It is genuinely cosmetic for the CLI (`-m` bypasses the picker) but is what empties the Desktop app's model picker — and an empty picker forces Desktop onto its built-in `sol`/`luna`/`terra` Lite slugs, which is a real functional difference, not just a UI blemish. Discovery loop for whoever picks it up: add the field, restart, run `codex exec` **three** times, `grep -o 'missing field `[a-z_]*`'`, repeat. Wrong enum values are useful — the error names the valid variants.

---

## 2026-07-18 — A dropped image doesn't fail, it hallucinates

**Evidence**: Codex's `view_image` tool "worked" — the call round-tripped, Codex was happy, and `qwen3-coder:30b` confidently reported a **32×32** red PNG as *"a 1x1 pixel PNG with a red color value of #FF0000"*. Both details were invented. Asked explicitly to say plainly if it couldn't see the image, it invented dimensions again rather than admitting it.

Two independent causes, both ours. `_text_from_content` in `responses_translator` extracted only text parts, so an `input_image` was **silently discarded** in translation — the model received a question about a picture it never got, with nothing signalling the absence. And `resolve_model` has accepted a `has_images` flag all along (the Claude Code route passes it, `model_knowledge.is_vision_model` + `rank_candidates` implement it), but the Responses route called it without the argument, so it defaulted to `False` and image requests routed to whatever coding model was loaded.

Fixed by reusing both existing pieces: images now land in Ollama's sibling `images: []` list exactly as `anthropic_translator` already does for Anthropic image blocks, and the route passes `has_images`. Verified live — red, blue and green PNGs all identified correctly, served by `gemma3:27b`, with no filename in the prompt to guess from.

**Insight**: a dropped *input* is far more dangerous than a dropped *output*. A missing tool call produces a visible stall; a missing image produces a fluent, specific, wrong answer, and every metric on the server side reports success. The tell was that the model's error was too precise — "1x1 pixel, #FF0000" is not the shape of a model hedging about a blurry image, it's the shape of a model with no image at all reasoning from a filename. **When output is confidently specific but wrong, suspect that an input never arrived**, and check the translation layer before blaming the model. Corollary: any content type the shim doesn't recognise should be counted and logged, because "skipped unknown part types" is a forward-compat stance for *outputs* and a silent data-loss bug for *inputs*.

---

## 2026-07-18 — Claude Code clears the bar Codex needed two shims to reach

**Evidence**: Same multi-file task run through both clients against the same fleet and model (`qwen3-coder:30b`): a repo whose suite didn't collect, requiring a module created from scratch, an accumulate bug fixed, and a `ValueError` guard added. Both reached `6 passed`. What differed is what it took to get there.

Claude Code (`claude` 2.1.68 headless, 14 turns): **12/14 turns called a tool**, six distinct tools exercised in one run (`Bash`, `Edit`, `Glob`, `Read`, `Write`, `TodoWrite`), both `end_turn`s legitimate, **zero abandoned preambles**, and no herd-side translation defects surfaced at all.

Codex needed two rewrites shipped the same day before it could edit a file: a top-level `exec_command` call redirected into the code-mode `exec` tool, and an `apply_patch` tool call rewritten as an `exec_command` heredoc. Plus a ~3% per-turn stall where the model announces an action and ends the turn.

**Insight**: the difference isn't model capability — it's the same model on both sides. It's **protocol surface area**. Anthropic's Messages API has one way to call a tool: a `tool_use` block with a JSON schema. Codex's Responses surface has a `custom`-typed tool carrying grammar-constrained freeform JavaScript, a nested tool namespace reachable only from inside that JavaScript, a patch utility that is a PATH binary rather than a tool, and a preamble convention that interacts badly with "text-only response means turn complete". Every one of those is a place where a local model can be *locally reasonable* and *globally wrong* — and every Codex bug found today lived in exactly that gap, not in the model.

Practical consequence for the shim: when a client offers several ways to express one intent, the least-structured one is where local models fail, and it is the shim's job to normalise them. Corollary for evaluation: **testing two clients against the same model isolates protocol cost from model cost.** That comparison was more informative than any single-client benchmark run today, and it is cheap — same task, same model, two endpoints.

---

## 2026-07-19 — The install test only tells you anything on a machine that has never installed

**Evidence**: 0.9.0 shipped to PyPI, GitHub, and the Homebrew tap. The formula bump was verified the careful way — `brew uninstall` then `brew install` from the edited formula, plus an import check inside the produced virtualenv, plus `herd --help`. All green, and the release was reported complete.

Then step 15 ran the *fresh-user* path — `uninstall` + **`untap`** + `tap` + `install` — and it failed immediately:

```
Error: Refusing to load formula geeks-accelerator/ollama-herd/ollama-herd
       from untrusted tap geeks-accelerator/ollama-herd.
```

Homebrew 6.x requires `brew trust` for third-party taps. Neither README mentioned it. Every new user following the documented instructions would install nothing.

**Why the earlier test passed**: this machine's tap predated the trust gate, so the trust was already recorded locally. `brew install` therefore worked, the formula looked healthy, and *every* signal available without untapping said the release was fine. The trust record is invisible state living outside both the formula and the repo.

**Insight**: a verification step that runs on the machine that did the work is measuring that machine, not the artifact. The `untap` in step 15 exists precisely to destroy the accumulated local state — trust records, caches, a previously-resolved dependency graph — that makes a broken distribution look healthy. It had previously been treated as a formality; it is the entire point of the step, and it is what separates "the formula parses and installs *here*" from "a stranger can install this."

Generalises past Homebrew to every distribution surface with per-machine state: a Docker layer cache, a warm `~/.m2`, an npm lockfile resolved against a registry mirror, a pip cache holding a wheel the index no longer serves. The release gate has to run somewhere that has never seen the project — or must actively delete the state that would let it cheat. Related, and the same lesson one layer up: [2026-04-25 — A bumped Homebrew tap is *described*, not *tested*](#2026-04-25--a-bumped-homebrew-tap-is-described-not-tested).

**Also corrected**: the checklist's "~5 min" install estimate. Homebrew runs `pip --no-binary :all:`, so all 39 resources build from source including a Rust compile of `pydantic-core` — the real figure is **~25 minutes**. An operator budgeting 5 would kill it and conclude the formula had hung, which is its own false failure.

---

## 2026-07-19 — The bottleneck was an admission limit wearing a hardware costume

**Evidence**: A model decoding 7× slower under load looked like a bandwidth problem on a memory-bandwidth-bound workload, on hardware whose bandwidth is its headline spec. Every step of that reasoning was wrong, and each wrong step was disproved by a cheaper measurement than the one before.

1. *Prefill regression* — the model had a **fixed** prefill bug on record, so it was the natural suspect. Killed by `time_to_first_token_ms`: prefill was a healthy 13–35s even on the failures.
2. *Oversized resident context* (202,752 ctx / 63.2 GB while the configured override was 32,768). Killed by reproducing the exact production shape **at that same residency**: 105s isolated versus 500–640s in production.
3. *Memory bandwidth* — the framing the whole investigation was named after. Killed without any byte estimates: gpt-oss-20b decodes at 116.08 t/s on M2 Ultra and 115.52 on M3 Ultra, flat despite more bandwidth; Qwen3-30B-A3B hits 113 t/s on a 546 GB/s M4 Max against ~107 on an 819 GB/s M3 Ultra. More bandwidth buys nothing at batch 1.

What it actually was: `OLLAMA_NUM_PARALLEL=4`. The router was dispatching 8 workers per queue; Ollama admitted 4 and queued the rest internally, where the queue reporting depth 0 could not see them. A controlled sweep plateaued at exactly 4 — and the plateau sitting precisely on a configured value is the tell.

**Insight**: **when a performance curve plateaus at exactly a configured number, suspect the configuration before the physics.** Hardware limits rarely land on round integers that also appear in your environment. The corollary is worse: a *hypothesis* named after hardware attracts hardware-shaped evidence — the issue was titled "bandwidth-aware concurrency" for hours after the bandwidth premise was dead, and the title kept steering the work. Name issues after the symptom, not the suspected cause.

**The near-miss worth recording.** The proposed fix for hypothesis (2) was to unload the model so it would cold-load at the smaller context. That would have "worked" — unloading also drains the queued backlog — and the recovery would have been credited to the context change. A fix that works for the wrong reason is more dangerous than no fix, because it ends the investigation *and* writes the wrong cause into the docs.

**Methodology notes, both self-inflicted:**
- A first concurrency sweep reused near-identical prompts across streams and showed aggregate throughput rising past the admission limit. That was **prefix-cache hits**, not scaling. Identical prompts across concurrent streams is not a control, it is a confound.
- The "78.5 tok/s in isolation" baseline that framed the whole investigation used a **40-token prompt**. At the real ~14K prompt the same model does 32 tok/s. Benchmark the workload's shape, not a convenient one.

**What the research changed about the fix.** The literature review commissioned to support building a bandwidth-aware cap mostly argued against shipping one: no serving system targets p99 as a control objective or measures bandwidth live; llama.cpp already implements Sarathi-style chunked prefill and Ollama already sets the recommended chunk size; and queue reordering is a no-op below the admission limit — measured here as depth never exceeding 4 across 91 enqueues. The one lever it *did* endorse — session affinity — had nothing to do with concurrency at all.

---

## 2026-07-19 — A pin is a promise, and nothing noticed the fleet breaking it

**Evidence**: Three models vanished from a 512GB fleet mid-conversation. Tracing what evicted them found `llama4:maverick` — pinned, needing ~294GB, and therefore unloadable — being retried by the preloader **56 times over 9.5 hours**:

```
Preloader refresh: pinned model llama4:maverick was evicted — reloading on bb
Preloader: skipping llama4:maverick — needs ~294GB resident @ 32768 ctx but only 217GB free
```

Notice it's gone → try to load → memory gate refuses → wait ten minutes → repeat. Every line at **INFO**, so a `grep '"level": "ERROR"'` soak check — the exact command in this repo's release checklist — reported a perfectly clean fleet throughout.

`POST /fleet/pin` has refused impossible pins with a `409` since 0.8.2. That check guards the **entry point only**. This pin predated it, and nothing re-evaluated the promise afterwards.

**Insight**: a guard at the door doesn't cover the case where the world changes after entry. A pin is a *standing instruction* — "keep this resident" — and standing instructions need ongoing verification, not just admission-time validation. The same shape appears elsewhere in this codebase: `FLEET_NUM_CTX_OVERRIDES` is honoured on cold load and silently inapplicable to a resident model, and a health check now exists for that too. Both are cases where the system accepted an instruction it later couldn't carry out, and said nothing.

The second-order cost is the one that actually hurt: anything relying on that model being resident was silently getting cold loads or a fallback. **A promise the system stops keeping is worse than one it refuses outright**, because the caller has no signal to adapt to.

**On log levels.** The retry was arguably INFO-worthy in isolation — one failed preload is routine. What is not routine is the *56th*. Severity belongs to the pattern, not the event, which is why the new `pin_cannot_fit` check counts occurrences over 24h rather than reacting to any single failure. Same reasoning as `trace_store_write_failures`, which was added after 40,000 individually-unremarkable write failures went unnoticed for four days.

## 2026-10-27: Ollama truncates in silence, and the upgrade we feared rewrote nothing

**Evidence — truncation.** Sent straight to Ollama at `num_ctx=2048` with a ~6K-token
prompt carrying `SECRET=ALPHA7` at its start, `gemma3:4b`, HTTP 200 every time:

| shape | Ollama | evaluated | reply |
|---|---|---|---|
| one long message | 0.40.2 | 1,027 | `blue` |
| same text split across turns | 0.40.2 | 34 | `73` |
| one long message | 0.40.11 | 1,027 | `blue` |
| same text split across turns | 0.40.11 | 24 | `42` |

Two different mechanisms. One message: llama-server keeps roughly half the window.
Several: Ollama drops the oversized message whole *before* llama-server sees it —
which then logs `truncated = 0`, so **the server log is not a truncation signal**.
`done_reason` was `stop` in all four. Nothing in the response says the model never
read the question's premise.

**Insight — measure the failure when the estimator is too noisy to threshold.** The
context-window plan had deferred a truncation check for 18 days waiting on
calibration, and the calibration (135,928 trace pairs) mostly said a ratio alone is
hopeless: tiny prompts estimate ~8x low, and 51 Codex requests sat under 0.3 with no
truncation at all — their estimate counted tools the pre-fix translator dropped. What
made it buildable was the failure's own signature: truncation leaves the evaluated
count far *below* the 0.70 floor that 54,454 untruncated requests never crossed,
while overestimation does not. Gated on routing also finding the estimate over the
resident window, `input_truncated` cannot fire on that Codex shape. Verified through
herd on `/api/chat` and `/v1/chat/completions`.

**Evidence — upgrade `0.40.2` → `0.40.11`.** The plan's hypothesis was that `0.40.4`'s
"reusing verified manifests" stopped upgrades rewriting resident digests (the
`0.40.2` upgrade had doubled both models). Before and after: identical digests,
per-slot contexts, launch args and `runner`; no `duplicate_runners`; `/api/ps`
`context_length` still per-slot; `sched.go`'s serial family list identical to
`OLLAMA_SERIAL_FAMILIES`. One upgrade, clean relaunch, nothing resident across it —
supportive, not proof.

**Two process notes from the swap.**
- `osascript -e 'quit app "Ollama"'` failed with `User canceled (-128)` — the app
  appears to answer a quit with a prompt. `pkill -9 -f Ollama.app/Contents` was needed.
- **The relaunched app sat in process state `T` (stopped) and never started
  `ollama serve`** — twice, from `open -a` run in an agent shell. `ps -o stat -p <pid>`
  showed it; `kill -CONT <pid>` resumed it and the server came up within seconds.
  Cause not established. If an Ollama relaunch never starts serving, read its process
  state before suspecting the new version. The ~5 minutes this cost was the whole
  outage: 25 rejected requests (15 gpt-oss, 10 dinov2).

---

## 2026-10-27: The 0.12.0 soak numbers were quoted against the wrong window, and the run figures behind the team update

**Correction.** The 0.12.0 release notes (commit `184fc5d`, CLAUDE.md, the team update)
quoted "9.5 h (03:59–13:30 UTC), 3,042 requests, zero warnings outside the upgrade's
own minute, TTFT 926 ms, fast share 55.7%". The 3,042 and 926 ms came from a query run
at 12:41:20 UTC with **no upper bound**, so they cover **8.7 h**, all models. They were
then labelled with the 9.5 h window. A teammate's review of the trace store caught it.
Measured over the windows involved (gpt-oss TTFT and fast share over completed gpt-oss
requests; fast share uses `completion_tokens > 20`):

| window (UTC) | total | gpt-oss | dinov2 | nomic | rejected | gpt-oss TTFT | fast share |
|---|---|---|---|---|---|---|---|
| 03:59–12:41:20 (as queried) | 3,042 | 2,716 | 324 | 2 | 2 | 926 ms | 55.7% |
| **03:59–13:30 (as labelled)** | **3,362** | **3,036** | 324 | 2 | 2 | **953 ms** | **55.1%** |
| 03:59–13:56:40 (router restart) | 3,568 | 3,242 | 324 | 2 | 2 | 957 ms | 53.5% |

The 03:59–13:30 window also contains **three WARNINGs** (13:23–13:24, `model called
'exec_command'/'apply_patch', which was never offered`) from the release-day Codex run
below, so "zero warnings outside the upgrade's minute" was false for it. That repair was
lowered to INFO in 0.12.1. Errors: zero in every window. Both rejections were at 03:59:17–18,
the tail of the Ollama upgrade outage.

**Lesson:** a figure needs its window and filter attached at the moment it is measured.
An unbounded `timestamp > start` query is a different window every time it runs.

**Release-day real-client run (13:23:30 UTC).** Concurrent, same four-bug project,
`gpt-oss:120b`, no model map. From `request_traces` (`timestamp >= 1793107410`,
grouped by `original_format`) and the shell's `time` output:

| client | format | requests | max `prompt_tokens` | first–last trace | wall time |
|---|---|---|---|---|---|
| Codex 0.164.0 (`gpt-6.1-sol`) | responses | 9, all completed | 7,737 | 13:23:53–13:25:13 | 1m39.30s |
| Claude Code 2.1.311 (`claude-opus-5-5`) | anthropic | 15, all completed | 20,371 | 13:23:55–13:25:23 | 1m46.06s |

Both ended at 4 passed with the test file unchanged. The 0.12.1 Codex re-run (19
`responses` requests, all completed, five repairs at INFO, zero warnings) followed after
the router restart at 07:28:34 PDT.

**The 45-second gap.** The router was started at 2026-10-26 20:51:29 PDT (`ps -o lstart`);
`src/fleet_manager/server/health_engine.py` had mtime 20:52:14 PDT (`stat`), 45 s later.
That edit (the `context_protection_active` title count) was therefore not in the soaked
process, which is why the router was restarted before publishing.

## 2026-10-28: A stalled agent turn was an error herd forwarded without reading

**Evidence.** Recording the Claude Code demo through herd on `gpt-oss:120b`, one step failed eight times running (`API error, retrying`). `request_traces` showed the failures but no cause; herd's logs had nothing. The cause was in the stream itself: Ollama's last line was `{"error":"error parsing tool call: raw='{"command":"pytest -q"], ...}'"}`, a single stray bracket in otherwise valid arguments. After teaching herd to rebuild the call (see `docs/issues.md`), three full Claude Code runs made 91 requests, all completed, with 5 calls recovered.

**Insight: the backend's error text is evidence, and a proxy that forwards it unread throws it away.** Herd already had an elaborate repair layer for tool calls that *arrived*; the failure mode here was a tool call that never arrived as one, and the only record of it was an error string passing through untouched. The client's retry made it worse, not better: a sampling failure that recurs on the same prompt is not transient, so eight retries were eight copies of one bug.

**And guessing has to be bounded by what the request offered.** The error does not name the tool, so recovery infers it from schemas. Two live counter-examples shaped the rule: a Write call carrying Bash's `timeout` (a field from another offered tool, safe to drop) and required fields that herd's own schema fixup had promoted (not the model's to supply). A field nobody declared stays disqualifying, because the cost of a wrong guess is a command run somewhere the model never asked for.

**Also from that recording:** a laptop that joined mid-run got no requests, because IP-keyed session affinity pinned every one-shot call from the recording script to the first node. Fixed separately in `3f571a5`. Recording a demo with real clients found two bugs in one afternoon.

## 2026-11-20: Six hours without internet, and the fleet did not notice

**Evidence.** This device's internet was out from about 02:50 to 08:25 local. Over that window herd served **260 requests, all completed** (gpt-oss:120b, dinov2, nomic-embed-text), with no restarts and nothing in the health card. The only trace of the outage in herd's logs was `herd-node.jsonl`'s `Could not determine LAN IP (defaulting to 127.0.0.1): [Errno 51] Network is unreachable`, **274 times**, plus one router mDNS warning (`Error with socket ... ('10.0.0.92', 5353) ... Can't assign requested address`) at the first drop.

The warnings were not continuous. They came in ten bursts: 02:50, 03:33, 04:18, 05:02, 05:47, 06:32, 07:17, 08:02 (each about 3 minutes, one line per 5-second heartbeat), then two short ones at 08:22 and 08:25 as the connection came back. Between bursts the Mac still had its LAN address and a default route, so the UDP probe in `get_local_ip()` succeeded. The ~45-minute rhythm is consistent with macOS periodically tearing down and retrying the connection while the upstream link was dead; the LAN itself never went away.

**Insight: a one-node fleet whose clients and router are all on `localhost` is indifferent to the internet, and that is worth knowing rather than assuming.** The node reaches the router at `http://localhost:11435`, the router reaches Ollama at `localhost:11434`, and every client was local, so nothing in the request path touched the WAN. A multi-node fleet would be different: during each 3-minute burst the node would have advertised `127.0.0.1`, which peers cannot reach.

**And I misread it first.** Seen only in the logs, the bursts looked like Wi-Fi dropping for ~100 s every ~42 min, and that is what the first version of the fix (`76edbe9`) and its CHANGELOG entry said, until the operator mentioned the outage. The logs showed *when* the probe failed, not *why*; a periodic pattern in a log is a symptom of something, and the cause is often outside the machine. Fixed in the same day: the heartbeat now logs the first failed probe of an outage and an INFO line when the address returns, so this outage would have produced about 20 lines instead of 274.

## 2026-11-21: EC2 Mac, first contact (run 6)

**Evidence.** Run 6 asked AWS for 2x `mac-m4pro.metal` and got `InsufficientHostCapacity`
in all 11 zones that list the type (us-east-1a-d, us-west-2a-d, us-east-2a-c) between
20:41 and 20:47 UTC; `describe-instance-type-offerings` listed every one of them. 2x
`mac-m4.metal` allocated at the first zone tried (us-east-2a). Quotas were already 5 per
Mac type in each region, and the Pricing API confirmed the plan's prices ($12.50 M3
Ultra, $6.25 M4 Max, $1.97 M4 Pro, $1.23 M4); AWS's public price-list file (the one the
Dedicated Host pricing page reads) lists none of the M4 or M3 Ultra types at all.

Instances on macOS 26.7.3 answered SSH **7 minutes** after `run-instances`, not the 20-60
AWS quotes. On that AMI: **no AWS CLI** on any PATH; the 2 TB instance store appears as
an external physical disk next to the EBS root (also external, the boot volume); and a
LaunchDaemon (`UserName` ec2-user, nobody logged in) **can run Ollama on the GPU**
(`ollama ps`: 100% GPU on both) **but cannot write to a second volume**: Ollama died
with `mkdir /Volumes/herd-models/ollama/blobs: operation not permitted`, which is TCC
refusing a daemon access to an external volume.

**Insight: "offered in a zone" is a catalogue entry, not capacity, and for Mac hosts the
only real check bills a day.** Plan a run around the first type that allocates, with a
fallback type chosen in advance, and allocate the scarce types first. **Keep models on the
root EBS volume** (size it for them); the bootstrap no longer supports `MODELS_DISK`.

## 2026-11-22: Running a benchmark on EC2 Macs, overnight and unattended (run 6)

**Evidence.** Run 6 drove about 18 hours of arms on two `mac-m4.metal` hosts from a Linux
router (r1), first from a laptop over SSH, then from drivers running on r1 itself.

- **A laptop that moves breaks SSH-driven runs.** The laptop's public IP changed mid-run; the
  security group allowed SSH from the old one only, the driver's session hung until its
  keep-alive gave up (18 minutes lost, no data lost: the benchmark on r1 finished on its own).
  From then on every driver ran on r1 (`setsid nohup`), reaching the Macs over the private
  network, and the laptop only watched.
- **`launchctl bootout` returns before the service is gone.** A `bootstrap` straight after it
  fails with `Bootstrap failed: 5: Input/output error`, and the service is simply not loaded:
  both herd-nodes went missing at 01:10 because herd-node takes a few seconds to drain on
  SIGTERM. Any restart recipe must poll `launchctl print system/<label>` until it fails, then
  bootstrap with a retry. The earlier restarts only worked because warming a model took long
  enough.
- **Ollama's prompt cache survives between benchmark runs and is worth up to 2x.** llama.cpp's
  host-RAM cache (`--cache-ram`, 8 GiB) keeps earlier prompts, and the harness's prompts repeat
  by seed: a run twenty minutes after another with the same seed answered 56 of 71 requests
  with a 0.1 s first token and finished twice the requests of a cold one. Restart Ollama before
  every cell that compares front doors or concurrencies (findings item 35).
- **macOS on a 24 GB M4 gives Metal 17.8 GiB.** Ollama reads the GPU working-set limit, not RAM,
  and sizes KV as `num_ctx x OLLAMA_NUM_PARALLEL`, so a model herd judged to fit by available
  RAM made Ollama evict (findings item 39). The deliberate pressure test (two models, 3 GB free)
  never left `normal`; critical pressure came later, under mixed traffic, on its own.
- **A demo is a test.** Recording the dashboard found two bugs the arms had not: per-node
  embedding counts that were fleet totals, and a harness that had silently dropped
  `nomic-embed-text`. The recorder itself needed `domcontentloaded`, not `networkidle`: a page
  that streams live updates is never network-idle under load.

**Insight: put the driver next to the machines, make every step idempotent, and verify state
rather than trusting the previous step's exit code.** The three interruptions of the night (an
IP change, a launchd race, a self-matching `pkill`) were all in the harness around herd, and
each was found by a watcher that reported per-arm request counts and stalls, not by reading
logs afterwards.

## 2026-11-22: Filming the herd at full speed, and two ways to measure half of it (run 6)

**Evidence.** Two M4 Macs (24 GB, `OLLAMA_NUM_PARALLEL=8`), `qwen2.5:1.5b`, router on one of the
Macs, a browser page streaming 16 requests at once. Decode per stream, measured from the token
timestamps: 56-58 tok/s on both Macs through the router when all 16 start together, an even 8/8
split, first token 0.1-0.2 s, about 900 tok/s for the pair, and the same 56 per stream from each
Mac's own Ollama. Two things measured half of that, and neither was herd:

1. **One SSH tunnel from a laptop.** The same 16 streams through a single `ssh -L` read 28 tok/s
   on one Mac's eight; through four tunnels, 52-56 on both. A single tunnel multiplexes every
   stream onto one TCP connection.
2. **Staggered arrivals.** Each worker sending its next request as the last one finishes (the
   shape of real traffic and of the page) gave 279 tok/s on one Mac straight at its Ollama with 8
   workers, against 448 when the 8 start together; through the router with 16 workers on two
   Macs, 519. So herd cost nothing, and Ollama's own aggregate drops by about a third once new
   prompts keep landing in the middle of other streams' decoding. Longer answers (600 tokens) and
   a 0.25 s pause between requests held the page at about 660-790 tok/s.

The recordings (16 tiles, each colored by the `X-Fleet-Node` of its own response, drain and
rejoin driven by `launchctl` and shown from `/fleet/status`): drain and rejoin, 76,838 tokens in
125 s with 0 failed; one Mac then two, 400 → 683 tok/s, 0 failed. Captured with Chrome's
screencast (JPEG quality 92) and encoded to H.264; Playwright's built-in recorder is about
1 Mbps VP8 and blurs text, which is part of why the earlier run 6 videos read as dull.

**Insight: before attributing a throughput gap to herd, measure the same requests at the backend
and from the router's own machine.** Both halvings above looked like routing cost from the
client, and both vanished one hop closer. And quote a burst figure and a steady-state figure
separately: they differ by a third on the same hardware, and neither is wrong.

## 2026-11-22: Four models, two Macs, and conversations that stay home (run 6, videos 3 and 4)

**Evidence.** Same two M4 Macs, router on s1, 16 browser streams.

- *Four small models at once* (qwen2.5:1.5b, llama3.2:1b, gemma3:1b, phi4-mini): about 250 tok/s for
  the pair against about 660 for one 1.5B model, because each model is its own `llama-server`
  reading its own weights from the same 120 GB/s. Placement from a warm, uneven start (models left
  from earlier runs) ran 11 streams on s1 and 5 on s2; herd's queue signal saw each model's queue,
  never the node's. Added `node_load` (other models' requests at half weight). From a cold start
  both versions split 8/8 and the A/B showed nothing beyond noise (old 239 and 262, new 265 and
  265 tok/s) — kept because the warm case is the common one on a real fleet, stated as unproven.
- *Three models and a 12B on one M4* first: 113 tok/s, 7-8 tok/s per stream. An M4 serving a 12B
  and a 7B is slow for physics, not placement — in weight bytes per token the split was even.
- *Conversations*: opening turn 12.1 s to first token, follow-ups 0.5 s, 100% on their Mac (see
  the OPEN issue on affinity for the run where two moved and paid 9-11 s each).
- *The prompt cache fooled the first take again*: the reports came from a fixed seed, the test run
  had cached them on both Macs, and the "opening turn" read 0.64 s. Seed per run.
- *The router's startup preloader* loaded `qwen2.5:7b` (yesterday's most used) onto s2 within
  seconds of a router restart, during a run that did not use it — the open preloader issue, seen
  again.

**Insight: on small unified-memory machines the expensive things are reading weights and reading
prompts.** Fewer models per node and keeping conversations where their prompt already sits are
worth more than any load balancing among slots; both are what herd's scorer should weigh, and the
second is the one it currently undervalues.

## 2026-11-22: Chat beside embeddings, and four Claude Code agents on two M4s (run 6, videos 5 and 6)

**Chat + embeddings.** 8 chat streams (`qwen2.5:1.5b`), 3 workers of nomic-embed-text (16 sentences per
request) and 3 of DINOv2 (4 images per request) at once: about 344 chat tok/s, 64 sentences/s and 23
images/s across both Macs, 6,740 vectors in 100 s, 0 failed. Projecting the sentence vectors onto their
top two principal components separated the four topics into four clean clusters within seconds — a
better demonstration that the embeddings are real than any counter.

**Four coding agents.** Claude Code 2.1.312 headless, `ANTHROPIC_BASE_URL` at the router, `gpt-oss:20b`
on both Macs at 32K per slot (`-c 131072 -np 4`, 13 GB, fits the M4's 17.8 GB Metal limit with only
this model loaded). Each agent got a broken project and "run the tests, fix the code, never the
tests". All four passed (91, 109, 131 on a second attempt, and 147 s), checked by a separate unittest
run against a byte-identical test file. 33 requests, every agent on one Mac for its whole session,
opening turn 33-54 s (Claude Code's ~11K-token prompt), later turns 1.1 s median. A single agent alone
took 123 s and 10 turns.

**What went wrong first, all of it worth knowing:**
- *A 20B model mistypes long paths.* One agent copied the scratchpad path with one hex digit wrong,
  got "path does not exist" twice and gave up. Short readable paths fixed it.
- *Claude Code reads every `CLAUDE.md` above its working directory.* Projects under
  `ollama-herd-private/` sent that repo's private instructions to the model in every request and grew
  the prompt from ~11K to 24K tokens. Run demo projects from a folder with nothing above it.
- *Metal out of memory wedged s2's `llama-server`* and herd kept choosing it first because it failed
  instantly — see the OPEN issue. Two models at a 32K context on a 24 GB Mac was the trigger; when you
  raise `OLLAMA_CONTEXT_LENGTH`, unload everything else first.
- *Four agents from one machine share one session* unless each sends its own `session:` tag: herd's
  fallback key is client IP plus model, which would pin all four to one Mac.

## 2026-11-22: Verifying the pushed changes on the Macs, and what filming herd's own dashboard found (run 6)

**Regression check of pushed `main` against run 6's baseline (`7b365fd`)**, alternating, fresh seeds,
both Macs on `gpt-oss:20b`: single requests and 4-turn sessions at concurrency 8, 120 s each, two
pairs. Identical: 16 requests per run, 0 failed, 0 retried, 68.3 tok/s in window, first token p95
13.1 s (single) and 26.3-26.4 s (sessions), 8/8 split. Coarse — gpt-oss on an M4 fits two rounds
in 120 s and every answer ran to 512 tokens — so it shows nothing broke, not that nothing moved.
The four coding agents passed 4/4 on `main`; the router logged no warning or error since start.
**`uv pip install` refuses a wheel renamed `base.whl`** (a wheel filename must carry its version):
the first A/B silently ran `main` in its baseline arm. Each arm now prints which code it runs.

**Model alternation, one Mac vs two** (gpt-oss 20B 12 GB + gemma3 12B ~11 GB at 4K context: both
cannot fit one M4's 17.8 GB working set). Eight requests alternating, one at a time: one Mac swapped
on every switch, 20-44 s each from EBS, median first token 21.0 s, 233.7 s total; two Macs kept one
model warm each, median 554 ms, 39.0 s. Before the reasoning fix, gpt-oss's "first token" was its
first *answer* token (4.7-9 s); see the changelog.

**Fixed batch, one Mac vs two**: 96 requests of `qwen2.5:1.5b`, 300 tokens each, sent at once.
One Mac 94.6 s and 101.6 s (two takes), two Macs 58.1 s: 1.6-1.75x, 0 failed. Not 2x.

**herd's own dashboard** turned amber on the first batch from three checks that warn about nothing
on a small machine, counted six successful requests as failed (the rebalancer's stale queue key),
and showed 0-39 tok/s while the Macs made ~500 (five-minute averages of completed requests). The
first two are fixed; the tiles are an OPEN issue.

**Hard kill** (SIGKILL Ollama and herd-node on s2 with 16 streams running): 4 streams in flight on s2
failed, 4 requests that reached the dead node first were retried on s1 and completed, s2 rejoined
cleanly — the run 6 failure result (4 lost per kill), on camera.

**Insight: film the product's own screen, not only a purpose-built one.** Every custom wall looked
fine; the first take of herd's dashboard found three check misfires and a counting bug that the
traces and the walls never showed, because those read different numbers.

## 2026-11-23: Soaking the review and run 6 fixes on the Mac Studio, and what the soak cannot see

**Window:** 2026-11-22 23:49 to 2026-11-23 06:21 UTC (6.5 h) on HEAD `8dd73ec`. Router and node
restarted at 23:49:18; no `src/` file newer than the router's start, all extras installed, Ollama
`0.40.13`, one node (`bb`).

**Evidence:**
- 2,183 traces, **100.00% completed** (2,182 gpt-oss, 1 nomic). **0 WARNING and 0 ERROR** in 33,146
  router and 8,700 node lines after the node re-registered (only the documented restart pair
  before it).
- `timings.prefill_ms` on 2,182 of 2,182 completed chat traces.
- Fast-mode share by full hour (00-05 UTC): 39.4, 50.9, 50.0, 43.3, 54.2, 48.1% (overlap 2.13, 1.71,
  1.83, 1.88, 1.52, 2.10), 46.7% over 00:00-06:21. Median TTFT 478-608 ms. Same hours on earlier
  days: 43.7% / 562 ms (11-17), 46.3% / 545 ms (11-18), 49.8% / 520 ms (11-21) at similar volume
  (~2,300 requests); 11-19/11-20 ran 66-78% on half the volume. The hour that read 39.4% had the
  highest overlap. No regression.
- `memory.gpu_working_set_gb = 464.0`, matching Ollama's `recommendedMaxWorkingSetSize = 498216.21 MB`
  (464.0 GiB). The M3 Ultra's MTL0 line reads 475136 MiB, which is total, not the working set.
- herd-node `process_memory`: footprint 0.259 GB, **peak 0.567 GB, flat** across the window (MLX
  children 17 + 16 GB, separate). No duplicate runners; launch args `-c 524288 -np 4` and
  `-c 131072 -np 4`, gpt-oss queue concurrency 4.
- A 1 s poll of `/fleet/queue` per queue key (13,684 samples, 5,194 busy): gpt-oss in_flight
  1/2/3/4 on 3,366/1,708/105/15 samples; **never above its concurrency of 4, and never pending with
  free slots for 10 s.** The dashboard's "Running now 7" seen earlier summed every queue
  including MLX; no single queue breached.
- Dashboard "Tokens / s, 5 min" present; "now N chunks / s" showed 48-91 while streaming and hid at 0.

**Not exercised, and why:** "FAILING (only choice)", pre-warm skips for a busy model, "Admitted ...",
"Rebalanced ...", retries, the A6 context-length 400, preloader "needs ~X GB" skips, and session
affinity (0 in every trace) all had **zero occurrences**. The traffic is one Ollama-format client on
one node with no failures, so none of their triggers occurred. This soak is evidence of no harm on the
common path, not of those paths working; they rest on tests and run 6 on the EC2 M4s.

**Found:** `/fleet/queue` dropped `streamed_chunks` (it copies a fixed field list when merging the MLX
queues); `/fleet/status` had it. Fixed on the MacBook with a test, not yet pushed, so not filed.

**Insight: a single-node soak is a filter, not a test, for routing changes.** Every new behaviour in
this release is a multi-node or failure-path decision, and a clean one-node fleet never asks those
questions. The useful claims are the ones it can make: completion, logs, throughput against the same
hours, memory, slot caps. Say which items it could not see rather than counting their absence as a pass.

## 2026-12-30: Hermes Agent through Herd, and a context mismatch nobody reports

**Setup:** MacBook Pro M4 Max 128 GB, Hermes Agent 1.1.2, Ollama 0.40.15, router and node at `a8e3d2b`, a recording
proxy in front of the router. Multi-node runs used `scripts/fake_fleet.py` with three nodes over one real
Ollama, so they show placement, not speed.

**Evidence:**
- `model.provider: custom` with `base_url: http://<router>:11435/v1` works. Hermes probes `/api/tags` and
  `/api/show` and treats Herd as Ollama. A fix-the-failing-test task passed 3 of 3 on gpt-oss:20b (131K) and 1 of
  1 on qwen3.8:27b (64K).
- Hermes sends `options.num_ctx` on `/v1/chat/completions`. Ollama's `/v1` ignores it (a cold load asked for
  65,536 came up at 131,072), and Herd does too, logging "client sent none". So Hermes's setting never resizes
  the model.
- With gpt-oss:20b resident at 8,192, Hermes still believed 131,072. Ollama evaluated 4,098 tokens, returned 200,
  and Hermes answered "We should output nothing". Hermes's 64K minimum did not trigger, because it reads
  `/api/show`, which gives the model's maximum. Herd's `input_truncated` stayed silent (`docs/issues.md`, same date).
- Six parallel subagents share one IP and model, so one session key. They still spread: the first six requests
  ran at once on all three nodes, and all 24 split 11 / 7 / 6.
- With one node's backend killed mid-delegation, its requests were retried on the others and all six results
  were correct.
- gpt-oss:20b produced tool calls Ollama could not parse (`error parsing tool call`) in both delegation runs.
  Hermes retried each and finished.
- `gemma4:31b` (the model Hermes's own Ollama guide uses) passed 3 of 3. First token took 88-103 s on a ~11,700
  token prompt, later turns 1-7 s; whole task 116-138 s. A fourth run was cut off by the test's own 120 s
  limit before its first token.
- `FLEET_DYNAMIC_NUM_CTX=true` with `FLEET_NUM_CTX_OVERRIDES={"gemma4:31b": 65536}` cold-loaded it at 65,536
  (`/api/ps`), so the router setting is the fix for the mismatch above.
- `hermes chat` leaves a temporary gateway process running until it is idle.

**Insight: an agent's own context check is only as good as what it can read.** `/api/show` answers "how large can
this model be", and every client that sizes its prompts from it is wrong whenever the model is loaded smaller.
The loaded value is in `/api/ps`, and Herd already has it per node.

**Later the same day:** the estimate now counts tools, and the 8,192-token case above raises `input_truncated`
(`docs/issues.md`, FIXED). Claude Code and Codex, run through the same router, stayed clear of it.
