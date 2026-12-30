# Hermes Agent × Ollama Herd

Point [Hermes Agent](https://github.com/NousResearch/hermes-agent) at the router and its requests, parallel
subagents included, spread across the fleet. Verified 2026-12-30 with Hermes 1.1.2 and Ollama 0.40.15; the
runs are in `docs/observations.md` (same date).

## Quick start

On the router, in `~/.fleet-manager/env`:

```bash
FLEET_DYNAMIC_NUM_CTX=true
FLEET_NUM_CTX_OVERRIDES={"gemma4:31b": 65536}
```

Then `herd` on that machine, `herd-node` on every machine running Ollama, and in `~/.hermes/config.yaml`:

```yaml
model:
  default: gemma4:31b
  provider: custom
  base_url: http://ROUTER_IP:11435/v1
  api_key: herd            # any text; Herd does not check it
  context_length: 65536    # same number as the router setting
```

On one machine without Herd, `ollama launch hermes` is all you need.

## Context has to match in two places

`context_length` tells Hermes how much room it has. It does not resize the model: Hermes sends
`options.num_ctx` on `/v1/chat/completions`, where Ollama ignores it and Herd does too. The router override
sets the size at the next cold load, so run `ollama stop <model>` once if it is already loaded.

Without `context_length`, Hermes reads the model's maximum from `/api/show`. If the model is loaded smaller,
Ollama cuts the prompt, returns 200, and Hermes answers badly with no error. Hermes needs at least 64,000
tokens; its prompt and tools alone are about 12,000. The `input_truncated` health check reports the loss after
0.12.16; up to 0.12.16 its estimate left out tool definitions and it stayed silent (`docs/issues.md`, 2026-12-30).

## Subagents

Hermes runs up to 10 at once (`delegation.max_concurrent_children`; a one-off `hermes chat -q` stops at 2 unless
`delegation.oneshot_max_children` is raised). They share one session key, client IP plus model, and still
spread: six on three simulated nodes used all three at once. `session_affinity_header` is not needed.

`delegation.model` and `auxiliary.<task>.model` can name a second model, which Herd routes like any other.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Empty, odd or forgetful answers, no error | Context mismatch. Check `CONTEXT` in `ollama ps` on the node |
| First reply takes a minute or more | A cold load plus a 12,000-token prompt. Later turns reuse the cached prompt |
| `error parsing tool call` in traces | The model wrote a malformed tool call, seen with `gpt-oss:20b`. Hermes retries |
