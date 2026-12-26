"""Data models for node state, heartbeats, and hardware profiles."""

from __future__ import annotations

import time
from enum import StrEnum

from pydantic import BaseModel, Field


class MemoryPressure(StrEnum):
    NORMAL = "normal"
    WARN = "warn"
    CRITICAL = "critical"


class ThermalState(StrEnum):
    """Platform-aware thermal signal.

    Populating this on every platform is genuinely hard:
      - Apple Silicon doesn't expose cpu_thermal_state (Intel-only sysctl)
        and powermetrics requires sudo. ``pmset -g therm`` reports past
        events, not current state.
      - Linux exposes ``psutil.sensors_temperatures()`` with real numbers.
      - Windows support via psutil is driver-dependent; often unavailable.

    So the detection is best-effort with explicit "unknown" when we can't
    tell. The dashboard renders the CPU>=95% proxy when state is "unknown"
    so the warning overlay still fires on genuinely hot machines even
    when we lack a real thermal sensor.
    """

    NOMINAL = "nominal"  # thermal signal available and within range
    WARNING = "warning"  # thermal signal available and concerning
    UNKNOWN = "unknown"  # no reliable thermal signal for this platform


class NodeStatus(StrEnum):
    ONLINE = "online"
    DEGRADED = "degraded"
    OFFLINE = "offline"


class CpuMetrics(BaseModel):
    cores_physical: int
    utilization_pct: float


class GpuDevice(BaseModel):
    """One GPU whose memory the OS does not count as RAM (common/gpu_memory.py)."""

    name: str = ""
    kind: str = ""  # "discrete" | "integrated" (a label only; decides nothing)
    total_gb: float = 0.0
    used_gb: float = 0.0
    source: str = ""  # "amdgpu" | "nvidia-smi"


class MemoryMetrics(BaseModel):
    total_gb: float
    used_gb: float
    available_gb: float
    pressure: MemoryPressure = MemoryPressure.NORMAL
    wired_gb: float = 0.0
    # RAM the macOS compressor occupies (0 elsewhere), and swap in use.  Both
    # default to 0 so heartbeats from older agents still validate; 0 reads as
    # "not reported", never as "healthy".
    compressed_gb: float = 0.0
    swap_used_gb: float = 0.0
    swap_total_gb: float = 0.0
    # GPU memory models can load into that the OS does NOT count as RAM: an AMD
    # APU's BIOS carve-out, a discrete card's VRAM.  Never memory already in
    # total_gb (unified RAM on Apple Silicon, AMD GTT), or it would be counted
    # twice.  See NodeState.model_memory_available_gb.  All default to "none"
    # so heartbeats from older nodes still validate.
    gpu_total_gb: float = 0.0
    # Measured use, from the same source; meaningful only when detected.
    gpu_used_gb: float = 0.0
    # "detected" (gpu_devices measured it), "override" (FLEET_NODE_GPU_MEMORY_GB),
    # or "" (none).
    gpu_source: str = ""
    gpu_devices: list[GpuDevice] = Field(default_factory=list)
    # Apple Silicon: Metal's recommendedMaxWorkingSetSize, the most of total_gb
    # the GPU may keep resident and the budget Ollama fits models against (its
    # "Metal total").  A cap INSIDE RAM, unlike gpu_total_gb, which is memory
    # beside it -- never add the two.  0.0 = not reported (any other platform,
    # Metal unavailable, an older agent).  See common/gpu_memory.metal_working_set_gb.
    gpu_working_set_gb: float = 0.0


class ThermalMetrics(BaseModel):
    """Thermal state reported by the node agent. See ``ThermalState``."""

    state: ThermalState = ThermalState.UNKNOWN
    # When ``state == NOMINAL`` or ``WARNING`` on Linux we can include the
    # peak package/core temp that drove the classification. None elsewhere.
    temperature_c: float | None = None
    # Brief human-readable hint: what driver / source produced this reading.
    # Used by the dashboard tooltip + operator diagnostics. Empty when
    # state == UNKNOWN.
    source: str = ""


class DiskMetrics(BaseModel):
    total_gb: float
    used_gb: float
    available_gb: float


class LoadedModel(BaseModel):
    name: str
    size_gb: float
    requests_active: int = 0
    parameter_size: str = ""  # e.g. "30.5B"
    quantization: str = ""  # e.g. "Q4_K_M"
    context_length: int = 0  # allocated context window
    # Which runner Ollama actually chose for this model -- "llamacpp", or an MLX
    # runner on Apple Silicon.  Ollama 0.40 makes MLX the default there and
    # decides per model via ``IsMLX()``, which is exactly
    # ``ModelFormat == "safetensors"``; `/api/tags` metadata therefore *predicts*
    # the choice (``ModelTagMeta.format``, already used by
    # ``decode_parallelism_for``) while this field reports what was *done*.
    # Keeping both is the point: a divergence means our model of Ollama's
    # selection is wrong, and that model drives decode-parallelism math.
    # "" = not reported (pre-0.40 Ollama, or an older node agent).
    runner: str = ""
    # The manifest digest of the runner serving this name.  An Ollama upgrade can
    # rewrite the digest of an *already resident* model, after which the next
    # request for that name loads the new digest as a SECOND runner -- observed
    # on both models of this fleet on 2026-10-10 (114 GB, then 156 GB, for two
    # logical models, neither ever idling out under KEEP_ALIVE=-1).  Without this
    # field herd cannot tell two runners for one name apart, which makes "the
    # resident context for model M" ambiguous and the num_ctx pin a guess.
    # "" = not reported (older node agent).
    digest: str = ""
    # How much of this model Ollama placed in GPU memory (/api/ps size_vram).
    # What the model takes out of NodeState's GPU pool; the rest of its size is
    # in RAM and already shows in the OS's available memory.  0 = not reported.
    size_vram_gb: float = 0.0

    @property
    def offloaded(self) -> bool:
        """Ollama put part of this model in RAM, so it runs partly on the CPU.

        A model that only part-fits a card serves at a fraction of its speed
        and burns CPU next to whatever else that card runs: moondream at 59%
        CPU beside qwen3-coder:30b on an A10 took about 24 cores and slowed
        the coder (fleet benchmark, 2026-11-21, findings item 31-32).  Not
        offloaded when ``size_vram_gb`` is unreported (0: older agent, or a
        machine with no GPU) or covers the model, as on Apple Silicon.
        """
        return 0 < self.size_vram_gb < 0.9 * self.size_gb


class ModelTagMeta(BaseModel):
    """Per-model metadata from a node's own Ollama ``/api/tags``.

    Carried so the router's ``/api/tags`` can return the same fields Ollama
    does.  Several clients (OllamaKit, which Enchanted and Ollamac use, and
    Reins) decode ``modified_at``, ``digest`` and every ``details`` string as
    *required non-null* — a listing without them fails to decode entirely, so
    the whole model picker comes up empty.

    Every field is a non-null string (``families`` a list) because that is
    the contract those clients enforce; the Ollama client coerces Ollama's own
    occasional ``null`` (e.g. ``families`` on some models) to the empty value.
    """

    modified_at: str = ""
    digest: str = ""
    format: str = ""
    family: str = ""
    families: list[str] = Field(default_factory=list)
    parameter_size: str = ""
    quantization_level: str = ""
    parent_model: str = ""
    # Ollama's own per-model capabilities ("completion", "embedding",
    # "thinking", "vision", "decision", ...).  Ollama 0.33.x under-reports
    # these in /api/tags (gemma3:27b listed ["completion"] while /api/show
    # said ["completion", "vision"]; fixed in 0.34.1), so treat an *absent*
    # entry as unknown, never as "no" — see ``model_has_capability``.
    capabilities: list[str] = Field(default_factory=list)


class ProcessMemoryEntry(BaseModel):
    """One child process herd spawned, and what it is holding."""

    pid: int = 0
    # Role rather than process name: the transcription server reports as
    # "Python" and the mlx children as "python3.14", so the name tells an
    # operator nothing.  Derived from the full argv.
    role: str = ""
    footprint_gb: float = 0.0
    peak_gb: float = 0.0
    rss_gb: float = 0.0


class ProcessMemory(BaseModel):
    """What herd's own processes are holding -- the thing herd never measured.

    When the native embedding server held 28 GB in one node agent there was no
    recorded number anywhere to show it, because heartbeats carry *system*
    memory and on a large box that is dominated by Ollama's resident weights.

    ``peak_gb`` is the diagnostic field.  ONNX Runtime keeps the high-water mark
    of the largest run a process ever does, so one oversized request raises the
    process's memory permanently and the *current* figure then looks innocent.
    Reported in footprint rather than RSS because **RSS is what hid the original
    28 GB**; ``rss_gb`` is kept as the portable floor off macOS.

    Children are separate from the agent's own numbers on purpose: two
    ``mlx_lm.server`` processes at 17 GB each are legitimate model weights and
    would swamp any combined total.  The embedding servers are *not* here --
    they are asyncio tasks inside the agent, so their arenas land in
    ``footprint_gb``/``peak_gb``.  Older agents send nothing and every field
    defaults to 0.
    """

    footprint_gb: float = 0.0
    peak_gb: float = 0.0
    rss_gb: float = 0.0
    children_footprint_gb: float = 0.0
    children_peak_gb: float = 0.0
    children: list[ProcessMemoryEntry] = Field(default_factory=list)


class BackendClient(BaseModel):
    """A process other than herd holding an open connection to a node's Ollama.

    Populated by ``node/backend_clients.py``.  Its reason for existing is that
    a co-tenant on ``:11434`` silently invalidates every scheduling signal herd
    has while leaving every herd-side metric looking healthy -- see the
    2026-08-23 entry in ``docs/observations.md``.  Older node agents never send
    this, and an empty list means "nothing seen", which is also what a probe
    that could not run reports; the router only ever alerts on a positive
    sighting, so a blind node is a missed detection and never a false alarm.
    """

    # 0 for an off-box client: its socket lives on its own machine, so all this
    # node can see is Ollama's server end and there is no local process to name.
    pid: int = 0
    process: str = ""
    # Full argv, truncated.  Not the process name: a Node daemon's name is just
    # `process.title` and in the 2026-08 incident it matched an unrelated
    # project folder, which is what made the culprit hard to find.
    cmdline: str = ""
    # Remote address, set only when ``pid`` is 0.  The router is excluded before
    # this is populated -- it proxies to each node's Ollama over the LAN and is
    # the one legitimate remote client.
    peer: str = ""
    connections: int = 1
    loopback: bool = True


class OllamaMetrics(BaseModel):
    models_loaded: list[LoadedModel] = Field(default_factory=list)
    models_available: list[str] = Field(default_factory=list)
    # ``/api/tags`` metadata per available model (digest, modified_at, details).
    # ~270 bytes per model — 13.6 KB for a 50-model node, 15x the rest of this
    # object — so it is sent only when it changes (or once a minute as a
    # refresh), not every 5 s heartbeat.  ``None`` means "not sent this time,
    # keep what you have"; the registry carries the previous value forward.
    # Older agents never send it and the router synthesizes non-null defaults.
    models_available_meta: dict[str, ModelTagMeta] | None = None
    # True on-disk size in GB per available model, straight from /api/tags.
    # Optional by design: older node agents don't send it and the server falls
    # back to name-heuristic guessing, so a mixed-version fleet still works.
    # Without this the server had to guess sizes from model names — a guess
    # that defaulted to 10 GB and called a 290 GB model "10 GB", defeating the
    # preloader's memory gate entirely (2026-07-17 thrash loop).
    models_available_sizes: dict[str, float] = Field(default_factory=dict)
    # The node's OLLAMA_MAX_LOADED_MODELS, so the router stops hardcoding a
    # hot-model cap it can't actually know.  0 = not reported (older agent, or
    # the var isn't set) → the router falls back to Ollama's documented default.
    # Measured 2026-07-17 on Ollama 0.32.1: with this set to 10 we observed 4
    # concurrent residents, disproving the long-documented "hardcoded 3-model
    # cap on macOS" that `free_slots` was built on.
    max_loaded_models: int = 0
    # The node's OLLAMA_NUM_PARALLEL — how many requests Ollama will decode
    # concurrently for one model.  The router caps queue concurrency at this,
    # because anything beyond it queues *inside* Ollama where herd can neither
    # see, reorder nor reject it.  0 = not reported → fall back to Ollama's
    # documented default of 1 rather than guessing high.
    num_parallel: int = 0
    requests_active: int = 0
    # Ollama's own version, from /api/version.  Reported so the fleet can
    # answer "which runtimes are out there?" before a version-gated model or a
    # behaviour change lands -- e.g. muse-glimmer:30b needs >= 0.32.7, and
    # 0.32.10 changed the default repeat_penalty.  Empty = not reported (older
    # agent, or Ollama unreachable at collection time).
    version: str = ""
    # Processes other than herd with open connections to this node's Ollama.
    # Empty = none seen (or the probe could not run -- the two are deliberately
    # indistinguishable, because the router only alerts on a positive sighting).
    # Probed at most once a minute; an lsof per 5 s heartbeat is not worth it.
    backend_clients: list[BackendClient] = Field(default_factory=list)


class CapacityMetrics(BaseModel):
    """Adaptive capacity state from the node's capacity learner.

    Two separate things, deliberately: ``ceiling_gb`` is memory (how much of
    this machine a model *load* may use, ``NodeState.memory_for_load_gb``),
    and ``slot_cap`` is back-off (how many requests may run at once while the
    owner is busy).  The back-off used to ride on the memory ceiling by
    accident of arithmetic, and vanished for resident models when the memory
    calculation was corrected (``6dbf115``).
    """

    mode: str = "full"
    ceiling_gb: float = 0.0
    availability_score: float = 1.0
    reason: str = ""
    override_active: bool = False
    learning_confidence: float = 0.0
    days_observed: int = 0

    def slot_cap(self, backend_limit: int) -> int:
        """At most how many requests may run at once on this node, given the
        ``backend_limit`` Ollama admits: all of them at full or high
        availability, half in the learned-medium band, one in learned-low.

        Keyed on the learner's own ``CapacityMode`` (its bands live in
        ``CapacityLearner._availability_to_ceiling``), so the router and the
        node read one table.  ``paused`` and ``bootstrap`` never get here: the
        scorer eliminates those nodes.
        """
        if backend_limit <= 1:
            return max(1, backend_limit)
        if self.mode == "learned_low":
            return 1
        if self.mode == "learned_medium":
            return max(1, backend_limit // 2)
        return backend_limit


class ImageModel(BaseModel):
    """An image generation model available on a node."""

    name: str  # e.g. "z-image-turbo", "flux-dev"
    binary: str  # e.g. "mflux-generate-z-image-turbo"


class ImageMetrics(BaseModel):
    """Image generation capabilities reported by a node."""

    models_available: list[ImageModel] = Field(default_factory=list)
    generating: bool = False


class TranscriptionModel(BaseModel):
    """A speech-to-text model available on a node."""

    name: str  # e.g. "qwen3-asr-0.6b", "qwen3-asr-1.7b"
    binary: str  # e.g. "mlx-qwen3-asr"


class TranscriptionMetrics(BaseModel):
    """Speech-to-text capabilities reported by a node."""

    models_available: list[TranscriptionModel] = Field(default_factory=list)
    transcribing: bool = False


class VisionEmbeddingModel(BaseModel):
    """A vision embedding model available on a node (CLIP, DINOv2, SigLIP)."""

    name: str  # e.g. "dinov2-vit-s14", "clip-vit-b32"
    runtime: str  # "mlx" or "onnx"
    dimensions: int  # 384, 768, or 512


class VisionEmbeddingMetrics(BaseModel):
    """Vision embedding capabilities reported by a node."""

    models_available: list[VisionEmbeddingModel] = Field(default_factory=list)
    processing: bool = False


class TextEmbeddingModel(BaseModel):
    """A text embedding model available on a node via the native fastembed backend."""

    name: str  # e.g. "nomic-embed-text"
    dimensions: int  # e.g. 768 (0 for a reranker, which emits scores, not vectors)
    cached: bool  # model weights present on disk
    # "embed" or "rerank".  Defaulted so heartbeats from older agents, which
    # only ever reported embedders, still validate unchanged.
    kind: str = "embed"


class TextEmbeddingMetrics(BaseModel):
    """Text embedding capabilities reported by a node."""

    models_available: list[TextEmbeddingModel] = Field(default_factory=list)
    processing: bool = False


class MlxServerInfo(BaseModel):
    """One mlx_lm.server subprocess on a node, reported in the heartbeat.

    The router uses this to build a ``{model_id: node_url+port}`` map for
    the MLX proxy so multi-server multi-node routing Just Works.

    ``status`` values:
      - "healthy"         — /v1/models returned 200 at the last check
      - "starting"        — spawned, waiting for first healthy response
      - "unhealthy"       — running but not responding (restart in progress)
      - "memory_blocked"  — skipped at start due to psutil memory gate
      - "stopped"         — terminated or never started
    """

    port: int
    model: str
    status: str
    status_reason: str = ""
    kv_bits: int = 0
    # The context window this server loaded, or None for "cannot be known".
    #
    # None is the honest value and is the expected one today: mlx_lm.server is
    # OpenAI-native, so herd cannot set a window per request, and the server
    # exposes no endpoint reporting the one it launched with.  A 0 here would
    # read as a real zero-length window; None says "we could not ask", which is
    # the same convention OllamaMetrics.backend_clients uses for "none seen or
    # could not look".  Populated if a future mlx_lm ever reports it.
    # See docs/plans/context-window-blindness.md.
    context_length: int | None = None
    model_size_gb: float = 0.0
    last_ok_ts: float = 0.0
    # Distributed execution (multi-node via mlx.launch).  Defaults keep the
    # model back-compatible with heartbeats from agents that predate these.
    distributed: bool = False
    backend: str = ""  # ring / jaccl / mpi (empty = standalone)
    node_count: int = 1  # hosts this server spans (0 = unknown)


class HeartbeatPayload(BaseModel):
    node_id: str
    # Detected by the node (see collector._detect_arch).  Defaulted to
    # "apple_silicon" historically, which meant every Linux/NVIDIA node
    # reported Apple hardware because nothing ever set it (issue #1).
    # "unknown" is honest; a wrong arch feeds device-aware scoring.
    arch: str = "unknown"
    timestamp: float = Field(default_factory=time.time)
    cpu: CpuMetrics
    memory: MemoryMetrics
    # Thermal signal. Default UNKNOWN so older node agents that predate
    # this field round-trip cleanly; the dashboard falls back to the
    # CPU>=95% proxy when state is unknown.
    thermal: ThermalMetrics = Field(default_factory=ThermalMetrics)
    disk: DiskMetrics | None = None
    ollama: OllamaMetrics
    ollama_host: str = "http://localhost:11434"
    lan_ip: str = ""
    draining: bool = False
    capacity: CapacityMetrics | None = None
    agent_version: str = ""
    # What herd's OWN processes are holding.  Separate from `memory`, which is
    # system-wide and on a large box is dominated by Ollama's resident weights
    # -- that is precisely why a 28 GB leak in this agent left no trace anywhere
    # (docs/issues.md, 2026-10-02).  Empty on older agents.
    process_memory: ProcessMemory = Field(default_factory=ProcessMemory)
    # Installed mlx-lm version, empty when MLX isn't in use.  Reported so the
    # fleet can see which MLX runtimes are out there before a model that needs
    # a newer one lands -- the same question ollama_version answers for GGUF.
    mlx_version: str = ""
    image: ImageMetrics | None = None
    image_port: int = 0
    transcription: TranscriptionMetrics | None = None
    transcription_port: int = 0
    # Vision embedding capabilities (CLIP, DINOv2, SigLIP)
    vision_embedding: VisionEmbeddingMetrics | None = None
    vision_embedding_port: int = 0
    # Backend-availability split: separate "we can serve vision embeddings"
    # from "we have weights cached on disk."  Lets the health engine fire
    # ``vision_backend_missing`` when the operator has cached weights but
    # forgot ``uv sync --extra embedding``.  Empty dict on older agents.
    vision_embedding_status: dict = Field(default_factory=dict)
    # Native text embedding backend (fastembed, port ollama_port+5 = 11439).
    # Runs independently of Ollama — embed requests never consume LLM slots.
    # Same two-field status pattern as vision_embedding_status.
    text_embedding: TextEmbeddingMetrics | None = None
    text_embedding_port: int = 0
    text_embedding_status: dict = Field(default_factory=dict)
    # Connection health: failures since last successful heartbeat
    connection_failures: int = 0
    connection_failures_total: int = 0  # Total since agent start
    # Hardware identity — used for device-aware scoring.  ``chip`` is the raw
    # string from the OS (e.g. "Apple M3 Ultra"); ``memory_bandwidth_gbps``
    # comes from hardware_lookup.resolve_bandwidth().  Both are optional —
    # older agents will report them as empty / 0, and the router falls back
    # to memory-tier heuristics.  See docs/plans/device-aware-scoring.md.
    chip: str = ""
    memory_bandwidth_gbps: float = 0.0
    # Multi-MLX-server support.  Empty list ⇒ node has no MLX servers
    # configured, or is running an older agent.  See
    # ``docs/issues/multi-mlx-server-support.md``.  The bind host that the
    # servers listen on is reported separately so the router can construct
    # LAN-reachable URLs even when the node's local bind differs from its
    # LAN IP.
    mlx_servers: list[MlxServerInfo] = Field(default_factory=list)
    mlx_bind_host: str = "127.0.0.1"


class HardwareProfile(BaseModel):
    node_id: str
    # Detected by the node (see collector._detect_arch).  Defaulted to
    # "apple_silicon" historically, which meant every Linux/NVIDIA node
    # reported Apple hardware because nothing ever set it (issue #1).
    # "unknown" is honest; a wrong arch feeds device-aware scoring.
    arch: str = "unknown"
    chip: str = ""
    cores_physical: int = 0
    memory_total_gb: float = 0.0
    # Unified-memory / GPU memory bandwidth in GB/s.  0 means unknown — the
    # scorer falls back to memory-tier heuristics.  Populated by the collector
    # via ``hardware_lookup.resolve_bandwidth(chip)`` on startup.
    memory_bandwidth_gbps: float = 0.0
    # No ollama_host here: the backend address is ``NodeState.ollama_base_url``,
    # rebuilt from every heartbeat.  A copy taken at registration kept a node's
    # first address after its Ollama moved.


class NodeState(BaseModel):
    node_id: str
    status: NodeStatus = NodeStatus.ONLINE
    hardware: HardwareProfile
    last_heartbeat: float = 0.0
    missed_heartbeats: int = 0
    cpu: CpuMetrics | None = None
    memory: MemoryMetrics | None = None
    thermal: ThermalMetrics | None = None
    disk: DiskMetrics | None = None
    ollama: OllamaMetrics | None = None
    ollama_base_url: str = "http://localhost:11434"
    # Track when models were last unloaded for warm-tier scoring
    model_unloaded_at: dict[str, float] = Field(default_factory=dict)
    # Adaptive capacity from the node's capacity learner
    capacity: CapacityMetrics | None = None
    # Software version reported by the node agent
    agent_version: str = ""
    # Mirrors the heartbeat field.  This class assigns field by field in
    # registry.update_from_heartbeat, so a new heartbeat field is invisible
    # to the router until it is listed in BOTH places -- mlx_version shipped
    # empty in the telemetry device row for exactly this reason.
    process_memory: ProcessMemory = Field(default_factory=ProcessMemory)
    # Installed mlx-lm version, empty when MLX isn't in use.  Reported so the
    # fleet can see which MLX runtimes are out there before a model that needs
    # a newer one lands -- the same question ollama_version answers for GGUF.
    mlx_version: str = ""
    # Image generation capabilities
    image: ImageMetrics | None = None
    # Port for image generation server on this node
    image_port: int = 0
    # Speech-to-text capabilities
    transcription: TranscriptionMetrics | None = None
    # Port for transcription server on this node
    transcription_port: int = 0
    # Vision embedding capabilities (CLIP, DINOv2, SigLIP)
    vision_embedding: VisionEmbeddingMetrics | None = None
    # Port for vision embedding server on this node
    vision_embedding_port: int = 0
    # Backend-availability split (mirrored from heartbeat) so the health
    # engine can fire ``vision_backend_missing`` when weights are cached
    # but onnxruntime isn't installed.
    vision_embedding_status: dict = Field(default_factory=dict)
    # Native text embedding backend (fastembed, port ollama_port+5 = 11439)
    text_embedding: TextEmbeddingMetrics | None = None
    text_embedding_port: int = 0
    text_embedding_status: dict = Field(default_factory=dict)
    # Connection health from node agent
    connection_failures: int = 0  # Failures since last successful heartbeat
    connection_failures_total: int = 0  # Total since agent start
    # Multi-MLX-server state mirrored from heartbeat.  Empty list for nodes
    # without MLX configured (or older agents that predate this field).
    mlx_servers: list[MlxServerInfo] = Field(default_factory=list)
    mlx_bind_host: str = "127.0.0.1"
    # When the node was stopped on purpose: it drained (herd-node shut down
    # cleanly) or an operator marked it stopped.  The node stays OFFLINE for
    # routing; this only tells health and the dashboard that nobody needs to
    # be told.  Cleared by the node's next heartbeat (issue #11).
    stopped_at: float | None = None

    def model_memory_available_gb(self) -> float:
        """Memory a model can still be loaded into on this node, in GB.

        The OS's available RAM plus the GPU memory it does not count
        (``memory.gpu_total_gb``) less what loaded models already hold there
        (each one's ``size_vram_gb``).  Only "will a model fit" decisions use
        this; everything that describes RAM keeps reading ``memory``.

        Without the GPU term an AMD APU with a large BIOS carve-out (160 GB of
        an EVO-X5 Pro's 192 GB) was judged on the ~30 GB Linux reports, and
        every model larger than that was refused although Ollama runs it
        (issue #9).
        """
        if not self.memory:
            return 0.0
        return self.memory.available_gb + self.gpu_memory_free_gb()

    def fit_budget(self) -> tuple[float, float]:
        """``(total, free_without_evicting)``: the one answer to "how much may a
        model load use here", for every fit decision (the scorer's gate and
        eviction charge, the preloader, the rebalancer's pre-warm guard).

        * **total** -- what a load may use if Ollama evicts what it must:
          memory available for models plus what the loaded models hold.
        * **free without evicting** -- the free GPU memory on a GPU node (Ollama
          evicts rather than spill to RAM), available RAM on unified memory.

        Both are capped, the same way, by:

        * **Metal's working set** (``memory.gpu_working_set_gb``) on Apple
          Silicon: the most of RAM the GPU may keep resident, and the budget
          Ollama itself fits models against.  Judged by available RAM, a 24 GB
          M4 (17.8 GiB working set) took a third model, went into swap and
          answered empty streams for ten minutes (run 6).
        * **The capacity ceiling**, which caps the *total* a node gives models,
          so what is free under it is the ceiling less what is loaded.

        Leaving the loaded models out of ``total`` made the gate a no-eviction
        rule on unified memory, where available RAM already excludes them: two
        idle models on a 24 GB Mac refused a third that evicting either would
        have fitted (run 6).  Whether evicting is worth it is scored
        (``Scorer._score_eviction``).
        """
        if not self.memory:
            return 0.0, 0.0
        loaded = sum(m.size_gb for m in self.ollama.models_loaded) if self.ollama else 0.0
        total = self.model_memory_available_gb() + loaded
        on_gpu = self.memory.gpu_total_gb > 0
        free = self.gpu_memory_free_gb() if on_gpu else self.memory.available_gb
        caps = []
        if not on_gpu and self.memory.gpu_working_set_gb > 0:
            caps.append(self.memory.gpu_working_set_gb)
        if self.capacity and self.capacity.ceiling_gb > 0:
            caps.append(self.capacity.ceiling_gb)
        for cap in caps:
            total = min(total, cap)
            free = min(free, max(0.0, cap - loaded))
        return total, free

    def memory_for_load_gb(self) -> float:
        """What a model load may use here if Ollama evicts what it must: the
        "can it run here at all" gate (``fit_budget``)."""
        return self.fit_budget()[0]

    def memory_free_without_evicting_gb(self) -> float:
        """What a load can use before Ollama evicts a resident model
        (``fit_budget``)."""
        return self.fit_budget()[1]

    def model_capacity_gb(self) -> float:
        """The most one model could ever occupy here: the GPU's memory on a GPU
        node, Metal's working set on Apple Silicon when reported, else RAM."""
        if not self.memory:
            return 0.0
        if self.memory.gpu_total_gb > 0:
            return self.memory.gpu_total_gb
        if self.memory.gpu_working_set_gb > 0:
            return self.memory.gpu_working_set_gb
        return self.memory.total_gb

    def gpu_memory_free_gb(self) -> float:
        """Free GPU memory outside RAM.  Detected: the devices' own measured
        use, which also counts other programs on the GPU.  Declared by hand:
        what Ollama's loaded models hold there (``size_vram``), the only use
        herd can see."""
        if not self.memory or self.memory.gpu_total_gb <= 0:
            return 0.0
        if self.memory.gpu_source == "detected":
            used = self.memory.gpu_used_gb
        else:
            used = sum(m.size_vram_gb for m in self.ollama.models_loaded) if self.ollama else 0.0
        return max(0.0, self.memory.gpu_total_gb - used)
