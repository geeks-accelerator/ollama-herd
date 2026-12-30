"""Scoring Engine — ranks candidate nodes for routing decisions."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection

from fleet_manager.models.config import ServerSettings
from fleet_manager.models.node import MemoryPressure, NodeState, NodeStatus
from fleet_manager.models.request import RoutingResult
from fleet_manager.server.backend_failures import BackendFailureMemory
from fleet_manager.server.model_knowledge import classify_model, lookup_model
from fleet_manager.server.registry import NodeRegistry
from fleet_manager.server.serializers import (
    distinct_resident_models,
    hot_model_cap_for,
    model_resident_on_node,
)

logger = logging.getLogger(__name__)

WARM_WINDOW_SECONDS = 1800  # 30 minutes


def _json_chars(value) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


class ScoringEngine:
    def __init__(
        self,
        settings: ServerSettings,
        registry: NodeRegistry,
        latency_store=None,
        sessions=None,
    ):
        self._s = settings
        self._registry = registry
        self._latency_store = latency_store
        # SessionAffinityTracker, or None to disable signal 8 entirely — which
        # is what every existing caller that doesn't pass one gets, so the
        # scorer behaves exactly as before unless a session is threaded through.
        self._sessions = sessions
        # Backends that keep failing before their first chunk.  Written by the
        # retry loop in StreamingProxy; such a node is used only when nothing
        # else is left (``_prefer``).
        self.failures = BackendFailureMemory()

    def score_request(
        self,
        model: str,
        queue_depths: dict[str, int],
        estimated_tokens: int = 0,
        session_key: str = "",
        prefix_key: str = "",
        excluded: Collection[str] = (),
    ) -> list[RoutingResult]:
        """
        Score all candidate nodes for a model request.
        Returns ranked list (highest score first), empty if no candidates survive.

        ``excluded`` are nodes this request already failed on (the retry loop):
        removed in ``_eliminate`` with the other hard filters, so every filter
        after it, the stranding one included, sees only what is really left.
        """
        candidates = self._eliminate(model, excluded)
        if not candidates:
            return []

        results = []
        stranding: set[str] = set()
        for node in candidates:
            breakdown = {}

            # What loading the model here would push out of memory, if anything.
            # Thermal and memory fit both depend on it: a "warm" model that only
            # fits by evicting another is a cold load with an eviction.
            s0, strands = self._score_eviction(node, model, queue_depths)
            breakdown["eviction"] = s0
            if strands:
                stranding.add(node.node_id)

            queue_key = f"{node.node_id}:{model}"
            depth = queue_depths.get(queue_key, 0)

            # Herd has already sent this model here to load and the load is
            # under way (``QueueDepths.loading``): join it rather than start a
            # second one, and a second eviction, on another node.  Concurrent
            # requests for a model with no home each scored the load as a
            # fresh eviction and sprayed loads across every node.  Only a load
            # under way, not any depth: requests merely queued here kept a
            # churning node winning while a second card sat idle (findings
            # item 30).  The eviction stays in the breakdown: the queue reads
            # it to give the load its turn (``QueueManager._must_wait``).
            loading = getattr(queue_depths, "loading", frozenset())
            joins = -s0 if queue_key in loading and s0 < 0 else 0.0
            breakdown["joins_load"] = joins

            s1 = self._score_thermal(node, model, evicts=s0 < 0)
            breakdown["thermal"] = s1

            s2 = self._score_memory_fit(node, model)
            breakdown["memory_fit"] = s2

            s3 = self._score_queue_depth(depth, node=node, queue_depths=queue_depths)
            breakdown["queue_depth"] = s3

            # Work for *other* models on this node.  Every model on a node
            # decodes from the same memory bandwidth, so a node serving three
            # models is busy even when this model's own queue is empty.  Per
            # model only, two M4s ran 11 streams on one and 5 on the other with
            # three models hot on both (run 6 video), and streams on the busy
            # one crawled at 6-10 tok/s.
            other = sum(
                d
                for k, d in queue_depths.items()
                if k.startswith(f"{node.node_id}:") and k != queue_key
            )
            s3o = (
                self.OTHER_MODEL_LOAD_WEIGHT
                * self._score_queue_depth(other, node=node, queue_depths=queue_depths)
                if other
                else 0.0
            )
            breakdown["node_load"] = s3o

            s4 = self._score_wait_time(node, model, depth)
            breakdown["wait_time"] = s4

            s5 = self._score_role_affinity(node, model)
            breakdown["role_affinity"] = s5

            s6 = self._score_availability_trend(node)
            breakdown["availability_trend"] = s6

            s7 = self._score_context_fit(node, model, estimated_tokens)
            breakdown["context_fit"] = s7

            s8 = self._score_session_affinity(node, session_key, depth, model, estimated_tokens)
            breakdown["session_affinity"] = s8
            # Second tier of signal 8, only when this conversation has no pin
            # here: a node already holding the same system prompt + tools.
            s8p = (
                0.0
                if s8
                else self._score_prefix_affinity(node, prefix_key, depth, model, estimated_tokens)
            )
            breakdown["prefix_affinity"] = s8p

            total = s0 + joins + s1 + s2 + s3 + s3o + s4 + s5 + s6 + s7 + s8 + s8p
            breakdown["total"] = total
            self._mark_failing(breakdown, node, model)

            results.append(
                RoutingResult(
                    node_id=node.node_id,
                    queue_key=queue_key,
                    score=total,
                    scores_breakdown=breakdown,
                )
            )

        # Nodes to use only when nothing else is left, in order (``_prefer``):
        # a backend failing every request before its first chunk, a node in
        # critical memory pressure while another holds the model, and a node
        # whose load would strand a model no other node can hold.  The last:
        # as a charge alone it was outweighed -- a queue penalty or two sent
        # qwen3-coder:30b to the 48 GB card, evicting the 35 GB model no other
        # node could hold.
        results = self._prefer(results, self._failing_nodes(results, model))
        results = self._prefer(results, self._critical_nodes(results, model))
        results = self._prefer(results, stranding)

        results.sort(key=lambda r: r.score, reverse=True)

        if results:
            winner = results[0]
            logger.info(
                f"Routing {model} → {winner.node_id} "
                f"(score={winner.score:.0f}: "
                f"thermal={winner.scores_breakdown.get('thermal', 0):.0f}, "
                f"mem={winner.scores_breakdown.get('memory_fit', 0):.0f}, "
                f"queue={winner.scores_breakdown.get('queue_depth', 0):.0f}, "
                f"node_load={winner.scores_breakdown.get('node_load', 0):.0f}, "
                f"wait={winner.scores_breakdown.get('wait_time', 0):.0f}, "
                f"affinity={winner.scores_breakdown.get('role_affinity', 0):.0f}, "
                f"avail={winner.scores_breakdown.get('availability_trend', 0):.0f}, "
                f"ctx={winner.scores_breakdown.get('context_fit', 0):.0f}"
                + (
                    f", evict={winner.scores_breakdown['eviction']:.0f}"
                    if winner.scores_breakdown.get("eviction", 0)
                    else ""
                )
                + (
                    f", joins={winner.scores_breakdown['joins_load']:.0f}"
                    if winner.scores_breakdown.get("joins_load", 0)
                    else ""
                )
                # Only shown when non-zero — most requests have no session, and
                # a permanent "session=0" would be noise. But it must appear
                # whenever it fires, or the printed signals won't sum to the
                # total and the line becomes actively misleading.
                + (
                    f", session={winner.scores_breakdown['session_affinity']:.0f}"
                    if winner.scores_breakdown.get("session_affinity", 0)
                    else ""
                )
                + (", FAILING (only choice)" if winner.scores_breakdown.get("failing") else "")
                + ")"
            )

        return results

    def score_loaded_models(
        self,
        category: str | None,
        queue_depths: dict[str, int],
        estimated_tokens: int = 0,
        exclude_models: list[str] | None = None,
    ) -> list[tuple[RoutingResult, str]]:
        """Score all currently-loaded models, optionally filtered by category.

        Returns [(RoutingResult, model_name), ...] sorted by score descending.
        Only considers models that are HOT (loaded in VRAM).
        """
        exclude = set(exclude_models or [])
        results: list[tuple[RoutingResult, str]] = []

        for node in self._registry.get_all_nodes():
            if node.status == NodeStatus.OFFLINE or not node.ollama:
                continue
            # No memory-pressure elimination here, deliberately.  This function
            # only ever considers models that are already HOT (see the docstring),
            # and serving a resident model allocates no weights -- so under
            # critical pressure these are exactly the requests that are still
            # safe.  Dropping the node here refused them while the cold-load
            # paths that actually consume memory were the real hazard.
            if node.capacity and node.capacity.mode in ("paused", "bootstrap"):
                continue

            for loaded_model in node.ollama.models_loaded:
                if loaded_model.name in exclude:
                    continue

                # Category filter
                if category is not None:
                    model_cat = classify_model(loaded_model.name)
                    spec = lookup_model(loaded_model.name)
                    secondary = [c.value for c in spec.secondary_categories] if spec else []
                    if model_cat.value != category and category not in secondary:
                        continue

                # Score using existing 7-signal pipeline
                model = loaded_model.name
                queue_key = f"{node.node_id}:{model}"
                depth = queue_depths.get(queue_key, 0)
                breakdown = {
                    "thermal": self._score_thermal(node, model),
                    "memory_fit": self._score_memory_fit(node, model),
                    "queue_depth": self._score_queue_depth(
                        depth, node=node, queue_depths=queue_depths
                    ),
                    "wait_time": self._score_wait_time(node, model, depth),
                    "role_affinity": self._score_role_affinity(node, model),
                    "availability_trend": self._score_availability_trend(node),
                    "context_fit": self._score_context_fit(node, model, estimated_tokens),
                }

                total = sum(breakdown.values())

                # Quality boost: prefer bigger/better models as compensation
                spec = lookup_model(model)
                if spec:
                    quality_bonus = spec.benchmarks.quality_score * 0.3
                    total += quality_bonus
                    breakdown["quality_bonus"] = quality_bonus

                breakdown["total"] = total
                self._mark_failing(breakdown, node, model)
                result = RoutingResult(
                    node_id=node.node_id,
                    queue_key=queue_key,
                    score=total,
                    scores_breakdown=breakdown,
                )
                results.append((result, model))

        # The same "only if nothing else is left" rules as score_request, per
        # node:model: a failing backend, and a node in critical pressure while
        # another node holds the same model.  Substitution must not hand a
        # request to a broken or swapping copy when a healthy one is loaded.
        avoid: set[int] = set()
        for flagged in (
            {i for i, (r, _) in enumerate(results) if r.scores_breakdown.get("failing")},
            self._critical_entries(results),
        ):
            if flagged and len(flagged | avoid) < len(results):
                avoid |= flagged
        results = [entry for i, entry in enumerate(results) if i not in avoid]
        results.sort(key=lambda r: r[0].score, reverse=True)
        return results

    # -- "use only when nothing else is left" -------------------------------

    @staticmethod
    def _prefer(results: list[RoutingResult], avoid: Collection[str]) -> list[RoutingResult]:
        """``results`` without the nodes in ``avoid``, unless that leaves none.

        The one rule for a node that may serve but should not while another
        can: it is never refused outright, so a fleet whose only candidate is
        failing, swapping or stranding still gets an answer from it.
        """
        if not avoid:
            return results
        kept = [r for r in results if r.node_id not in avoid]
        return kept or results

    def _failing_nodes(self, results: list[RoutingResult], model: str) -> set[str]:
        return {r.node_id for r in results if self.failures.is_failing(r.node_id, model)}

    def _critical_nodes(self, results: list[RoutingResult], model: str) -> set[str]:
        """Nodes in critical memory pressure, when another candidate not in
        critical pressure holds ``model`` resident.

        Critical pressure already withholds cold loads (``_eliminate``), so a
        critical node here holds the model.  Sending it more decode work while
        a healthy copy exists kept a swapping 24 GB Mac answering empty streams
        for ten minutes (run 6).  A cold node that would have to load the model
        is not an alternative: that load is the very thing the pressure warns
        about, so with no healthy resident copy the critical node still serves.
        """
        critical: set[str] = set()
        healthy_copy = False
        for r in results:
            node = self._registry.get_node(r.node_id)
            if node is None:
                continue
            if node.memory and node.memory.pressure == MemoryPressure.CRITICAL:
                critical.add(r.node_id)
            elif model_resident_on_node(model, node):
                healthy_copy = True
        return critical if healthy_copy else set()

    def _critical_entries(self, results: list[tuple[RoutingResult, str]]) -> set[int]:
        """``_critical_nodes`` for auto-routing's (result, model) entries: the
        indexes of entries on a critical node when another entry serves the
        same model from a node that is not critical."""
        critical: dict[str, set[int]] = {}
        healthy: set[str] = set()
        for i, (r, model) in enumerate(results):
            node = self._registry.get_node(r.node_id)
            if node and node.memory and node.memory.pressure == MemoryPressure.CRITICAL:
                critical.setdefault(model, set()).add(i)
            else:
                healthy.add(model)
        return {i for model, idx in critical.items() if model in healthy for i in idx}

    def _mark_failing(self, breakdown: dict, node: NodeState, model: str) -> None:
        """Flag a failing backend in the breakdown (not a score: ``_prefer``
        acts on it), so the routing log and the only-choice case say so."""
        if self.failures.is_failing(node.node_id, model):
            breakdown["failing"] = 1.0

    def _eliminate(self, model: str, excluded: Collection[str] = ()) -> list[NodeState]:
        """Stage 1: hard elimination — remove nodes that cannot serve the request."""
        survivors = []
        all_nodes = self._registry.get_all_nodes()
        for node in all_nodes:
            if node.node_id in excluded:
                logger.debug(f"Eliminated {node.node_id}: already failed this request")
                continue
            if node.status == NodeStatus.OFFLINE:
                logger.debug(f"Eliminated {node.node_id}: offline")
                continue
            if node.ollama is None:
                logger.debug(f"Eliminated {node.node_id}: no Ollama state")
                continue
            # Critical memory pressure withholds *cold loads*, not service.
            #
            # Eliminating unconditionally made a tight node a dead node: on a
            # one-node fleet it left no candidates, so every request 503'd.  And
            # it bought nothing, because refusing a request frees no memory --
            # the memory is held by Ollama's resident weights, not by herd's
            # queue.  What refusal does prevent is loading something NEW, which
            # on this fleet means a 66 GB cold load landing on a machine already
            # in trouble.  So: keep serving what is resident, refuse what is not.
            #
            # This path had never executed on macOS before 2026-10-02 --
            # ``_get_memory_pressure_darwin`` always returned NORMAL -- so the
            # blanket version was never observed in production on herd's primary
            # platform.  See docs/issues.md.
            if (
                node.memory
                and node.memory.pressure == MemoryPressure.CRITICAL
                and not model_resident_on_node(model, node)
            ):
                logger.debug(
                    f"Eliminated {node.node_id}: critical memory pressure and "
                    f"{model} is not resident (cold load withheld)"
                )
                continue

            # Capacity-aware elimination: nodes in hard-pause or bootstrap mode
            if node.capacity:
                if node.capacity.mode == "paused":
                    logger.debug(
                        f"Eliminated {node.node_id}: capacity paused "
                        f"(reason={node.capacity.reason})"
                    )
                    continue
                if node.capacity.mode == "bootstrap":
                    logger.debug(f"Eliminated {node.node_id}: in bootstrap observation period")
                    continue
                if node.capacity.availability_score < 0.2:
                    logger.debug(
                        f"Eliminated {node.node_id}: availability score too low "
                        f"({node.capacity.availability_score:.2f})"
                    )
                    continue

            loaded_names = [m.name for m in node.ollama.models_loaded]
            if model not in loaded_names and model not in node.ollama.models_available:
                logger.debug(f"Eliminated {node.node_id}: model '{model}' not available")
                continue

            # Check memory can fit if model needs loading
            if model not in loaded_names:
                model_size = self._model_fit_cost_gb(model, node)
                # The hard "can it run here at all" gate: RAM plus GPU memory
                # the OS does not report as RAM (issue #9), capped by the
                # capacity ceiling.  Whether it fits *without evicting* is
                # scored, not gated (_score_eviction).
                available = node.memory_for_load_gb()
                if available < model_size:
                    logger.debug(
                        f"Eliminated {node.node_id}: insufficient memory "
                        f"({available:.1f}GB avail/ceiling < {model_size:.1f}GB needed)"
                    )
                    continue

            survivors.append(node)

        if not survivors and all_nodes:
            logger.warning(f"All {len(all_nodes)} nodes eliminated for model '{model}'")

        return survivors

    def _score_thermal(self, node: NodeState, model: str, evicts: bool = False) -> float:
        """Signal 1: hot (+50), warm/recently unloaded (+30), cold on disk (+10).

        Warm only when loading it back evicts nothing.  Otherwise the node that
        just evicted a model scores best for it, evicts the other one to load
        it, and the two swap on every request: 20 of 20 alternating requests
        did exactly that on one node while a second sat empty (2026-11-20).
        """
        resident = next((m for m in node.ollama.models_loaded if m.name == model), None)
        if resident is not None:
            # Partly on the CPU it is no better than a cold load: a fully resident
            # copy elsewhere should win until its queue is deep, not lose to an
            # empty queue on a card where the model crawls (findings item 32).
            if resident.offloaded:
                return self._s.score_model_cold  # +10
            return self._s.score_model_hot  # +50

        # Warm tier: model was loaded within the last 30 minutes (OS page cache likely hot)
        unloaded_at = node.model_unloaded_at.get(model)
        if not evicts and unloaded_at and (time.time() - unloaded_at) < WARM_WINDOW_SECONDS:
            return self._s.score_model_warm  # +30

        if model in node.ollama.models_available:
            return self._s.score_model_cold  # +10
        return 0.0

    def _score_memory_fit(self, node: NodeState, model: str) -> float:
        """Signal 2: How comfortably does the model fit in available memory?

        Uses the capacity ceiling when available instead of raw available memory,
        so nodes with adaptive capacity limits are scored correctly.
        """
        loaded_names = [m.name for m in node.ollama.models_loaded]
        if model in loaded_names:
            return self._s.score_memory_fit_max

        model_size = self._model_fit_cost_gb(model, node)
        if model_size <= 0 or not node.memory:
            return 0.0

        # Against what the load can use without evicting anything: on a GPU
        # node, free RAM said every model fits on every node, so this signal
        # could not tell an empty card from a full one.
        fit_ratio = node.memory_free_without_evicting_gb() / model_size
        if fit_ratio > 2.0:
            return 20.0
        elif fit_ratio > 1.5:
            return 15.0
        elif fit_ratio > 1.2:
            return 8.0
        elif fit_ratio >= 1.0:
            return 3.0
        return 0.0

    def _score_eviction(
        self, node: NodeState, model: str, queue_depths: dict[str, int]
    ) -> tuple[float, bool]:
        """Signal 0: what loading ``model`` here would push out of memory (<= 0),
        and whether that strands a model no other online node can hold.

        Nothing when it is resident or fits in the memory free without
        evicting (``NodeState.memory_free_without_evicting_gb``) and a model
        slot is free.  Otherwise Ollama evicts resident models until it fits;
        assume the cheapest go first and charge each by how much it is in use,
        in units of the thermal weights, so a node with room always beats one
        that must evict a busy model by more than the warm-to-cold gap:

        - in use now (queued or in flight): hot - cold
        - used recently (preloader usage priority): warm - cold
        - idle: half of warm - cold

        capped at the hot score.
        """
        loaded = distinct_resident_models(node)
        if any(m.name == model for m in loaded):
            return 0.0, False
        cost = self._model_fit_cost_gb(model, node)
        free = node.memory_free_without_evicting_gb()
        slots_full = len(loaded) >= hot_model_cap_for(node)
        if free >= cost and not slots_full:
            return 0.0, False

        from fleet_manager.server import model_preloader

        s = self._s
        on_gpu = bool(node.memory and node.memory.gpu_total_gb > 0)

        others = [
            n for n in self._registry.get_online_nodes() if n.node_id != node.node_id and n.ollama
        ]

        def has_another_home(m) -> bool:
            """Could any other online node hold ``m`` (on its disk, fits its card)?

            Evicting a model that nothing else can hold strands it: its next
            request has to evict something here to load it back.  On a mixed
            fleet that turned the one 48 GB card into a swap loop between a
            35 GB model only it could hold and a 15 GB one the 24 GB cards
            could have taken (2026-11-20 benchmark, run 4).  With no other node
            every eviction is unavoidable, so nothing is stranded.
            """
            if not others:
                return True
            size = m.size_vram_gb or m.size_gb
            for n in others:
                if m.name not in n.ollama.models_available:
                    continue
                if n.model_capacity_gb() >= size:
                    return True
            return False

        def charge(m) -> float:
            if not has_another_home(m):
                return s.score_model_hot
            if queue_depths.get(f"{node.node_id}:{m.name}", 0) > 0:
                return s.score_model_hot - s.score_model_cold
            if model_preloader.get_model_priority(m.name, model_preloader._priority_cache) > 0:
                return s.score_model_warm - s.score_model_cold
            return (s.score_model_warm - s.score_model_cold) / 2

        penalty = 0.0
        strands = False
        need = cost - free
        for m in sorted(loaded, key=charge):
            if need <= 0 and not slots_full:
                break
            penalty += charge(m)
            strands = strands or not has_another_home(m)
            need -= (m.size_vram_gb or m.size_gb) if on_gpu else m.size_gb
            slots_full = False  # one eviction frees one slot
        if need > 0:
            # Memory in use that no resident model accounts for: a model Ollama
            # is loading right now (it is missing from /api/ps until loaded) or
            # another program.  Either is about to be used, so charge it as busy.
            # Mid-swap heartbeats listed nothing while nvidia-smi showed 17 GB
            # in use, and this branch charged 0 (2026-11-20 benchmark, run 2).
            penalty += s.score_model_hot - s.score_model_cold
        return -min(penalty, s.score_model_hot), strands

    def _score_queue_depth(
        self,
        depth: int,
        node: NodeState | None = None,
        queue_depths: dict[str, int] | None = None,
    ) -> float:
        """Signal 3: Penalty for busy queues.

        When ``settings.queue_penalty_bandwidth_normalize`` is enabled and the
        node has known bandwidth, the penalty is scaled down by how much
        faster this node is than the fleet median.  A queue of 4 on an 800
        GB/s Mac Studio (when fleet median is 200 GB/s) is treated like a
        queue of 1 for penalty purposes — so routing doesn't prematurely
        flip away from a fast node that's only superficially busy.
        """
        if depth == 0:
            return 0.0

        normalize = (
            node is not None
            and getattr(self._s, "queue_penalty_bandwidth_normalize", False)
            and node.hardware.memory_bandwidth_gbps > 0
        )
        if normalize:
            median_bw = self._fleet_median_bandwidth()
            if median_bw > 0:
                relative = node.hardware.memory_bandwidth_gbps / median_bw
                relative = max(0.25, min(4.0, relative))  # clamp to sane range
                effective_depth = depth / relative
            else:
                effective_depth = float(depth)
        else:
            effective_depth = float(depth)

        penalty = min(
            self._s.score_queue_depth_max_penalty,
            effective_depth * self._s.score_queue_depth_penalty_per,
        )
        return -penalty

    def _fleet_median_bandwidth(self) -> float:
        """Return the median known bandwidth across online nodes, or 0.

        Used by Signal 3 to set the "baseline" capacity for normalization.
        Cached briefly via the registry's get_all_nodes() — fleet size is
        small so recomputing per scoring pass is fine.
        """
        bws = [
            n.hardware.memory_bandwidth_gbps
            for n in self._registry.get_all_nodes()
            if n.hardware.memory_bandwidth_gbps > 0 and n.status != NodeStatus.OFFLINE
        ]
        if not bws:
            return 0.0
        bws.sort()
        mid = len(bws) // 2
        if len(bws) % 2 == 1:
            return bws[mid]
        return (bws[mid - 1] + bws[mid]) / 2.0

    def _score_wait_time(self, node: NodeState, model: str, depth: int) -> float:
        """Signal 4: Penalty based on estimated wait time.

        Primary source is historical p75 latency from the latency store.
        When that's unavailable (cold fleet, new model), falls back to a
        bandwidth-derived throughput estimate so the first N requests to a
        fresh deployment still route sensibly.
        """
        if depth == 0 or self._latency_store is None:
            return 0.0
        est_wait_s = depth * self._seconds_per_request(node, model)
        penalty = min(self._s.score_wait_time_max_penalty, est_wait_s / 10.0)
        return -penalty

    def _fallback_tokens_per_sec(self, node: NodeState, model: str) -> float:
        """Cold-start throughput estimate before anything is measured: from
        the node's memory bandwidth and the model's size.  Empirically,
        prompt-eval tokens/sec on Apple Silicon scales roughly as bandwidth /
        model size, clamped to a sensible floor."""
        model_size = self._estimate_model_size(model, node)
        bw = node.hardware.memory_bandwidth_gbps
        if bw > 0:
            return max(10.0, bw * 1.2 / max(1.0, model_size / 10.0))
        return max(1.0, 100.0 / max(1.0, model_size))

    def _seconds_per_request(self, node: NodeState, model: str) -> float:
        """How long one request for ``model`` takes on ``node``: the measured
        p75 latency, else the cold-start estimate for a 100-token request."""
        p75_ms = (
            self._latency_store.get_cached_percentile(node.node_id, model)
            if self._latency_store is not None
            else None
        )
        if p75_ms is not None:
            return p75_ms / 1000.0
        return 100.0 / self._fallback_tokens_per_sec(node, model)

    def _reread_seconds(self, node: NodeState, model: str, tokens: int) -> float:
        """What re-reading a ``tokens``-token conversation costs away from the
        node that holds its prefix: ``tokens`` at the measured cold prefill
        rate (``LatencyStore.get_cached_prefill_ms_per_token``), else at the
        cold-start throughput estimate."""
        rate = (
            self._latency_store.get_cached_prefill_ms_per_token(node.node_id, model)
            if self._latency_store is not None
            else None
        )
        if rate is not None:
            return tokens * rate / 1000.0
        return tokens / self._fallback_tokens_per_sec(node, model)

    # Sized to outweigh ordinary jitter between comparable nodes without
    # overpowering a real health signal.  Thermal alone contributes up to 50, so
    # a hot or memory-pressured node still loses to a cool one — which is
    # correct: a warm prefix cache is worth a lot, but not worth routing into a
    # node that is about to throttle.
    SESSION_AFFINITY_BONUS = 20.0

    # Other models' queued and in-flight requests on a node count at half the
    # rate of this model's own (and through the same cap, so at most -15):
    # enough to send a model that is hot on several nodes to the least busy
    # one, too little on its own to justify a cold load.
    OTHER_MODEL_LOAD_WEIGHT = 0.5

    # How fast the affinity bonus decays as the pinned node's queue grows.
    # factor = 1 / (1 + depth / SCALE), so depth 0 -> full bonus, depth 2 ->
    # half, depth 4 -> a third.  Tuned against the queue concurrency cap
    # (min(memory_slots, OLLAMA_NUM_PARALLEL), commonly 4): by the time a node
    # is genuinely saturated the bonus is small enough that an idle peer wins.
    SESSION_AFFINITY_DECAY_SCALE = 2.0

    # A shared system prompt + tools warm on a node is worth less than *this
    # conversation's* full history warm there, so it scores below the session
    # bonus — and through the same decay, which is what stops every client
    # sharing one popular system prompt from piling onto one node.
    PREFIX_AFFINITY_BONUS = 10.0

    def _score_session_affinity(
        self,
        node: NodeState,
        session_key: str,
        depth: int = 0,
        model: str = "",
        estimated_tokens: int = 0,
    ) -> float:
        """Signal 8: keep a conversation on the node holding its warm prefix.

        llama.cpp skips already-processed prompt tokens, so a returning turn can
        cost a few hundred tokens of prefill instead of tens of thousands.  Since
        prefill is the only thing that stalls other requests' decode, this both
        speeds up the session and removes the interference it would otherwise
        inflict on everything else on that node.

        Zero when there is no session, no pin, or the pin has expired — so a
        first turn, a stateless call, and a stale conversation all score exactly
        as they did before this signal existed.
        """
        return self._pin_bonus(
            node, session_key, self.SESSION_AFFINITY_BONUS, depth, model, estimated_tokens
        )

    def _score_prefix_affinity(
        self,
        node: NodeState,
        prefix_key: str,
        depth: int = 0,
        model: str = "",
        estimated_tokens: int = 0,
    ) -> float:
        """Signal 8, second tier: a new conversation whose leading system prompt
        and tools another conversation already warmed on this node.

        Five agents on five machines sending the same ~20K-token system prompt
        each start cold wherever they land; this sends them where that prefix
        already is.  Zero without a prefix key (short prompts don't get one —
        see ``prefix_key_for``), so routing is unchanged for everything else.
        """
        return self._pin_bonus(
            node, prefix_key, self.PREFIX_AFFINITY_BONUS, depth, model, estimated_tokens
        )

    def _pin_bonus(
        self,
        node: NodeState,
        key: str,
        bonus: float,
        depth: int,
        model: str = "",
        estimated_tokens: int = 0,
    ) -> float:
        """``bonus`` if ``key`` is pinned to ``node``, decayed as its queue grows.

        With a token estimate, decayed by what waiting costs against what
        re-reading the conversation elsewhere costs, both in seconds:
        ``reread / (reread + wait)``, full with no wait and half when the two
        are equal.  A depth-only decay gave a long conversation away to save a
        few seconds of queueing and paid 9-11 s to re-read it on the other Mac
        (run 6).  Without an estimate (no tokens known), the depth decay.
        """
        if not key or self._sessions is None:
            return 0.0
        preferred = self._sessions.preferred_node(key)
        if not preferred or preferred != node.node_id:
            return 0.0

        # Decay by queue depth.  Signal 3 already prices congestion, so this is
        # NOT a second penalty -- it shrinks the *bonus*, so a warm but
        # saturated node stops winning on affinity alone while an idle peer
        # sits free.  Every production router does this (NVIDIA Dynamo's
        # overlap_score_credit_decay_factor, Ray Serve's imbalanced_threshold,
        # SGLang's balance thresholds); a flat bonus is the naive version and
        # is the bug vLLM's production-stack shipped `loadaware` routing to fix.
        #
        # Decay can only shrink, never grow, so the deliberate ceiling below
        # thermal's 50 holds by construction.
        if depth <= 0:
            return bonus
        if estimated_tokens > 0 and model:
            wait = depth * self._seconds_per_request(node, model)
            reread = self._reread_seconds(node, model, estimated_tokens)
            return bonus * reread / (reread + wait) if reread + wait > 0 else bonus
        factor = 1.0 / (1.0 + depth / self.SESSION_AFFINITY_DECAY_SCALE)
        return bonus * factor

    def _score_role_affinity(self, node: NodeState, model: str) -> float:
        """Signal 5: Match model size to node capability.

        When ``settings.bandwidth_aware_scoring`` is enabled and the node has
        known bandwidth, we reward it proportional to bandwidth (the true
        prompt-eval bottleneck) instead of memory-size tiers.  Nodes without
        known bandwidth fall back to the original memory-tier logic so older
        agents and unrecognized chips keep working unchanged.

        For big models (≥ score_role_large_threshold_gb):
            Fast nodes get the full bonus (up to +25 at 800 GB/s).
        For small models (< score_role_small_threshold_gb):
            Slower, smaller nodes are preferred (keeps the big/fast node
            free for heavy work).
        """
        model_size = self._estimate_model_size(model, node)
        node_mem = node.hardware.memory_total_gb
        bw = node.hardware.memory_bandwidth_gbps

        is_large = model_size > self._s.score_role_large_threshold_gb
        is_small = model_size < self._s.score_role_small_threshold_gb

        if getattr(self._s, "bandwidth_aware_scoring", False) and bw > 0:
            # Scale continuously across the bandwidth range:
            #   100 GB/s  →  ~7.5
            #   200 GB/s  →  ~10
            #   400 GB/s  →  ~15
            #   800 GB/s  →  ~25 (clamped)
            bw_bonus = min(25.0, 5.0 + bw / 40.0)
            if is_large:
                return bw_bonus
            if is_small:
                # Small models — invert preference so small/slow nodes
                # score well.  Keeps the fast machine available for big
                # work.  Floor at +3 so a small model on a fast node
                # isn't completely unviable.
                return max(3.0, 18.0 - bw_bonus * 0.6)
            # Mid-size: partial bandwidth credit
            return bw_bonus * 0.6

        # Fallback path: original memory-tier scoring (unchanged behaviour)
        if is_large:
            if node_mem >= 128:
                return 15.0
            elif node_mem >= 32:
                return 5.0
            return 0.0
        elif is_small:
            if node_mem <= 32:
                return 15.0
            elif node_mem <= 128:
                return 8.0
            return 3.0
        return 5.0

    def _score_availability_trend(self, node: NodeState) -> float:
        """Signal 6: Availability trend for nodes with adaptive capacity.

        Only applies to nodes that have capacity data (work MacBooks).
        A rising availability score means the machine is freeing up — safe
        to route new work. A falling score means the owner is actively
        starting work — avoid adding long-running requests.

        Returns 0 for nodes without capacity data (e.g., always-on servers).
        """
        if not node.capacity:
            return 0.0

        score = node.capacity.availability_score

        # Higher availability = more bonus points (max +10)
        # This naturally prioritizes highly-available nodes
        return min(
            self._s.score_availability_trend_max, score * self._s.score_availability_trend_max
        )

    def _score_context_fit(self, node: NodeState, model: str, estimated_tokens: int) -> float:
        """Signal 7: Prefer nodes with more context window headroom.

        Compares estimated input tokens against the loaded model's context_length.
        Nodes with larger context windows score higher for token-heavy requests.
        Returns 0 if the model isn't loaded or context_length is unknown.
        """
        if estimated_tokens <= 0:
            return 0.0

        # Find this model's context_length on this node
        ctx_length = 0
        for m in node.ollama.models_loaded:
            if m.name == model and m.context_length > 0:
                ctx_length = m.context_length
                break

        if ctx_length == 0:
            return 0.0  # Unknown context — can't score

        ratio = ctx_length / estimated_tokens
        max_score = self._s.score_context_fit_max

        if ratio < 1.0:
            # Tokens may exceed context window — penalize
            return -max_score
        elif ratio < 1.5:
            # Tight fit — minimal bonus
            return max_score * 0.2
        elif ratio < 3.0:
            # Comfortable headroom
            return max_score * 0.5
        elif ratio < 8.0:
            # Plenty of room
            return max_score * 0.8
        else:
            # Massive headroom
            return max_score

    # Approximate token cost per image for vision models.
    # Conservative estimate for 1080p images — actual cost varies by model
    # but this is good enough for routing decisions.
    IMAGE_TOKENS_PER_IMAGE = 150

    @staticmethod
    def estimate_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
        """Rough token estimate of a whole prompt (~4 chars per token).

        ``tools`` and each message's ``tool_calls`` count as compact JSON: the
        model reads them like any other text, and an agent's tool list is often
        most of its prompt (Hermes Agent: ~8,000 of ~11,700 tokens).

        Good enough for routing decisions — not meant for billing accuracy.
        Accounts for image tokens in multimodal messages (both OpenAI and
        Ollama formats).
        """
        total_chars = 0
        image_count = 0
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                # Multi-modal messages (OpenAI format with text + image_url parts)
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            total_chars += len(part.get("text", ""))
                        elif part.get("type") == "image_url":
                            image_count += 1
            # Ollama format: images field is a list of base64 strings
            images = msg.get("images")
            if isinstance(images, list):
                image_count += len(images)
            if msg.get("tool_calls"):
                total_chars += _json_chars(msg["tool_calls"])
            # Count role + overhead (~4 tokens per message for formatting)
            total_chars += 16
        if tools:
            total_chars += _json_chars(tools)
        text_tokens = total_chars // 4
        return max(1, text_tokens + image_count * ScoringEngine.IMAGE_TOKENS_PER_IMAGE)

    def _model_fit_cost_gb(self, model: str, node: NodeState) -> float:
        """What loading ``model`` on ``node`` costs, for fit decisions
        (``model_preloader.fit_cost_gb``), with this scorer's size estimate,
        which can read a peer node's reported weights."""
        from fleet_manager.server.model_preloader import fit_cost_gb

        return fit_cost_gb(model, node, self._s, weights_gb=self._estimate_model_size(model, node))

    def _estimate_model_size(self, model: str, node: NodeState) -> float:
        """Model size in GB — real data when a node reports it, else a guess.

        Delegates to the **shared** estimator so there is one definition of "how
        big is this model". There used to be two — this one and the preloader's —
        with different name heuristics and different wrong answers. When the
        preloader's was taught to read Ollama's real ``/api/tags`` sizes, this
        copy kept guessing from the name, and it guessed **10 GB for
        `qwen3-coder:480b`** (really 290 GB, ~348 GB resident) and 10 GB for
        `llama4:maverick` (244 GB): its heuristic knew `671b` and `405b` but not
        `480b`, and anything unrecognised fell through to a 10 GB default.

        This is the path a **client request** takes, so that 29× under-estimate
        was load-bearing: a request for the 480b was scored as "10 GB, plenty of
        room", Ollama loaded 348 GB, and the box kernel-panicked on
        ``watchdog timeout`` — twice on 2026-07-17, from two different callers.
        Duplicated logic doesn't drift symmetrically; it drifts until one copy
        is dangerous.
        """
        from fleet_manager.server.model_preloader import (
            _UNKNOWN_MODEL_SIZE_GB,
        )
        from fleet_manager.server.model_preloader import (
            _estimate_model_size as shared_estimate,
        )

        # This node's own report — on-disk size from /api/tags, or resident
        # size if it's already loaded — is ground truth.
        size = shared_estimate(model, node)
        if size != _UNKNOWN_MODEL_SIZE_GB:
            return size

        # Unknown here; a peer may have it resident and know the real number.
        for other in self._registry.get_all_nodes():
            if other is node or not getattr(other, "ollama", None):
                continue
            peer = shared_estimate(model, other)
            if peer != _UNKNOWN_MODEL_SIZE_GB:
                return peer

        # Genuinely unknown fleet-wide — shared_estimate already logged why and
        # returns a deliberately pessimistic value (fail toward "don't load").
        return size
