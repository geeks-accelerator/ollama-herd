# Testing AMD GPU detection on real hardware

**Created:** 2026-11-30 · **Status:** planned, not run. Needs an AMD GPU VM and approval to spend
(about 2-3 hours of one GPU).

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
- **Two cards, one passed in** (`test_only_the_card_passed_in_counts`). Needs a multi-GPU droplet
  (8x only, far more expensive). Skip; the unit test covers the selection logic, and the single-card
  container tests prove the mechanism it depends on.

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
the router with `--router-url http://<droplet-ip>:11435` so mDNS is not part of the test.

While on the box, also record (follow-ups, not pass/fail):

- **The node's chip string.** On Linux it names the NVIDIA GPU but, as far as #9's output shows, not
  an AMD one (`evok-amd` reported only its Intel CPU), so no AMD discrete card ever gets a bandwidth
  figure. If confirmed: add the amdgpu `product_name` to the chip string and MI300X (5.3 TB/s) and
  common Radeon cards to `hardware_lookup.py`.
- `uv run pytest -q tests/test_common/test_gpu_memory.py` on the droplet (Linux, real `/dev`).

## Done when

- A, B, D, E, F, H, I pass, and C reproduces the bug. G is recorded either way.
- Results go in `issues-7-and-9-2026-11.md` as "Tested on real AMD hardware", beside the NVIDIA
  table, with the recorded outputs; the `docs/issues.md` entry moves to `FIXED` for the container
  case if D passes, and keeps the privileged and CUDA-beside-AMD cases open.
- The droplet is destroyed and its cost noted.
- If C shows the premise was wrong, the render-node check is reconsidered before it ships.
