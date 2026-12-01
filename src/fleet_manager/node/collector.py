"""Assembles heartbeat payloads from system metrics and Ollama state."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import os
import platform
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from typing import TypeVar
from urllib.parse import urlparse

from fleet_manager import __version__
from fleet_manager.common.binaries import which_extended
from fleet_manager.common.gpu_memory import detect_gpu_memory, metal_working_set_gb
from fleet_manager.common.ollama_client import OllamaClient
from fleet_manager.common.process_memory import probe_process_memory
from fleet_manager.common.system_metrics import (
    get_cpu_metrics,
    get_disk_metrics,
    get_local_ip,
    get_memory_metrics,
    get_thermal_metrics,
)
from fleet_manager.models.node import (
    CapacityMetrics,
    HeartbeatPayload,
    ImageMetrics,
    ImageModel,
    OllamaMetrics,
    TranscriptionMetrics,
    TranscriptionModel,
    VisionEmbeddingMetrics,
    VisionEmbeddingModel,
)
from fleet_manager.node.backend_clients import probe_backend_clients

logger = logging.getLogger(__name__)


_T = TypeVar("_T")


def _ttl_cache(ttl_seconds: float) -> Callable[[Callable[..., _T]], Callable[..., _T]]:
    """Tiny zero-arg TTL cache used by the per-heartbeat detection helpers.

    Pattern: the wrapped function is called every 5s by ``collect_heartbeat``,
    but its result (whether mflux is running, whether qwen3-asr is busy, etc.)
    only changes on the order of tens of seconds.  Re-running each beat
    burns ~16 ms of agent CPU on ``psutil.process_iter`` for a fact that
    didn't change.  This decorator stores the last result + timestamp and
    re-uses it within ``ttl_seconds``.

    Single-slot only (no per-arguments cache) — all the call sites this
    decorates take no arguments.  Re-running a function for the first time
    after the TTL expires is unconditional, so the dashboard never lags
    by more than ``ttl_seconds`` on the indicator that drives it.

    See ``docs/observations.md`` 2026-04-25 entry on profile-driven
    caching: cache only what's measurably expensive AND tolerates
    staleness; never cache CPU/memory/queue depth.
    """

    def decorator(fn: Callable[..., _T]) -> Callable[..., _T]:
        last_value: list = [None]
        last_time: list = [0.0]
        miss_marker = object()
        last_value[0] = miss_marker

        @functools.wraps(fn)
        def wrapper(*args, **kwargs) -> _T:
            now = time.monotonic()
            if last_value[0] is not miss_marker and now - last_time[0] < ttl_seconds:
                return last_value[0]
            result = fn(*args, **kwargs)
            last_value[0] = result
            last_time[0] = now
            return result

        def cache_clear() -> None:
            last_value[0] = miss_marker
            last_time[0] = 0.0

        wrapper.cache_clear = cache_clear  # type: ignore[attr-defined]
        return wrapper

    return decorator


def _make_lan_reachable_url(ollama_host: str, lan_ip: str) -> str:
    """Replace localhost in ollama_host with the LAN IP so the router can reach us."""
    parsed = urlparse(ollama_host)
    if parsed.hostname in ("localhost", "127.0.0.1", "::1") and lan_ip and lan_ip != "127.0.0.1":
        port = parsed.port or 11434
        return f"http://{lan_ip}:{port}"
    return ollama_host


# Values read from where the OS keeps Ollama's service configuration (launchctl
# on macOS, the systemd unit on Linux).  They can't change without restarting
# Ollama, and shelling out on every heartbeat would be wasteful.
_SERVICE_ENV_CACHE: dict[str, str] = {}


# 60 s, not the 5 s heartbeat interval: this spawns an `lsof` plus one `ps` per
# unknown peer, and a bypassing client that matters is one that sticks around.
# 60 s: `footprint` costs ~50 ms per process and the agent has several
# children, so this is ~0.3 s -- fine once a minute, not every 5 s heartbeat.
# A process leak that matters is visible on a one-minute grid.
@_ttl_cache(ttl_seconds=60.0)
def _collect_process_memory():
    return probe_process_memory()


@_ttl_cache(ttl_seconds=60.0)
def _collect_backend_clients(ollama_host: str, router_url: str = ""):
    return probe_backend_clients(ollama_host, router_url)


def _ollama_env(name: str, ollama_host: str) -> str:
    """Read an Ollama setting: herd-node's own environment, else Ollama's service.

    Ollama is normally started by the OS, not by the shell herd-node runs in, so
    its configuration lives somewhere herd-node's environment never sees:

    - **macOS**: Ollama.app is started by launchd and configured with
      ``launchctl setenv``, which puts the value in no shell's environment.
    - **Linux**: the installer makes Ollama a systemd service, configured in the
      unit (``systemctl edit ollama``).  A service's environment is not inherited
      by anything else; on 2026-11-20 a node with ``OLLAMA_NUM_PARALLEL=4`` in
      its unit reported 0 and the router sent it one request at a time.

    herd-node's own environment still wins when set: it is what an Ollama that
    herd-node started itself, or one started from the same shell, uses -- and
    the only source for an Ollama on another machine.

    The service configuration is read only when ``ollama_host`` is this
    machine: launchd or systemd here configure *this* machine's Ollama, and a
    node serving a remote one would otherwise report the local values as the
    remote's.
    """
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if not _is_this_machine(ollama_host):
        return ""
    if name not in _SERVICE_ENV_CACHE:
        _SERVICE_ENV_CACHE[name] = _service_env(name)
    return _SERVICE_ENV_CACHE[name]


def _service_env(name: str) -> str:
    """``name`` as configured for the Ollama service, or "" if unknown."""
    if sys.platform == "darwin":
        cmd = ["launchctl", "getenv", name]
    elif sys.platform.startswith("linux"):
        # Unprivileged; prints the unit's Environment= assignments on one line.
        cmd = ["systemctl", "show", "ollama.service", "-p", "Environment", "--value"]
    else:
        return ""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(f"{cmd[0]} lookup of {name} failed: {type(exc).__name__}: {exc}")
        return ""
    text = (out.stdout or "").strip()
    if sys.platform == "darwin":
        return text
    return _parse_systemd_environment(text).get(name, "")


def _parse_systemd_environment(text: str) -> dict[str, str]:
    """Parse ``systemctl show -p Environment --value``: space-separated
    ``KEY=value`` words, a value with spaces in double quotes."""
    try:
        words = shlex.split(text)
    except ValueError:
        return {}
    env = {}
    for word in words:
        key, sep, value = word.partition("=")
        if sep:
            env[key] = value
    return env


def _positive_int(raw: str) -> int:
    """A positive integer setting, or 0 when unset or not one (Ollama ignores those)."""
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError):
        return 0
    return value if value > 0 else 0


def _is_this_machine(url: str) -> bool:
    """Whether ``url`` points at this machine (loopback or its own LAN address)."""
    host = urlparse(url).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host == get_local_ip(warn=False)


_last_lan_ip: str | None = None


def _heartbeat_lan_ip() -> str:
    """This node's LAN IP for the heartbeat, logging an outage once, not per tick.

    The heartbeat runs every few seconds, so ``get_local_ip()``'s own warning
    repeated for as long as the network was down: 274 identical lines in 9 h
    on 2026-11-20, during a ~6 h internet outage in which the probe failed
    for ~3 min every ~45 min (the LAN route dropping while macOS retried the
    connection; the rest of the time it still had one).  Now the
    first failed probe warns (with its cause), the rest are silent, and the
    address coming back is logged at INFO, the same shape as the router's
    mDNS ``watch_address``.
    """
    global _last_lan_ip
    was_down = _last_lan_ip == "127.0.0.1"
    ip = get_local_ip(warn=not was_down)
    if was_down and ip != "127.0.0.1":
        logger.info(f"LAN IP is back: {ip}")
    _last_lan_ip = ip
    return ip


@_ttl_cache(ttl_seconds=15.0)
def _runner_num_parallel() -> int:
    """The slot count Ollama gave its running models, from their command lines.

    Ollama starts one ``llama-server`` per loaded model with ``-np N``: the
    parallelism it actually applied, after its own rules (families it forces to
    1, its default).  That beats any configuration file, wherever Ollama was
    configured.  The largest across runners is the node's value; per-model
    exceptions are handled router-side (``decode_parallelism_for``).

    **Only a value above 1 is evidence.**  Ollama forces serial models
    (embedders, and before 0.40.15 ``OLLAMA_SERIAL_FAMILIES``) to ``-np 1``
    whatever is configured, and the command line names only a blob, not the model, so a
    runner at 1 cannot tell "configured 1" from "forced 1".  A node whose only
    resident was an embedder read as 1 while configured for 4.  0 when no
    runner shows more than 1 (nothing loaded, only serial models, or a
    container that can't see host processes): the caller falls back to the
    configured value, and with none the router assumes Ollama's default of 1
    anyway, so the ambiguous case routes the same.
    """
    try:
        import psutil
    except ImportError:
        return 0
    best = 0
    for proc in psutil.process_iter(attrs=["name", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            if not cmdline or os.path.basename(cmdline[0]) not in (
                "llama-server",
                "llama-server.exe",
            ):
                continue
            parent = proc.parent()
            if parent is None or not parent.name().lower().startswith("ollama"):
                continue  # someone's own llama-server, not Ollama's
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        for flag, value in zip(cmdline, cmdline[1:], strict=False):
            if flag in ("-np", "--parallel"):
                with contextlib.suppress(ValueError):
                    best = max(best, int(value))
    return best if best > 1 else 0


@functools.lru_cache(maxsize=1)
def _detect_arch() -> str:
    """Best-effort machine architecture, e.g. "apple_silicon" / "x86_64" / "arm64".

    Nothing set this before, so every node inherited the ``apple_silicon``
    default -- including Linux and NVIDIA boxes, which reported Apple hardware
    in ``/fleet/status`` (issue #1).  The router uses arch for device-aware
    scoring, so a wrong value is not merely cosmetic.
    """
    machine = platform.machine().lower()
    if platform.system() == "Darwin":
        return "apple_silicon" if machine in ("arm64", "aarch64") else "x86_64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return machine or "unknown"


@functools.lru_cache(maxsize=1)
def _detect_mlx_version() -> str:
    """Installed mlx-lm version, or "" when not installed.

    Reads the ``*.dist-info`` directory name rather than shelling out to the
    pinned ``uv tool`` interpreter: this runs on every heartbeat, and a
    subprocess per beat to answer a value that cannot change without a
    reinstall is the kind of cost that only shows up under load.  Cached for
    the agent's lifetime for the same reason.
    """
    import glob
    import os
    import re

    patterns = [
        os.path.expanduser("~/.local/share/uv/tools/mlx-lm/lib/*/site-packages/mlx_lm-*.dist-info"),
        os.path.expanduser("~/.local/pipx/venvs/mlx-lm/lib/*/site-packages/mlx_lm-*.dist-info"),
    ]
    for pattern in patterns:
        for path in glob.glob(pattern):
            match = re.search(r"mlx_lm-([0-9][^-/]*)\.dist-info", path)
            if match:
                return match.group(1)
    return ""


@functools.lru_cache(maxsize=1)
def _detect_chip() -> str:
    """Return the CPU / SoC name as a best-effort human-readable string.

    Cached for the agent's lifetime — chips don't change at runtime.  Returns
    empty string when detection fails so the router's fallback heuristics
    still work.

    Platform coverage:
        - macOS:  ``sysctl -n machdep.cpu.brand_string`` (e.g. "Apple M3 Ultra")
        - Linux:  parses ``/proc/cpuinfo`` for ``model name``; appends
                  first NVIDIA GPU from ``nvidia-smi`` when present
        - Windows: ``wmic cpu get name`` (deprecated but widely available)
    """
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                timeout=2.0,
                text=True,
            ).strip()
            return out
        if system == "Linux":
            import contextlib

            cpu = ""
            with contextlib.suppress(OSError), open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("model name"):
                        cpu = line.split(":", 1)[1].strip()
                        break
            gpu = ""
            nvidia_smi = shutil.which("nvidia-smi")
            if nvidia_smi:
                with contextlib.suppress(subprocess.SubprocessError, OSError, IndexError):
                    gpu = (
                        subprocess.check_output(
                            [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
                            timeout=2.0,
                            text=True,
                        )
                        .strip()
                        .splitlines()[0]
                    )
            return f"{cpu} + {gpu}".strip(" +") if cpu or gpu else ""
        if system == "Windows":
            out = subprocess.check_output(
                ["wmic", "cpu", "get", "name"],
                timeout=2.0,
                text=True,
            )
            lines = [line.strip() for line in out.splitlines() if line.strip()]
            # First line is the header "Name"
            return lines[1] if len(lines) > 1 else ""
    except (subprocess.SubprocessError, OSError, FileNotFoundError):
        pass
    return ""


@functools.lru_cache(maxsize=1)
def _detect_memory_bandwidth_gbps() -> float:
    """Return estimated memory bandwidth in GB/s, or 0.0 when unknown.

    Uses the chip string from ``_detect_chip()`` and looks it up in the
    bandwidth table.  Cached for the agent's lifetime.
    """
    # Local import to avoid a node→server dependency at module-import time.
    # The lookup table is pure data, so importing it from the server module
    # doesn't pull in FastAPI or the router's async machinery.
    from fleet_manager.server.hardware_lookup import resolve_bandwidth

    bw = resolve_bandwidth(_detect_chip())
    return bw if bw is not None else 0.0


# Known mflux binaries and their model names
_MFLUX_BINARIES = [
    ("mflux-generate-z-image-turbo", "z-image-turbo"),
    ("mflux-generate", "flux-dev"),
]

# DiffusionKit binary and models it provides
_DIFFUSIONKIT_BINARY = "diffusionkit-cli"
_DIFFUSIONKIT_MODELS = [
    "sd3-medium",
    "sd3.5-large",
]


# Binary discovery lives in ``common/binaries.py`` so the collector, image
# server, and MLX supervisor share one platform-aware resolver.  Re-exported
# under the historical private name to keep existing callers + monkeypatch
# targets (`fleet_manager.node.collector._which_extended`) working.
_which_extended = which_extended


@_ttl_cache(ttl_seconds=30.0)
def _detect_image_models() -> ImageMetrics | None:
    """Detect available image generation models on this system (mflux + DiffusionKit).

    TTL-cached: scanning ~500 processes for ``mflux``/``diffusionkit`` names
    via ``psutil.process_iter`` costs ~17 ms per call, ~200 ms/min at the
    5 s heartbeat cadence. Generation jobs run 30+ s, so 30 s indicator
    staleness is invisible to operators. See ``_ttl_cache`` docstring.
    """
    models: list[ImageModel] = []

    # Detect mflux models
    for binary, name in _MFLUX_BINARIES:
        path = _which_extended(binary)
        if path:
            models.append(ImageModel(name=name, binary=path))

    # Detect DiffusionKit models
    if _which_extended(_DIFFUSIONKIT_BINARY):
        for name in _DIFFUSIONKIT_MODELS:
            dk_path = _which_extended(_DIFFUSIONKIT_BINARY)
            models.append(ImageModel(name=name, binary=dk_path or _DIFFUSIONKIT_BINARY))

    if not models:
        return None

    # Check if any image generation process is currently running
    generating = False
    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            proc_name = proc.info.get("name", "") or ""
            if "mflux" in proc_name.lower() or "diffusionkit" in proc_name.lower():
                generating = True
                break
    except Exception:
        pass

    return ImageMetrics(models_available=models, generating=generating)


@_ttl_cache(ttl_seconds=30.0)
def _detect_transcription_models() -> TranscriptionMetrics | None:
    """Detect available speech-to-text models on this system.

    TTL-cached for the same reason as ``_detect_image_models``: the cost
    is the ``psutil.process_iter`` scan, not the ``shutil.which`` lookup.
    Transcription jobs run 5–30 s; 30 s indicator lag is acceptable.
    """
    models: list[TranscriptionModel] = []
    if shutil.which("mlx-qwen3-asr"):
        models.append(TranscriptionModel(name="qwen3-asr", binary="mlx-qwen3-asr"))
    if not models:
        return None

    # Check if a transcription is currently running
    transcribing = False
    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            proc_name = proc.info.get("name", "") or ""
            if "qwen3-asr" in proc_name.lower() or "mlx-qwen3-asr" in proc_name.lower():
                transcribing = True
                break
    except Exception:
        pass

    return TranscriptionMetrics(models_available=models, transcribing=transcribing)


def _detect_vision_embedding_models() -> VisionEmbeddingMetrics | None:
    """Detect available vision embedding models (DINOv2, SigLIP, CLIP).

    Two-stage truthfulness check:

    1. Are the model weights cached on disk?  ``is_model_downloaded`` checks
       the HuggingFace cache.
    2. Can the backend ONNX runtime actually load them?  We probe by
       importing ``onnxruntime`` — if it's not installed (i.e. the operator
       didn't run ``uv sync --extra embedding``) we DO NOT advertise the
       models, even if the weights exist on disk.  Reporting "available"
       for a model the embedding server can't actually serve produces
       silent-failure dashboards: chips render, requests 500, no upstream
       signal that anything is wrong.  See the 2026-04-25 observation in
       ``docs/observations.md``.

    The asymmetric case — weights cached but backend missing — is surfaced
    as a separate ``vision_backend_missing`` health check so operators see
    "the backend isn't installed" rather than "the models silently
    disappeared from the dashboard."
    """
    from fleet_manager.node.embedding_models import (
        VISION_EMBEDDING_MODELS,
        is_model_downloaded,
    )

    # Backend probe: can we actually instantiate ONNX sessions?  If not,
    # don't advertise models we can't serve.  Re-checked on every heartbeat
    # so a mid-session ``uv sync --extra embedding`` is picked up without
    # an agent restart.
    try:
        import onnxruntime  # noqa: F401  — import is the test
    except ImportError:
        return None

    models: list[VisionEmbeddingModel] = []
    for name, spec in VISION_EMBEDDING_MODELS.items():
        if not is_model_downloaded(name):
            continue
        models.append(
            VisionEmbeddingModel(
                name=name,
                runtime=spec["runtime"],
                dimensions=spec["dimensions"],
            )
        )

    if not models:
        return None
    return VisionEmbeddingMetrics(models_available=models, processing=False)


def _vision_backend_status() -> dict:
    """Return whether the vision-embedding backend is loadable, separately
    from whether any models are cached.  Used by the health engine to
    fire the ``vision_backend_missing`` recommendation when weights exist
    but the backend can't load them — distinguishing "I never wanted vision
    embedding" from "I wanted it and it's silently broken."

    Returns a dict so it round-trips cleanly through the heartbeat JSON
    without requiring a new pydantic model for a single boolean.

    Keys:
      backend_available:  bool  — onnxruntime importable in this venv
      cached_model_count: int   — number of vision embedding models with
                                  weights present on disk
    """
    from fleet_manager.node.embedding_models import (
        VISION_EMBEDDING_MODELS,
        is_model_downloaded,
    )

    try:
        import onnxruntime  # noqa: F401

        backend_available = True
    except ImportError:
        backend_available = False

    cached = sum(1 for name in VISION_EMBEDDING_MODELS if is_model_downloaded(name))
    return {
        "backend_available": backend_available,
        "cached_model_count": cached,
    }


def _detect_text_embedding_models():
    """Detect available native text embedding models (fastembed backend).

    Mirrors _detect_vision_embedding_models() exactly:

    1. Can the backend be imported?  If fastembed is not installed (operator
       didn't run ``uv sync --extra embedding``), return None — don't advertise
       models we can't serve.
    2. Which models are cached on disk?

    The asymmetric case — weights cached but fastembed missing — is surfaced
    separately via ``_text_embedding_backend_status()`` and the health engine's
    ``text_embedding_backend_missing`` check, so the operator sees the fix
    command rather than silently missing chips on the dashboard.
    """
    try:
        import fastembed  # noqa: F401  — import is the test
    except ImportError:
        return None

    from fleet_manager.models.node import TextEmbeddingMetrics, TextEmbeddingModel
    from fleet_manager.node.text_embedding_models import (
        DEFAULT_RERANK_MODEL,
        canonical_model_names,
        canonical_rerank_names,
        get_model_spec,
        is_model_cached,
    )

    models: list[TextEmbeddingModel] = []
    for name in canonical_model_names():
        spec = get_model_spec(name)
        models.append(
            TextEmbeddingModel(
                name=name,
                dimensions=spec["dimensions"],
                cached=is_model_cached(name),
            )
        )
    # Rerankers share the server.  Advertise the default (so routing knows this
    # node can rerank before anything is downloaded) plus any already cached —
    # not all six, which would put six never-used cards on the dashboard.
    for name in canonical_rerank_names():
        cached = is_model_cached(name)
        if cached or name == DEFAULT_RERANK_MODEL:
            models.append(TextEmbeddingModel(name=name, dimensions=0, cached=cached, kind="rerank"))

    # Return metrics even if no models are cached yet — server starts eagerly
    # when fastembed is installed so the first request triggers a lazy download.
    # This means the node advertises text_embedding_port immediately after
    # installing the extra, without needing a model pre-pull step.
    if not models:
        return None
    return TextEmbeddingMetrics(models_available=models, processing=False)


def _text_embedding_backend_status() -> dict:
    """Return whether the text-embedding backend is loadable, separately
    from whether any models are cached on disk.  Same shape as
    ``_vision_backend_status()``.

    Keys:
      backend_available:  bool  — fastembed importable in this venv
      cached_model_count: int   — number of canonical models with weights on disk
    """
    from fleet_manager.node.text_embedding_models import (
        canonical_model_names,
        canonical_rerank_names,
        is_model_cached,
    )

    try:
        import fastembed  # noqa: F401

        backend_available = True
    except ImportError:
        backend_available = False

    # Rerank weights count too: cached weights with fastembed missing is the same
    # silently-broken state, so text_embedding_backend_missing covers both.
    cached = sum(
        1 for name in canonical_model_names() + canonical_rerank_names() if is_model_cached(name)
    )
    return {
        "backend_available": backend_available,
        "cached_model_count": cached,
    }


# Tag metadata is ~15x the size of the rest of the Ollama section (13.6 KB for
# a 50-model node, measured 2026-09-29), and it changes only on pull/delete.
# So send it when it changes, plus a periodic refresh that re-seeds a router
# that restarted (or missed the heartbeat that carried the change).
META_REFRESH_S = 60.0
_meta_sent: dict = {"fingerprint": None, "at": 0.0}


def _meta_to_send(meta: dict | None) -> dict | None:
    """Return ``meta`` if the router needs it this heartbeat, else ``None``.

    ``None`` on the wire means "unchanged — keep what you have".  An empty or
    failed fetch also returns ``None``: a transient Ollama hiccup must not wipe
    the router's copy.
    """
    if not meta:
        return None
    fingerprint = hashlib.sha256(
        json.dumps(
            {k: v.model_dump() for k, v in meta.items()},
            sort_keys=True,
        ).encode()
    ).hexdigest()
    now = time.time()
    if fingerprint == _meta_sent["fingerprint"] and now - _meta_sent["at"] < META_REFRESH_S:
        return None
    _meta_sent["fingerprint"] = fingerprint
    _meta_sent["at"] = now
    return meta


def _add_gpu_memory(memory, gpu_memory_gb: float | None) -> None:
    """FLEET_NODE_GPU_MEMORY_GB when set (0 = none), otherwise what's detected."""
    if gpu_memory_gb is not None:
        memory.gpu_total_gb = gpu_memory_gb
        memory.gpu_source = "override" if gpu_memory_gb > 0 else ""
        return
    devices = detect_gpu_memory()
    if devices:
        memory.gpu_devices = devices
        memory.gpu_total_gb = round(sum(d.total_gb for d in devices), 2)
        memory.gpu_used_gb = round(sum(d.used_gb for d in devices), 2)
        memory.gpu_source = "detected"


async def collect_heartbeat(
    node_id: str,
    ollama: OllamaClient,
    ollama_host: str = "http://localhost:11434",
    capacity_learner=None,
    mlx_supervisor_set=None,  # type: ignore[no-untyped-def]
    mlx_bind_host: str = "127.0.0.1",
    router_url: str = "",
    gpu_memory_gb: float | None = None,
) -> HeartbeatPayload:
    """Assemble a complete heartbeat payload from local system state.

    ``mlx_supervisor_set`` is the :class:`MlxSupervisorSet`.  When provided,
    its per-child statuses drive the heartbeat's ``mlx_servers`` list and each
    healthy server's model is merged into ``models_available`` with an ``mlx:``
    prefix.  See ``docs/plans/mlx-backend-for-large-models.md`` and
    ``docs/issues/multi-mlx-server-support.md``.
    """
    cpu = get_cpu_metrics()
    memory = get_memory_metrics()
    _add_gpu_memory(memory, gpu_memory_gb)
    # Read once per process (cached); a cap inside RAM, independent of the
    # GPU-memory override above, which is memory beside it.
    memory.gpu_working_set_gb = metal_working_set_gb()
    thermal = get_thermal_metrics()
    disk = get_disk_metrics()

    try:
        models_loaded = await ollama.get_running_models()
        models_available = await ollama.get_available_models()
        requests_active = sum(m.requests_active for m in models_loaded)
        logger.debug(
            f"Ollama state: {len(models_loaded)} loaded, "
            f"{len(models_available)} available, "
            f"{requests_active} active requests"
        )
    except Exception as e:
        logger.warning(f"Ollama not reachable at {ollama_host}: {type(e).__name__}: {e}")
        models_loaded = []
        models_available = []
        requests_active = 0

    # Version probe is deliberately isolated: it is diagnostic metadata, so a
    # failure here must not cost us the model lists above.  Folding it into
    # that try block made an unrelated probe failure empty models_available --
    # caught by the mlx_client tests, which is exactly the blast radius this
    # separation prevents.
    ollama_version = ""
    try:
        ollama_version = await ollama.get_version()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Ollama version unavailable: {type(e).__name__}: {e}")

    # Real on-disk sizes so the server never has to guess from the name (see
    # OllamaMetrics.models_available_sizes).  Deliberately its OWN try block:
    # sizes are best-effort enrichment, and a failure here must never wipe the
    # model list above — the server degrades to name-heuristic guessing, which
    # is exactly what an older node agent does anyway.
    models_available_sizes: dict[str, float] = {}
    try:
        models_available_sizes = await ollama.get_available_model_sizes()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Model sizes unavailable: {type(e).__name__}: {e}")

    # Ollama's own /api/tags metadata (digest, modified_at, details) so the
    # router's /api/tags can match Ollama field-for-field — strict clients
    # (OllamaKit, Reins) refuse a listing without them.  Its own try block for
    # the same reason as sizes: enrichment must never cost us the model list.
    # Sent only on change / periodic refresh — see _meta_to_send().
    models_available_meta = None
    try:
        models_available_meta = _meta_to_send(await ollama.get_available_model_meta())
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Model metadata unavailable: {type(e).__name__}: {e}")

    # Report the local Ollama's configured hot-model cap so the router doesn't
    # have to hardcode one.  Ollama exposes no endpoint for it, so read its
    # configuration (``_ollama_env``: our environment, else Ollama's service).
    # 0 means "unset/unknown"; the router then falls back to Ollama's default.
    max_loaded_models = 0
    raw_cap = _ollama_env("OLLAMA_MAX_LOADED_MODELS", ollama_host)
    if raw_cap:
        try:
            parsed = int(raw_cap)
            # Ollama parses this as an unsigned int — a negative value silently
            # fails there and falls back to its default, so don't report it as
            # if it were honored.
            max_loaded_models = parsed if parsed > 0 else 0
        except ValueError:
            logger.debug(f"OLLAMA_MAX_LOADED_MODELS not an int: {raw_cap!r}")

    # OLLAMA_NUM_PARALLEL — Ollama's per-model decode concurrency.  0 = unknown.
    # 1. Set for herd-node itself: the operator's explicit word (and the only
    #    source a container has).
    # 2. The -np this machine's Ollama started its running models with, when
    #    above 1: what it actually applied (a 1 may be forced, see
    #    _runner_num_parallel).  Only when the Ollama we serve is on this
    #    machine: runners on this host belong to some other Ollama otherwise (a
    #    node pointed at a mock or a remote Ollama read the local one's -np 1).
    # 3. Ollama's service configuration (launchd, systemd), before anything
    #    loads or when only serial models are loaded; this machine only.
    num_parallel = _positive_int(os.environ.get("OLLAMA_NUM_PARALLEL", ""))
    if not num_parallel and _is_this_machine(ollama_host):
        num_parallel = _runner_num_parallel()
    if not num_parallel:
        num_parallel = _positive_int(_ollama_env("OLLAMA_NUM_PARALLEL", ollama_host))

    # MLX backend — the supervisor set drives heartbeat.mlx_servers; each
    # healthy server's model is added to models_available with an mlx: prefix.
    mlx_server_infos: list = []
    if mlx_supervisor_set is not None:
        try:
            from fleet_manager.models.node import MlxServerInfo
            from fleet_manager.node.mlx_client import prefix_mlx

            await mlx_supervisor_set.refresh_health()
            statuses = mlx_supervisor_set.statuses()
            for st in statuses:
                mlx_server_infos.append(
                    MlxServerInfo(
                        port=st.port,
                        model=st.model,
                        status=st.status,
                        status_reason=st.status_reason,
                        kv_bits=st.kv_bits,
                        model_size_gb=st.model_size_gb,
                        last_ok_ts=st.last_ok_ts,
                        distributed=st.distributed,
                        backend=st.backend,
                        node_count=st.node_count,
                    )
                )
            healthy_models = [prefix_mlx(st.model) for st in statuses if st.status == "healthy"]
            models_available = list(models_available) + healthy_models
            # The supervisor already knows each MLX model's on-disk size —
            # carry it through so mlx: models don't fall back to name-guessing
            # either.
            for st in statuses:
                if st.status == "healthy" and st.model_size_gb:
                    models_available_sizes[prefix_mlx(st.model)] = st.model_size_gb
            logger.debug(
                f"MLX state: {len(healthy_models)} healthy server(s), "
                f"{len(statuses)} total configured"
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"MLX supervisor status collection failed: {type(e).__name__}: {e}")

    # Run capacity learner observation if enabled
    capacity = None
    if capacity_learner is not None:
        cap_info = capacity_learner.observe(
            cpu.utilization_pct,
            memory.used_gb / memory.total_gb * 100 if memory.total_gb > 0 else 0,
        )
        capacity = CapacityMetrics(
            mode=cap_info.mode.value,
            ceiling_gb=cap_info.ceiling_gb,
            availability_score=cap_info.availability_score,
            reason=cap_info.reason,
            override_active=cap_info.override_active,
            learning_confidence=cap_info.learning_confidence,
            days_observed=cap_info.days_observed,
        )

    lan_ip = _heartbeat_lan_ip()
    image = _detect_image_models()
    transcription = _detect_transcription_models()
    vision_embedding = _detect_vision_embedding_models()
    vision_embedding_status = _vision_backend_status()
    text_embedding = _detect_text_embedding_models()
    text_embedding_status = _text_embedding_backend_status()

    return HeartbeatPayload(
        node_id=node_id,
        cpu=cpu,
        memory=memory,
        thermal=thermal,
        disk=disk,
        ollama=OllamaMetrics(
            models_loaded=models_loaded,
            models_available=models_available,
            models_available_sizes=models_available_sizes,
            models_available_meta=models_available_meta,
            max_loaded_models=max_loaded_models,
            num_parallel=num_parallel,
            requests_active=requests_active,
            version=ollama_version,
            backend_clients=_collect_backend_clients(ollama_host, router_url),
        ),
        ollama_host=_make_lan_reachable_url(ollama_host, lan_ip),
        lan_ip=lan_ip,
        capacity=capacity,
        agent_version=__version__,
        process_memory=_collect_process_memory(),
        arch=_detect_arch(),
        mlx_version=_detect_mlx_version(),
        image=image,
        transcription=transcription,
        vision_embedding=vision_embedding,
        vision_embedding_status=vision_embedding_status,
        text_embedding=text_embedding,
        text_embedding_status=text_embedding_status,
        chip=_detect_chip(),
        memory_bandwidth_gbps=_detect_memory_bandwidth_gbps(),
        mlx_servers=mlx_server_infos,
        mlx_bind_host=mlx_bind_host,
    )
