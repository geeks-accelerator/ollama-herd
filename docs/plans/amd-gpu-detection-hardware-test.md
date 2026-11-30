# Testing AMD GPU detection on real hardware

**Created:** 2026-11-30 · **Status:** step 1 (premise, Lambda) **done 2026-11-30, passed**; the AMD
run (step 3) is planned, not run, and waits on the reporter (step 2). Needs an AMD GPU VM and
approval to spend (about 2-3 hours of one GPU).

## Order

1. **Premise and mechanism on Lambda (done).** Nothing in the render-node check is AMD-specific:
   every DRM driver (nvidia-drm, virtio-gpu, i915) creates `card*/device/drm/renderD*` in sysfs.
   So whether a container sees the host's cards, and whether `_render_node_missing` decides
   correctly, can be tested on any Linux machine with a DRM device. Results below.
2. **The reporter's setup (#9).** Docker, LXC, VMs or bare metal decides whether the fix covers
   #9 at all: LXC or Compose with `/dev/dri` bind-mounted, or bare metal with a CUDA-only Ollama,
   would still count the neighbour's card. Ask them to re-run `main` (or the release) on
   `evok-nvidia` and send `/fleet/status` again: their machine is the best test of the case.
3. **The AMD run (below)**, only for what steps 1-2 cannot settle: the amdgpu memory figures on a
   discrete card, used-memory tracking under ROCm (B), the ROCm container setup (E), and MI300X
   compute partitioning (one card exposed as several cards/render nodes may count memory wrongly;
   record `amd-smi` partition mode and every `card*`'s `mem_info_vram_total`).

## Step 1 results: Lambda, 2026-11-30

`gpu_1x_rtx6000`, North Texas, Lambda Stack 22.04, kernel 6.8.0-1064-nvidia, Docker 29.9.2 with
the NVIDIA Container Toolkit. About 15 minutes billed at $0.69/hr (~$0.17), terminated after.
Two DRM cards: `card0` (virtio-gpu, `renderD128`) and `card1` (nvidia, `renderD129`).

**Premise holds.** In `ubuntu:24.04` with no devices, `/sys/class/drm/` lists `card0 card1
renderD128 renderD129` with each card's `device/drm/renderD*` readable, and `/dev/dri` does not
exist. With `--gpus all`, `/dev/dri` holds only `card1 renderD129`.

**Mechanism holds.** `_render_node_missing` from `6605192`, run against the real `/sys` and `/dev`
in `python:3.12-slim` (the module loaded on its own, `GpuDevice` stubbed):

| Setup | `card0` (virtio) | `card1` (nvidia) |
|---|---|---|
| Host, no container | counted | counted |
| Container, no devices | not counted (`renderD128` missing) | not counted (`renderD129` missing) |
| `--device /dev/dri` | counted | counted |
| `--device /dev/dri/renderD129` | not counted | counted |
| `--gpus all` | not counted | counted |
| `--privileged` | counted | counted |

So `test_only_the_card_passed_in_counts` is confirmed on a real kernel (it no longer needs an 8x
droplet), and `--gpus all` shows the fix also covers a CUDA container on a host with an AMD card,
which the issue had listed as open. `--privileged` is the known gap, confirmed. Not exercised:
the amdgpu `mem_info_*` files, since there is no AMD card.

## Why

Two changes rest on unit tests and one user's report:

- **Detection** (0.12.9): herd reads an AMD card's memory from amdgpu sysfs
  (`mem_info_vram_total`/`_used`). Confirmed on one real machine, #9's EVO-X5 Pro (an APU, 160 GB
  carve-out), from the reporter's `/fleet/status`. Never run by us on AMD.
- **The render-node check** (`6605192`, unreleased): an AMD card counts only when its render node is
  in this machine's `/dev/dri`, so a container that sees the host's `/sys` no longer claims a card it
  was not given. Built from #9's report, where `evok-nvidia` listed `evok-amd`'s card. **Its premise is
  unverified**: that Docker shows the host's `/sys/class/drm` cards inside a container that was given
  no devices. If Docker hides them, the #9 double count has another cause and this fix does nothing
  for it.

The NVIDIA half was tested on Lambda on 2026-11-19 (`issues-7-and-9-2026-11.md`) and this change
does not touch it.

## Where

**Not Lambda.** Its on-demand cloud is NVIDIA only (checked 2026-11-30: B200, H100, GH200, A100,
A10, A6000, Quadro RTX 6000), and nothing in an NVIDIA machine exercises amdgpu sysfs.

**DigitalOcean GPU Droplet, 1x AMD Instinct MI300X** (192 GB HBM3; the droplet is a VM, so root,
Docker, `/dev/kfd` and `/dev/dri` are ours). Use DigitalOcean's AMD AI/ML image with ROCm
preinstalled. DigitalOcean's page gives no per-SKU price; check it at creation (expect a few dollars
an hour) and destroy the droplet as soon as the tests are done. Alternatives if DigitalOcean has no
capacity: AMD Developer Cloud (credits programme; not checked), Vultr, TensorWave, Hot Aisle.

What one MI300X cannot test:

- **The APU carve-out shape.** #9's machine already confirmed it; there is no rentable APU.
- **Two cards, one passed in** (`test_only_the_card_passed_in_counts`): done in step 1 on Lambda's
  two DRM cards, so no multi-GPU droplet is needed.

## Setup (on the droplet)

```bash
curl -fsSL https://ollama.com/install.sh | sh        # installs the ROCm build when it finds amdgpu
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/geeks-accelerator/ollama-herd && cd ollama-herd
git checkout <main at or after 6605192> && uv sync --all-extras
export FLEET_TELEMETRY=false FLEET_NODE_TELEMETRY=false
journalctl -u ollama --no-pager | grep "inference compute" | tail -1    # ROCm, gfx942, total
grep . /sys/class/drm/card*/device/mem_info_{vram,gtt}_{total,used}
ls -l /sys/class/drm/card*/device/drm/ /dev/dri/ /dev/kfd
```

Record each output: the plan's assertions compare against them.

## Tests

Router on the droplet (`uv run herd`), one node at a time, read `/fleet/status` for that node's
`memory` (`gpu_total_gb`, `gpu_used_gb`, `gpu_source`, `gpu_devices`) and
`model_memory_available_gb`, and grep `herd-node.jsonl` for `Not counting`.

| # | Node runs as | Expected | Proves |
|---|---|---|---|
| A | `uv run herd-node` on the host | 1 device, `source: amdgpu`, total = `mem_info_vram_total` (~192 GB, within 0.1 GB) and within a few GB of Ollama's `inference compute` total; `gpu_source: detected` | detection on real AMD hardware, discrete card |
| B | A, after loading a model (`qwen3-coder:30b`, then a ~70B) | `gpu_used_gb` rises by about the model's `size_vram` (plus ROCm context); `model_memory_available_gb` falls by the same | used memory tracks real loads |
| C | Docker, **released image** (`ghcr.io/geeks-accelerator/ollama-herd:0.12.13`, command `herd-node`), host network, **no devices** | **the bug**: the card is listed although nothing in the container can open it | the #9 premise: a container sees the host's cards in `/sys`. Run `ls /sys/class/drm/` inside and record it. If no card is visible, stop: the fix rests on a wrong premise; write that up in `docs/issues.md` and on #9 instead |
| D | Docker, **`main` image**, host network, no devices | no AMD device, `gpu_source` empty, one `Not counting card… render node renderD128 is not in /dev/dri` INFO line (once, not per heartbeat) | the fix, in the shape #9 hit |
| E | Docker, `main`, `--device /dev/kfd --device /dev/dri` | same device and figures as A | a card passed in still counts (no regression for the documented ROCm container setup) |
| F | Docker, `main`, `--device /dev/dri` only (no `/dev/kfd`) | still counted | the render node, not kfd, decides (the Vulkan case) |
| G | Docker, `main`, `--privileged` | counted | the known gap is real: a privileged container sees the host's `/dev`. Records it, does not fail the plan |
| H | `FLEET_NODE_GPU_MEMORY_GB=50 uv run herd-node` | `gpu_total_gb` 50, `gpu_source: override`, no detection | the override still wins |
| I | A, with a request routed through the router | `200`, served by the node, `X-Fleet-Node` set | the node routes normally with detection on |

Build the `main` image locally (`docker build -t herd:main .`) and point the containerised node at
the router with `--router-url http://127.0.0.1:11435` (every container is on the host network) so
mDNS is not part of the test, and **never the droplet's public IP**: a droplet has no firewall by
default and the router has no auth. Pass to every `docker run`: `-e FLEET_NODE_TELEMETRY=false`
(the shell `export` does not reach containers), `-e FLEET_NODE_NODE_ID=test-<letter>` (on the host
network every node otherwise registers under the droplet's hostname, so a `/fleet/status` read
can be the previous test's), and `-e FLEET_NODE_OLLAMA_HOST=http://127.0.0.1:11434`. For test B,
write the tolerance down before the run: `mem_info_vram_used` includes KV cache and ROCm's
runtime, so it will exceed `size_vram`. Test A will report bandwidth 0.0 until MI300X is in
`hardware_lookup.py`; record it, it is not a failure. A restart logs D's `Not counting` line again
(the once-only set is per process).

While on the box, also record (follow-ups, not pass/fail):

- **The node's chip string.** On Linux it names the NVIDIA GPU but, as far as #9's output shows, not
  an AMD one (`evok-amd` reported only its Intel CPU), so no AMD discrete card ever gets a bandwidth
  figure. If confirmed: add the amdgpu `product_name` to the chip string and MI300X (5.3 TB/s) and
  common Radeon cards to `hardware_lookup.py`.
- `uv run pytest -q tests/test_common/test_gpu_memory.py` on the droplet (Linux, real `/dev`).

## Done when

- A, B, D, E, F, H, I pass, and C reproduces the bug. G is recorded either way. (C's premise and
  D/F/G's mechanism already passed in step 1; on AMD they confirm the same with amdgpu figures.)
- Results go in `issues-7-and-9-2026-11.md` as "Tested on real AMD hardware", beside the NVIDIA
  table, with the recorded outputs; the `docs/issues.md` entry moves to `FIXED` for the container
  case if D passes, and keeps the privileged and CUDA-beside-AMD cases open.
- The droplet is destroyed and its cost noted.
- If C shows the premise was wrong, the render-node check is reconsidered before it ships.
