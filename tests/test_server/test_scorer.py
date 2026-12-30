"""Tests for the ScoringEngine."""

from __future__ import annotations

import pytest

from fleet_manager.models.config import ServerSettings
from fleet_manager.models.node import MemoryPressure
from fleet_manager.server.registry import NodeRegistry
from fleet_manager.server.scorer import ScoringEngine
from tests.conftest import make_heartbeat


@pytest.fixture
def settings():
    return ServerSettings()


@pytest.fixture
def registry(settings):
    return NodeRegistry(settings)


@pytest.fixture
def scorer(settings, registry):
    return ScoringEngine(settings, registry)


@pytest.mark.asyncio
class TestScoringEngine:
    async def test_no_nodes_returns_empty(self, scorer):
        results = scorer.score_request("llama3.3:70b", {})
        assert results == []

    async def test_hot_model_scores_highest(self, scorer, registry):
        # Node A has the model loaded (hot)
        hb_a = make_heartbeat(
            node_id="a",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        # Node B has the model on disk only (cold)
        hb_b = make_heartbeat(
            node_id="b",
            memory_total=128.0,
            memory_used=20.0,
            loaded_models=[],
            available_models=["llama3.3:70b"],
        )
        await registry.update_from_heartbeat(hb_a)
        await registry.update_from_heartbeat(hb_b)

        results = scorer.score_request("llama3.3:70b", {})
        assert len(results) == 2
        assert results[0].node_id == "a"  # hot beats cold
        assert results[0].scores_breakdown["thermal"] == 50.0
        assert results[1].scores_breakdown["thermal"] == 10.0

    async def test_warm_tier_scoring(self, scorer, registry):
        # Register node with model loaded
        hb1 = make_heartbeat(
            node_id="studio",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("phi4:14b", 9.0)],
            available_models=["phi4:14b"],
        )
        await registry.update_from_heartbeat(hb1)

        # Second heartbeat: model unloaded
        hb2 = make_heartbeat(
            node_id="studio",
            memory_total=128.0,
            memory_used=20.0,
            loaded_models=[],
            available_models=["phi4:14b"],
        )
        await registry.update_from_heartbeat(hb2)

        results = scorer.score_request("phi4:14b", {})
        assert len(results) == 1
        # Should be warm, not cold
        assert results[0].scores_breakdown["thermal"] == 30.0

    async def test_offline_node_eliminated(self, scorer, registry):
        hb = make_heartbeat(
            node_id="offline",
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)
        registry.handle_drain("offline")

        results = scorer.score_request("llama3.3:70b", {})
        assert results == []

    async def test_critical_pressure_still_serves_a_resident_model(
        self, scorer, registry
    ):
        """Critical pressure withholds cold loads, it does not stop service.

        This replaces a test that asserted the opposite. Eliminating
        unconditionally made a tight node a dead node -- on a one-node fleet it
        left no candidates, so every request 503'd -- and it freed nothing,
        because the memory is held by Ollama's resident weights, not by herd's
        queue. Serving an already-resident model allocates no weights.

        The old assertion had never been exercised in production on macOS:
        ``_get_memory_pressure_darwin`` returned NORMAL unconditionally until
        2026-10-02, so CRITICAL never reached this code on herd's main platform.
        """
        hb = make_heartbeat(
            node_id="pressured",
            memory_total=64.0,
            memory_used=60.0,
            pressure=MemoryPressure.CRITICAL,
            loaded_models=[("phi4:14b", 9.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("phi4:14b", {})
        assert [r.node_id for r in results] == ["pressured"]

    async def test_critical_pressure_withholds_a_cold_load(self, scorer, registry):
        """The hazard is loading something new onto a machine already in trouble.

        ``phi4:14b`` is on disk but not resident, so serving it means a cold
        load -- which is the one thing critical pressure should refuse.
        """
        hb = make_heartbeat(
            node_id="pressured",
            memory_total=64.0,
            memory_used=60.0,
            pressure=MemoryPressure.CRITICAL,
            loaded_models=[("other:1b", 1.0)],
            available_models=["other:1b", "phi4:14b"],
        )
        await registry.update_from_heartbeat(hb)

        assert scorer.score_request("phi4:14b", {}) == []
        # ...while the resident model on the same node is still served.
        assert [r.node_id for r in scorer.score_request("other:1b", {})] == [
            "pressured"
        ]

    async def test_model_not_on_node_eliminated(self, scorer, registry):
        hb = make_heartbeat(
            node_id="studio",
            loaded_models=[("phi4:14b", 9.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("llama3.3:70b", {})
        assert results == []

    async def test_queue_depth_penalty(self, scorer, registry):
        # Two identical nodes, one with deep queue
        for nid in ("a", "b"):
            hb = make_heartbeat(
                node_id=nid,
                memory_total=128.0,
                memory_used=40.0,
                loaded_models=[("llama3.3:70b", 40.0)],
            )
            await registry.update_from_heartbeat(hb)

        queue_depths = {"a:llama3.3:70b": 5, "b:llama3.3:70b": 0}
        results = scorer.score_request("llama3.3:70b", queue_depths)

        assert results[0].node_id == "b"  # lower queue wins
        assert results[0].scores_breakdown["queue_depth"] == 0.0
        assert results[1].scores_breakdown["queue_depth"] < 0  # penalty

    async def test_queue_depth_penalty_capped(self, scorer, registry):
        hb = make_heartbeat(
            node_id="busy",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)

        # Very deep queue
        results = scorer.score_request("llama3.3:70b", {"busy:llama3.3:70b": 100})
        assert results[0].scores_breakdown["queue_depth"] == -30.0  # capped

    async def test_other_models_load_sends_a_shared_model_to_the_idler_node(
        self, scorer, registry
    ):
        # Run 6: three small models hot on both M4s, 11 streams on one and 5
        # on the other, because each model's own queue looked balanced.
        for nid in ("s1", "s2"):
            hb = make_heartbeat(
                node_id=nid,
                memory_total=24.0,
                memory_used=12.0,
                loaded_models=[("llama3.2:1b", 2.4), ("gemma3:1b", 1.1), ("qwen2.5:1.5b", 1.9)],
            )
            await registry.update_from_heartbeat(hb)

        depths = {
            "s1:llama3.2:1b": 2,
            "s1:gemma3:1b": 2,
            "s1:qwen2.5:1.5b": 4,
            "s2:llama3.2:1b": 2,
            "s2:gemma3:1b": 2,
        }
        results = scorer.score_request("llama3.2:1b", depths)

        assert results[0].node_id == "s2"
        by_node = {r.node_id: r.scores_breakdown for r in results}
        assert by_node["s1"]["queue_depth"] == by_node["s2"]["queue_depth"]
        # half the queue penalty for the other models' 6 (capped) vs 2 requests
        assert by_node["s1"]["node_load"] == -15.0
        assert by_node["s2"]["node_load"] == -6.0

    async def test_other_models_load_is_capped_at_half_the_queue_cap(self, scorer, registry):
        hb = make_heartbeat(
            node_id="busy",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("llama3.3:70b", 40.0), ("qwen3:8b", 6.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("llama3.3:70b", {"busy:qwen3:8b": 100})
        assert results[0].scores_breakdown["queue_depth"] == 0.0
        assert results[0].scores_breakdown["node_load"] == -15.0

    async def test_other_models_load_does_not_justify_a_cold_load(self, scorer, registry):
        # Hot on a node busy with another model, cold on an idle one: the hot
        # copy still wins while its own queue is empty.
        hb_busy = make_heartbeat(
            node_id="busy",
            memory_total=24.0,
            memory_used=10.0,
            loaded_models=[("qwen2.5:1.5b", 1.9), ("phi4-mini:latest", 6.6)],
        )
        hb_idle = make_heartbeat(
            node_id="idle",
            memory_total=24.0,
            memory_used=4.0,
            loaded_models=[],
            available_models=["qwen2.5:1.5b"],
        )
        await registry.update_from_heartbeat(hb_busy)
        await registry.update_from_heartbeat(hb_idle)

        results = scorer.score_request("qwen2.5:1.5b", {"busy:phi4-mini:latest": 8})
        assert results[0].node_id == "busy"

    async def test_memory_fit_scoring(self, scorer, registry):
        # Node with lots of memory available
        hb_big = make_heartbeat(
            node_id="big",
            memory_total=192.0,
            memory_used=20.0,
            available_models=["llama3.3:70b"],
        )
        # Node with tight memory
        hb_tight = make_heartbeat(
            node_id="tight",
            memory_total=64.0,
            memory_used=20.0,
            available_models=["llama3.3:70b"],
        )
        await registry.update_from_heartbeat(hb_big)
        await registry.update_from_heartbeat(hb_tight)

        results = scorer.score_request("llama3.3:70b", {})
        scores = {r.node_id: r.scores_breakdown["memory_fit"] for r in results}
        assert scores["big"] > scores["tight"]

    async def test_role_affinity_large_model_big_node(self, scorer, registry):
        # Both nodes have model loaded (hot) so memory elimination doesn't apply
        hb_big = make_heartbeat(
            node_id="big",
            memory_total=128.0,
            memory_used=20.0,
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        hb_small = make_heartbeat(
            node_id="small",
            memory_total=32.0,
            memory_used=8.0,
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb_big)
        await registry.update_from_heartbeat(hb_small)

        results = scorer.score_request("llama3.3:70b", {})
        scores = {r.node_id: r.scores_breakdown["role_affinity"] for r in results}
        assert scores["big"] >= scores["small"]

    async def test_role_affinity_small_model_small_node(self, scorer, registry):
        # Small node should be preferred for small models
        hb_big = make_heartbeat(
            node_id="big",
            memory_total=128.0,
            memory_used=20.0,
            loaded_models=[("qwen2.5:0.5b", 0.4)],
        )
        hb_small = make_heartbeat(
            node_id="small",
            memory_total=16.0,
            memory_used=4.0,
            loaded_models=[("qwen2.5:0.5b", 0.4)],
        )
        await registry.update_from_heartbeat(hb_big)
        await registry.update_from_heartbeat(hb_small)

        results = scorer.score_request("qwen2.5:0.5b", {})
        scores = {r.node_id: r.scores_breakdown["role_affinity"] for r in results}
        assert scores["small"] >= scores["big"]

    async def test_results_sorted_by_score(self, scorer, registry):
        for i in range(3):
            hb = make_heartbeat(
                node_id=f"node-{i}",
                memory_total=64.0 * (i + 1),
                memory_used=10.0,
                loaded_models=[("phi4:14b", 9.0)],
            )
            await registry.update_from_heartbeat(hb)

        results = scorer.score_request("phi4:14b", {})
        assert len(results) == 3
        # Should be sorted descending by score
        for i in range(len(results) - 1):
            assert results[i].score >= results[i + 1].score

    async def test_insufficient_memory_eliminated(self, scorer, registry):
        hb = make_heartbeat(
            node_id="low-mem",
            memory_total=16.0,
            memory_used=14.0,  # only 2GB available
            available_models=["llama3.3:70b"],  # needs ~40GB
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("llama3.3:70b", {})
        assert results == []

    async def test_model_size_estimation(self, scorer, registry):
        hb = make_heartbeat(
            node_id="studio",
            memory_total=192.0,
            memory_used=20.0,
            available_models=["deepseek-r1:671b"],
        )
        await registry.update_from_heartbeat(hb)

        # 671b model estimated at 370GB — should not fit in 172GB available
        results = scorer.score_request("deepseek-r1:671b", {})
        assert results == []

    async def test_context_fit_prefers_larger_context(self, scorer, registry):
        """Node with larger context window should score higher for long requests."""
        # Node A: 8K context
        hb_a = make_heartbeat(
            node_id="small-ctx",
            memory_total=64.0,
            memory_used=20.0,
            loaded_models=[("qwen3-coder:latest", 42.0, 8192)],
        )
        # Node B: 262K context
        hb_b = make_heartbeat(
            node_id="big-ctx",
            memory_total=512.0,
            memory_used=100.0,
            loaded_models=[("qwen3-coder:latest", 42.0, 262144)],
        )
        await registry.update_from_heartbeat(hb_a)
        await registry.update_from_heartbeat(hb_b)

        # Request with ~5K tokens — both can handle but big-ctx has more headroom
        results = scorer.score_request("qwen3-coder:latest", {}, estimated_tokens=5000)
        ctx_scores = {r.node_id: r.scores_breakdown["context_fit"] for r in results}
        assert ctx_scores["big-ctx"] > ctx_scores["small-ctx"]

    async def test_context_fit_penalizes_overflow(self, scorer, registry):
        """Node whose context window is smaller than estimated tokens gets penalized."""
        hb = make_heartbeat(
            node_id="tiny-ctx",
            memory_total=64.0,
            memory_used=20.0,
            loaded_models=[("phi4:14b", 9.0, 4096)],
        )
        await registry.update_from_heartbeat(hb)

        # Request with ~10K tokens — exceeds 4K context
        results = scorer.score_request("phi4:14b", {}, estimated_tokens=10000)
        assert results[0].scores_breakdown["context_fit"] < 0

    async def test_context_fit_neutral_without_tokens(self, scorer, registry):
        """Without token estimate, context_fit should be 0 (neutral)."""
        hb = make_heartbeat(
            node_id="studio",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("phi4:14b", 9.0, 131072)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("phi4:14b", {})
        assert results[0].scores_breakdown["context_fit"] == 0.0

    async def test_context_fit_neutral_for_cold_model(self, scorer, registry):
        """Model on disk (not loaded) has no context_length — score should be 0."""
        hb = make_heartbeat(
            node_id="studio",
            memory_total=192.0,
            memory_used=20.0,
            available_models=["llama3.3:70b"],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_request("llama3.3:70b", {}, estimated_tokens=5000)
        assert results[0].scores_breakdown["context_fit"] == 0.0

    async def test_context_fit_routes_long_request_to_big_context(self, scorer, registry):
        """Long conversation should route to the node with the larger context window."""
        # Both nodes identical except context length
        hb_a = make_heartbeat(
            node_id="laptop",
            memory_total=64.0,
            memory_used=20.0,
            loaded_models=[("llama3.3:70b", 40.0, 8192)],
        )
        hb_b = make_heartbeat(
            node_id="studio",
            memory_total=64.0,
            memory_used=20.0,
            loaded_models=[("llama3.3:70b", 40.0, 131072)],
        )
        await registry.update_from_heartbeat(hb_a)
        await registry.update_from_heartbeat(hb_b)

        # Short request — both are fine, context_fit difference is small
        results_short = scorer.score_request("llama3.3:70b", {}, estimated_tokens=100)
        # Both have massive headroom relative to 100 tokens
        assert all(r.scores_breakdown["context_fit"] > 0 for r in results_short)

        # Long request (~50K tokens) — laptop can't handle, studio can
        results_long = scorer.score_request("llama3.3:70b", {}, estimated_tokens=50000)
        scores = {r.node_id: r.scores_breakdown["context_fit"] for r in results_long}
        assert scores["studio"] > 0  # 131K > 50K — comfortable
        assert scores["laptop"] < 0  # 8K < 50K — overflow penalty

    async def test_estimate_tokens(self):
        """Token estimation produces reasonable results."""
        # Simple message
        messages = [{"role": "user", "content": "Hello world"}]
        tokens = ScoringEngine.estimate_tokens(messages)
        assert 1 <= tokens <= 10  # "Hello world" = ~3 tokens + overhead

        # Long message (~4000 chars = ~1000 tokens)
        long_msg = [{"role": "user", "content": "x" * 4000}]
        tokens = ScoringEngine.estimate_tokens(long_msg)
        assert 900 <= tokens <= 1100

        # Empty messages
        tokens = ScoringEngine.estimate_tokens([])
        assert tokens >= 1

    async def test_estimate_counts_tools_and_tool_calls(self):
        """An agent's tool list is often most of its prompt. Left out, a truncated
        agent request looked small enough to fit (docs/issues.md, 2026-12-30)."""
        user = [{"role": "user", "content": "hi"}]
        fn = {"name": "read_file", "description": "d" * 4000, "parameters": {}}
        base = ScoringEngine.estimate_tokens(user)
        assert ScoringEngine.estimate_tokens(user, []) == base
        with_tools = ScoringEngine.estimate_tokens(user, [{"type": "function", "function": fn}])
        assert 1000 <= with_tools - base <= 1050

        call = {"function": {"name": "write_file", "arguments": {"text": "x" * 4000}}}
        called = [*user, {"role": "assistant", "content": None, "tool_calls": [call]}]
        assert ScoringEngine.estimate_tokens(called) - base >= 1000

    async def test_wait_time_with_latency_store(self, settings, registry):
        class FakeLatencyStore:
            def get_cached_percentile(self, node_id, model):
                return 5000.0  # 5 seconds per request

        scorer = ScoringEngine(settings, registry, latency_store=FakeLatencyStore())

        hb = make_heartbeat(
            node_id="studio",
            memory_total=128.0,
            memory_used=40.0,
            loaded_models=[("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)

        # With queue depth 3, wait_time should be negative (penalty)
        results = scorer.score_request("llama3.3:70b", {"studio:llama3.3:70b": 3})
        assert results[0].scores_breakdown["wait_time"] < 0

        # With queue depth 0, no wait penalty
        results = scorer.score_request("llama3.3:70b", {"studio:llama3.3:70b": 0})
        assert results[0].scores_breakdown["wait_time"] == 0.0


@pytest.mark.asyncio
class TestScoreLoadedModels:
    async def test_critical_pressure_does_not_hide_hot_models(
        self, scorer, registry
    ):
        """This function only considers already-resident models, by contract.

        So eliminating the node on critical pressure refused precisely the
        requests that are still safe -- serving resident weights allocates
        nothing. Auto-routing ("give me whatever is loaded") went empty on a
        pressured one-node fleet, which is the worst possible moment to stop
        answering: the caller then asks for a model by name and may trigger the
        cold load this was supposed to prevent.
        """
        hb = make_heartbeat(
            node_id="pressured",
            memory_total=64.0,
            memory_used=60.0,
            pressure=MemoryPressure.CRITICAL,
            loaded_models=[("qwen2.5-coder:32b", 20.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_loaded_models(None, {})
        assert [m for _, m in results] == ["qwen2.5-coder:32b"]

    async def test_same_category_filter(self, scorer, registry):
        """Only return loaded models matching the requested category."""
        # Node with a coding model loaded
        hb = make_heartbeat(
            node_id="studio",
            memory_total=512.0,
            memory_used=200.0,
            loaded_models=[("qwen2.5-coder:32b", 20.0), ("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)

        # Request coding category — should only return the coder model
        results = scorer.score_loaded_models("coding", {})
        assert len(results) == 1
        assert results[0][1] == "qwen2.5-coder:32b"

    async def test_any_category(self, scorer, registry):
        """With category=None, return all loaded models."""
        hb = make_heartbeat(
            node_id="studio",
            memory_total=512.0,
            memory_used=200.0,
            loaded_models=[("qwen2.5-coder:32b", 20.0), ("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_loaded_models(None, {})
        model_names = {r[1] for r in results}
        assert "qwen2.5-coder:32b" in model_names
        assert "llama3.3:70b" in model_names

    async def test_exclude_models(self, scorer, registry):
        """Excluded models are filtered out."""
        hb = make_heartbeat(
            node_id="studio",
            memory_total=512.0,
            memory_used=200.0,
            loaded_models=[("qwen2.5-coder:32b", 20.0), ("llama3.3:70b", 40.0)],
        )
        await registry.update_from_heartbeat(hb)

        results = scorer.score_loaded_models(
            None, {}, exclude_models=["llama3.3:70b"],
        )
        model_names = {r[1] for r in results}
        assert "llama3.3:70b" not in model_names
        assert "qwen2.5-coder:32b" in model_names

    async def test_offline_nodes_excluded(self, scorer, registry):
        """Offline nodes are not scored."""
        hb = make_heartbeat(
            node_id="offline-node",
            loaded_models=[("phi4:14b", 9.0)],
        )
        await registry.update_from_heartbeat(hb)
        registry.handle_drain("offline-node")

        results = scorer.score_loaded_models(None, {})
        assert results == []

    async def test_sorted_by_score_descending(self, scorer, registry):
        """Results are sorted by score descending."""
        # Two nodes with different memory headroom
        hb_a = make_heartbeat(
            node_id="big",
            memory_total=512.0,
            memory_used=100.0,
            loaded_models=[("phi4:14b", 9.0)],
        )
        hb_b = make_heartbeat(
            node_id="small",
            memory_total=32.0,
            memory_used=10.0,
            loaded_models=[("phi4:14b", 9.0)],
        )
        await registry.update_from_heartbeat(hb_a)
        await registry.update_from_heartbeat(hb_b)

        results = scorer.score_loaded_models(None, {})
        assert len(results) == 2
        assert results[0][0].score >= results[1][0].score


class TestScorerUsesRealModelSizes:
    """The scorer must not guess sizes from model names.

    It kept a private copy of the size heuristic after the preloader's was
    taught to read Ollama's real /api/tags sizes. That copy knew `671b` and
    `405b` but not `480b`, so anything unrecognised fell through to a 10 GB
    "default" — and this is the path a client REQUEST takes. A request for
    qwen3-coder:480b (290 GB on disk, ~348 GB resident) was scored as "10 GB,
    plenty of room"; Ollama loaded it and the box kernel-panicked twice on
    2026-07-17 from two different callers.
    """

    @staticmethod
    def _engine():
        from types import SimpleNamespace

        from fleet_manager.server.scorer import ScoringEngine
        return ScoringEngine(
            ServerSettings(), SimpleNamespace(get_all_nodes=lambda: []),
        )

    @staticmethod
    def _node(sizes: dict[str, float]):
        from types import SimpleNamespace
        return SimpleNamespace(
            ollama=SimpleNamespace(models_loaded=[], models_available_sizes=dict(sizes)),
        )

    def test_uses_real_disk_size_not_the_name(self):
        node = self._node({"qwen3-coder:480b-a35b-q4_K_M": 290.1})
        got = self._engine()._estimate_model_size("qwen3-coder:480b-a35b-q4_K_M", node)
        assert got == 290.1, "the scorer used to call this 10GB and route it into a panic"

    def test_no_giant_model_is_ever_estimated_small(self):
        """Even with no node data, a huge model must never look loadable."""
        eng = self._engine()
        node = self._node({})
        for m in (
            "qwen3-coder:480b-a35b-q4_K_M",
            "deepseek-v3:671b-q4_K_M",
            "llama4:maverick",
        ):
            assert eng._estimate_model_size(m, node) >= 100.0, f"{m} estimated dangerously small"

    def test_resident_size_still_wins_for_loaded_models(self):
        from types import SimpleNamespace
        loaded = SimpleNamespace(name="gpt-oss:120b", size_gb=76.0)
        node = SimpleNamespace(
            ollama=SimpleNamespace(models_loaded=[loaded], models_available_sizes={}),
        )
        assert self._engine()._estimate_model_size("gpt-oss:120b", node) == 76.0
