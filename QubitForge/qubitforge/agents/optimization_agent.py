# -*- coding: utf-8 -*-
"""
Agent 3 (Autonomous): Optimization Agent — CORE
================================================
Not just a transpiler runner — an adaptive strategy engine.

Autonomous behaviors:
  - Reads hypotheses from CircuitAnalysisAgent to bias strategy selection
    BEFORE running any transpilation (no orchestrator mediation needed)
  - Reacts to REFINEMENT_REQUESTED: DecisionAgent can inject a request
    mid-loop asking for more candidates from a specific strategy family
  - Reacts to STRATEGY_BLACKLISTED: immediately removes that strategy
    from the active pool, even mid-iteration
  - Reacts to AGENT_DISAGREEMENT: if the CircuitAnalysisAgent challenged
    the winner, spawns a targeted retry with the challenger's suggestion
  - Maintains a Bayesian strategy performance model (Beta distribution
    per strategy: successes / failures) to bias future selection
  - Detects when its own candidates are all worse than baseline and
    self-reports a STRATEGY_FAILED event
"""
from __future__ import annotations

import copy
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from qiskit import QuantumCircuit, transpile
from qiskit.transpiler import CouplingMap, PassManager
from qiskit.transpiler.preset_passmanagers import generate_preset_pass_manager

from ..core.agent_base import AutonomousAgent
from ..core.message_bus import AgentMessageBus, Topic, Priority
from ..core.reasoning import AgentReasoning, StrategyJustification
from .circuit_analysis_agent import CircuitProfile
from .backend_intelligence_agent import BackendProfile

logger = logging.getLogger("qubitforge.optimization")


@dataclass
class CandidateCircuit:
    circuit: QuantumCircuit
    strategy: str
    depth: int
    n_gates: int
    n_nonlocal: int
    transpile_time_s: float
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def score(self) -> float:
        return self.depth * 0.4 + self.n_nonlocal * 0.4 + self.n_gates * 0.2


# ── Bayesian strategy selector ────────────────────────────────────────────────

class BayesianStrategySelector:
    """
    Thompson-sampling-style strategy selector.
    Each strategy has Beta(alpha, beta) prior.
    alpha += 1 for each "win", beta += 1 for each "loss".
    Sampling from the Beta distribution gives a score per strategy,
    naturally balancing exploration vs exploitation.
    """

    def __init__(self):
        import random
        self._rng = random.Random(42)
        self._alpha: Dict[str, float] = {}
        self._beta:  Dict[str, float] = {}

    def register(self, strategy: str) -> None:
        if strategy not in self._alpha:
            self._alpha[strategy] = 1.0
            self._beta[strategy]  = 1.0

    def record_win(self, strategy: str)  -> None: self._alpha[strategy] = self._alpha.get(strategy, 1.0) + 1
    def record_loss(self, strategy: str) -> None: self._beta[strategy]  = self._beta.get(strategy,  1.0) + 1

    def rank(self, strategies: List[str]) -> List[str]:
        """Return strategies sorted by sampled Beta(alpha, beta) score (highest first)."""
        import random
        scores = {}
        for s in strategies:
            a = self._alpha.get(s, 1.0)
            b = self._beta.get(s, 1.0)
            # Approximate Beta sample via accepted rejection or mean for determinism
            scores[s] = a / (a + b) + random.Random(hash(s)).gauss(0, 0.05)
        return sorted(strategies, key=lambda s: scores[s], reverse=True)

    def expected_success(self, strategy: str) -> float:
        a = self._alpha.get(strategy, 1.0)
        b = self._beta.get(strategy, 1.0)
        return a / (a + b)


# ── Main agent ────────────────────────────────────────────────────────────────

class OptimizationAgent(AutonomousAgent):
    """
    Core optimization agent with Bayesian strategy selection and reactive refinement.

    Subscribes to:
      - HYPOTHESIS_PUBLISHED     → bias strategy selection from peer reasoning
      - STRATEGY_BLACKLISTED     → immediately drop that strategy
      - REFINEMENT_REQUESTED     → spawn additional targeted candidates
      - AGENT_DISAGREEMENT       → retry with challenger's suggestion

    Publishes:
      - CANDIDATES_READY         (full candidate pool)
      - STRATEGY_FAILED          (if all strategies underperformed)
    """

    MAX_CANDIDATES = 8

    def __init__(
        self,
        bus: AgentMessageBus,
        backend_profile: BackendProfile,
        circuit_profile: CircuitProfile,
        optimization_level: int = 3,
    ):
        super().__init__(bus, "OptimizationAgent")
        self.bp = backend_profile
        self.cp = circuit_profile
        self.opt_level = optimization_level
        self._coupling_map = CouplingMap(self.bp.coupling_map)
        self._bayesian = BayesianStrategySelector()
        self._active_strategies: List[str] = []
        self._refinement_request: Optional[Dict] = None
        self._disagreement_context: Optional[Dict] = None
        self._justifications: Dict[str, StrategyJustification] = {}
        self._baseline_metrics: Dict[str, Any] = {}

    def _register_subscriptions(self):
        self.bus.subscribe(Topic.HYPOTHESIS_PUBLISHED,  self._on_hypothesis)
        self.bus.subscribe(Topic.STRATEGY_BLACKLISTED,  self._on_blacklisted)
        self.bus.subscribe(Topic.REFINEMENT_REQUESTED,  self._on_refinement_requested)
        self.bus.subscribe(Topic.AGENT_DISAGREEMENT,    self._on_disagreement)
        # BUG FIX #5: record wins so the Bayesian model actually learns
        self.bus.subscribe(Topic.DECISION_MADE,         self._on_decision_made)
        self.bus.subscribe(Topic.HYPOTHESIS_PUBLISHED,  self._on_hypothesis_for_baseline)

    # ── primary action ────────────────────────────────────────────────────────

    def run(
        self,
        circuit: QuantumCircuit,
        iteration: int = 0,
        feedback: Optional[Dict[str, Any]] = None,
    ) -> List[CandidateCircuit]:
        self.update_iteration(iteration)
        feedback = feedback or {}
        self._log.info(
            "[OptimizationAgent] iter=%d | building strategy pool...", iteration
        )

        # 1. Build strategy pool (Bayesian-ranked, hypothesis-biased, blacklist-filtered)
        strategy_names = self._build_strategy_pool(feedback)
        self._log.info(
            "[OptimizationAgent] Strategy pool (ranked): %s", strategy_names
        )

        # 2. Run each strategy
        candidates: List[CandidateCircuit] = []
        for name in strategy_names[:self.MAX_CANDIDATES]:
            cand = self._run_strategy(name, circuit)
            if cand is not None:
                candidates.append(cand)
                self._bayesian.register(name)

        # 3. Handle any pending refinement request
        if self._refinement_request:
            extra = self._run_refinement(circuit, self._refinement_request)
            candidates.extend(extra)
            self._refinement_request = None

        # 4. Handle any disagreement context (retry from challenger's suggestion)
        if self._disagreement_context:
            extra = self._run_disagreement_retry(circuit, self._disagreement_context)
            candidates.extend(extra)
            self._disagreement_context = None

        if not candidates:
            self._log.error("[OptimizationAgent] ALL strategies failed. Using original.")
            candidates.append(self._wrap_original(circuit))

        # 5. Sort and detect if all candidates are worse than baseline
        candidates.sort(key=lambda c: c.score)
        self._check_all_worse(candidates)

        # 6. Publish CANDIDATES_READY (includes structural data for screening)
        self.emit(Topic.CANDIDATES_READY, {
            "n_candidates": len(candidates),
            "strategies": [c.strategy for c in candidates],
            "candidates": [
                {"strategy": c.strategy, "depth": c.depth,
                 "n_nonlocal": c.n_nonlocal, "n_gates": c.n_gates}
                for c in candidates
            ],
        })

        self._log.info(
            "[OptimizationAgent] %d candidates | best=%s score=%.2f",
            len(candidates), candidates[0].strategy, candidates[0].score,
        )
        return candidates

    def get_justifications(self) -> Dict[str, StrategyJustification]:
        return dict(self._justifications)

    # ── reactive handlers ─────────────────────────────────────────────────────

    def _on_hypothesis(self, msg) -> None:
        """
        If a peer published an actionable hypothesis targeting us,
        store the suggested strategy bias for next run().
        """
        target  = msg.payload.get("target_agent", "")
        action  = msg.payload.get("suggested_action", "")
        claim   = msg.payload.get("claim", "")
        conf    = msg.payload.get("confidence", 0.5)

        if target != "OptimizationAgent" or not action:
            return

        self._log.info(
            "  [OptimizationAgent] ← HYPOTHESIS from %s (conf=%.2f): '%s' → action='%s'",
            msg.payload.get("agent", "?"), conf, claim[:60], action,
        )
        self.memory.notes["hypothesis_action"] = action
        self.memory.notes["hypothesis_confidence"] = conf

    def _on_blacklisted(self, msg) -> None:
        strategy = msg.payload.get("strategy", "")
        if strategy:
            self.memory.blacklist(strategy, msg.payload.get("reason", "peer request"))
            self._log.info(
                "  [OptimizationAgent] ← STRATEGY_BLACKLISTED '%s'", strategy
            )

    def _on_refinement_requested(self, msg) -> None:
        """DecisionAgent is asking for more candidates from a specific family."""
        self._refinement_request = msg.payload
        self._log.info(
            "  [OptimizationAgent] ← REFINEMENT_REQUESTED: %s", msg.payload
        )

    def _on_disagreement(self, msg) -> None:
        """CircuitAnalysisAgent challenged the winner — store context for retry."""
        if msg.payload.get("target") == "DecisionAgent":
            self._disagreement_context = msg.payload
            self._log.info(
                "  [OptimizationAgent] <- AGENT_DISAGREEMENT noted. "
                "Will retry with challenger's suggestion."
            )

    def _on_decision_made(self, msg) -> None:
        """BUG FIX #5: Record Bayesian win for the chosen strategy."""
        winner = msg.payload.get("winner", "")
        if winner:
            self._bayesian.record_win(winner)
            self._log.info(
                "  [OptimizationAgent] <- DECISION_MADE: recorded Bayesian WIN for '%s'", winner
            )

    def _on_hypothesis_for_baseline(self, msg) -> None:
        """Capture baseline metrics from Orchestrator for justification."""
        if msg.payload.get("agent") == "Orchestrator":
            ev = msg.payload.get("evidence", {})
            if "depth" in ev:
                self._baseline_metrics = ev

    # ── strategy pool builder ─────────────────────────────────────────────────

    def _build_strategy_pool(self, feedback: Dict) -> List[str]:
        skip_ai  = feedback.get("skip_ai", False)
        preferred = feedback.get("preferred_strategy", None)
        focus    = feedback.get("iteration_focus", "balanced")  # depth | noise | hybrid | balanced

        # ── Core pool — always present ─────────────────────────────────────
        pool = ["depth_first", "noise_aware", "swap_minimize",
                "multi_seed_l3", "commutation_sweep", "layout_search"]

        if not skip_ai:
            pool += ["ai_routing", "ai_full"]
            if self.cp.n_qubits >= 5:
                pool.append("ai_hybrid_pm")

        # Remove blacklisted
        pool = [s for s in pool if not self.is_strategy_blacklisted(s)]

        # ── Apply iteration focus (Phase 5 — strategy evolution) ──────────
        if focus == "depth":
            # Depth-first iteration: promote depth-reducing strategies
            priority = [s for s in ("depth_first", "multi_seed_l3", "layout_search") if s in pool]
            pool = priority + [s for s in pool if s not in priority]
        elif focus == "noise":
            # Noise-aware iteration: promote fidelity-preserving strategies
            priority = [s for s in ("noise_aware", "swap_minimize", "commutation_sweep") if s in pool]
            pool = priority + [s for s in pool if s not in priority]
        elif focus == "hybrid":
            # Hybrid: balance depth and noise
            priority = [s for s in ("noise_aware", "depth_first", "ai_full") if s in pool]
            pool = priority + [s for s in pool if s not in priority]

        # ── Hypothesis-driven bias ─────────────────────────────────────────
        h_action = self.memory.notes.get("hypothesis_action", "")
        h_conf   = self.memory.notes.get("hypothesis_confidence", 0.0)
        if h_conf >= 0.65:
            if h_action == "prefer_ai_full" and "ai_full" in pool:
                pool = ["ai_full", "ai_routing"] + [s for s in pool if s not in ("ai_full","ai_routing")]
            elif h_action == "prefer_layout_search" and "layout_search" in pool:
                pool = ["layout_search"] + [s for s in pool if s != "layout_search"]
            elif h_action == "prefer_synthesis" and "ai_full" in pool:
                pool = ["ai_full", "commutation_sweep"] + [s for s in pool if s not in ("ai_full","commutation_sweep")]

        # Bayesian ranking over remaining pool
        pool = self._bayesian.rank(pool)

        # Put preferred first (override Bayesian)
        if preferred and preferred in pool:
            pool = [preferred] + [s for s in pool if s not in (preferred,)]

        return pool

    # ── individual strategy runners ───────────────────────────────────────────

    def _run_strategy(self, name: str, circuit: QuantumCircuit) -> Optional[CandidateCircuit]:
        strategy_map: Dict[str, Callable] = {
            # ── Existing ──────────────────────────────────────────────
            "qiskit_l1":         lambda c: self._qiskit(c, 1),
            "qiskit_l2":         lambda c: self._qiskit(c, 2),
            "qiskit_l3":         lambda c: self._qiskit(c, 3),
            "commutation_sweep": self._commutation_sweep,
            "layout_search":     self._layout_search,
            "ai_routing":        self._ai_routing,
            "ai_full":           self._ai_full,
            "ai_hybrid_pm":      self._ai_hybrid_pm,
            # ── New: differentiated strategies (Phase 1 + 2) ─────────
            "depth_first":       self._depth_first,
            "noise_aware":       self._noise_aware,
            "swap_minimize":     self._swap_minimize,
            "multi_seed_l3":     self._multi_seed_l3,
        }
        fn = strategy_map.get(name)
        if fn is None:
            return None
        try:
            t0 = time.time()
            routed = fn(circuit)
            if routed is None:
                return None
            # ── PHASE 2: Post-routing physical circuit optimization ──────
            # Applied to ALL strategies — operates on the already-routed
            # physical circuit where new cancellations are possible.
            # This is what makes QubitForge genuinely different from L3.
            optimized = self._post_route_optimize(routed)
            elapsed = time.time() - t0
            # Pick whichever is shallower (post-routing can't always help)
            result = optimized if optimized.depth() <= routed.depth() else routed
            cand = CandidateCircuit(
                circuit=result, strategy=name,
                depth=result.depth(), n_gates=result.size(),
                n_nonlocal=result.num_nonlocal_gates(),
                transpile_time_s=elapsed,
                metadata={
                    "pre_post_route_depth": routed.depth(),
                    "post_route_gain": routed.depth() - result.depth(),
                },
            )
            self._log.info(
                "  [%s] depth=%d (pre-PR=%d, gain=%d) gates=%d nonlocal=%d time=%.2fs",
                name, cand.depth, routed.depth(),
                cand.metadata.get('post_route_gain', 0),
                cand.n_gates, cand.n_nonlocal, elapsed,
            )
            just = self._build_justification(cand)
            self._justifications[name] = just
            self._log.info("  [%s] Justification: %s (conf=%.2f)",
                           name, just.claim[:80], just.confidence)
            return cand
        except Exception as exc:
            self._log.warning("  [%s] FAILED: %s", name, exc)
            self._bayesian.record_loss(name)
            # Auto-blacklist strategies that fail 3+ times
            fail_key = f"fail_count_{name}"
            self.memory.notes[fail_key] = self.memory.notes.get(fail_key, 0) + 1
            if self.memory.notes[fail_key] >= 3:
                self.blacklist_strategy(name, f"Failed {self.memory.notes[fail_key]} times")
            return None

    def _run_refinement(self, circuit, req: Dict) -> List[CandidateCircuit]:
        family  = req.get("strategy_family", "heuristic")
        reason  = req.get("reason", "")
        self._log.info("  [OptimizationAgent] Running refinement: family=%s reason=%s",
                       family, reason)
        extra = []
        if family == "ai":
            for name in ("ai_full", "ai_routing"):
                c = self._run_strategy(name + "_refined", circuit)
                if c:
                    extra.append(c)
        elif family == "layout":
            # Multiple layout seeds
            for seed in (7, 13, 99, 137):
                try:
                    r = transpile(circuit, coupling_map=self._coupling_map,
                                  basis_gates=self.bp.basis_gates,
                                  optimization_level=3, seed_transpiler=seed)
                    extra.append(CandidateCircuit(
                        circuit=r, strategy=f"layout_seed_{seed}",
                        depth=r.depth(), n_gates=r.size(),
                        n_nonlocal=r.num_nonlocal_gates(), transpile_time_s=0.0,
                    ))
                except Exception:
                    pass
        return extra

    def _run_disagreement_retry(self, circuit, ctx: Dict) -> List[CandidateCircuit]:
        """Run a retry specifically prompted by a peer challenge."""
        self._log.info("  [OptimizationAgent] Disagreement retry: %s", ctx.get("objection","")[:60])
        extra = []
        # Force a conservative layout-based approach as a sanity candidate
        for seed in (21, 55):
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates,
                              optimization_level=3, seed_transpiler=seed)
                extra.append(CandidateCircuit(
                    circuit=r, strategy=f"disagreement_retry_{seed}",
                    depth=r.depth(), n_gates=r.size(),
                    n_nonlocal=r.num_nonlocal_gates(), transpile_time_s=0.0,
                ))
            except Exception:
                pass
        return extra

    def _check_all_worse(self, candidates: List[CandidateCircuit]) -> None:
        """If ALL candidates are worse than baseline depth, self-report."""
        if not candidates:
            return
        baseline_msg = self.bus.latest_on(Topic.BACKEND_PROFILED)
        if not baseline_msg:
            return
        best = candidates[0]
        if best.n_nonlocal > self.cp.n_nonlocal * 1.15:
            self.emit(Topic.STRATEGY_FAILED, {
                "reason": (
                    f"Best candidate has {best.n_nonlocal} nonlocal gates "
                    f"vs original {self.cp.n_nonlocal}. All strategies underperformed."
                ),
                "best_strategy": best.strategy,
                "best_nonlocal": best.n_nonlocal,
                "original_nonlocal": self.cp.n_nonlocal,
            })

    def _build_justification(self, cand: CandidateCircuit) -> StrategyJustification:
        """Explain WHY this strategy's output is worth submitting."""
        bl = self._baseline_metrics
        bl_depth    = bl.get("depth",     cand.depth)
        bl_nonlocal = bl.get("n_nonlocal", cand.n_nonlocal)
        bl_gates    = bl.get("n_gates",    cand.n_gates)

        dd = _pct_j(bl_depth,    cand.depth)
        nd = _pct_j(bl_nonlocal, cand.n_nonlocal)
        gd = _pct_j(bl_gates,    cand.n_gates)

        # Build a concrete claim sentence
        parts = []
        if dd < -1:  parts.append(f"depth reduced by {abs(dd):.1f}%")
        elif dd > 1: parts.append(f"depth increased by {dd:.1f}% (routing overhead)")
        if nd < -1:  parts.append(f"SWAP count reduced by {abs(nd):.1f}%")
        elif nd > 1: parts.append(f"SWAP overhead: {nd:.1f}% more 2-qubit gates")
        if not parts:
            parts.append("no significant structural change vs baseline")

        claim = f"Strategy '{cand.strategy}': " + "; ".join(parts) + "."

        # Strategy-specific reasoning
        reasoning_map = {
            "qiskit_l3":          "Qiskit standard optimization level 3 with seed tuning.",
            "commutation_sweep":  "Applied CommutativeCancellation + CXCancellation passes to merge gate sequences.",
            "layout_search":      "Searched multiple initial qubit layouts; selected the one minimising depth+SWAP score.",
            "ai_routing":         "AI-powered qubit routing (local mode) replaces SABRE; optimises qubit assignment.",
            "ai_full":            "AI routing + linear function synthesis; collapses CNOT chains into fewer native gates.",
            "ai_hybrid_pm":       "Full AI-augmented pass manager: routing + synthesis + layout in one pass.",
        }
        reasoning = reasoning_map.get(cand.strategy, f"Custom transpilation strategy '{cand.strategy}'.")
        conf = 0.85 if bl else 0.60  # confidence higher when we have a baseline to compare against

        return StrategyJustification(
            strategy=cand.strategy,
            claim=claim,
            depth_delta_pct=dd,
            nonlocal_delta_pct=nd,
            gates_delta_pct=gd,
            confidence=conf,
            reasoning=reasoning,
            vs_baseline=bl,
        )

    # ── Phase 2: Post-routing physical circuit optimizer ─────────────────────

    def _post_route_optimize(self, circuit: QuantumCircuit) -> QuantumCircuit:
        """
        Apply optimization passes to the ALREADY ROUTED physical circuit.
        This is the critical differentiator: Qiskit L3 only optimizes the
        logical circuit before routing. We re-optimize AFTER routing, where
        new gate cancellations become possible due to SWAP decomposition.
        """
        try:
            from qiskit.transpiler.passes import (
                CommutativeCancellation,
                Optimize1qGatesDecomposition,
                RemoveResetInZeroState,
                InverseCancellation,
            )
            from qiskit.circuit.library import CXGate, HGate, XGate
            # Pass sequence: commutation → 1q merge → inverse pairs → reset cleanup
            passes = [
                CommutativeCancellation(),
                Optimize1qGatesDecomposition(basis=self.bp.basis_gates or ['cx','u','rz','sx','x']),
                InverseCancellation([CXGate(), HGate(), XGate()]),
                RemoveResetInZeroState(),
            ]
            # Second pass: commutation often exposes more cancellations after 1q merge
            passes += [
                CommutativeCancellation(),
                Optimize1qGatesDecomposition(basis=self.bp.basis_gates or ['cx','u','rz','sx','x']),
            ]
            pm = PassManager(passes)
            result = pm.run(circuit)
            self._log.debug("  [post_route] depth %d → %d", circuit.depth(), result.depth())
            return result
        except Exception as e:
            self._log.debug("  [post_route_optimize] skipped: %s", e)
            return circuit

    # ── concrete strategies ───────────────────────────────────────────────────

    def _qiskit(self, circuit: QuantumCircuit, level: int) -> QuantumCircuit:
        return transpile(circuit, coupling_map=self._coupling_map,
                         basis_gates=self.bp.basis_gates,
                         optimization_level=level, seed_transpiler=42 + level)

    def _commutation_sweep(self, circuit: QuantumCircuit) -> QuantumCircuit:
        try:
            from qiskit.transpiler.passes import (
                CommutativeCancellation, Optimize1qGatesDecomposition,
            )
            # CXCancellation was renamed in newer Qiskit; try both
            try:
                from qiskit.transpiler.passes import CXCancellation
            except ImportError:
                try:
                    from qiskit.transpiler.passes import CXCancellationPass as CXCancellation
                except ImportError:
                    CXCancellation = None

            base = self._qiskit(circuit, 2)
            passes = [CommutativeCancellation()]
            if CXCancellation is not None:
                passes.append(CXCancellation())
            passes.append(Optimize1qGatesDecomposition(basis=self.bp.basis_gates))
            pm = PassManager(passes)
            return pm.run(base)
        except Exception as e:
            # Fallback to l2 if commutation sweep fails
            self._log.debug("  [commutation_sweep] fallback: %s", e)
            return self._qiskit(circuit, 2)

    def _layout_search(self, circuit: QuantumCircuit) -> QuantumCircuit:
        best_result, best_score = None, float("inf")
        n = circuit.num_qubits
        best_q = self.bp.best_qubits[:min(n * 2, len(self.bp.best_qubits))]
        layouts = []
        for start in range(0, max(1, len(best_q) - n + 1), max(1, n // 2)):
            layout = best_q[start:start + n]
            if len(layout) == n:
                layouts.append(layout)
        if not layouts:
            layouts = [list(range(n))]
        for layout in layouts[:4]:
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates, optimization_level=3,
                              initial_layout=layout, seed_transpiler=99)
                score = r.depth() + r.num_nonlocal_gates()
                if score < best_score:
                    best_score, best_result = score, r
            except Exception:
                continue
        return best_result

    def _ai_routing(self, circuit: QuantumCircuit) -> QuantumCircuit:
        from qiskit_ibm_transpiler.ai.routing import AIRouting
        cm = copy.deepcopy(self._coupling_map)
        cm.make_symmetric()
        pm = generate_preset_pass_manager(optimization_level=self.opt_level,
                                          coupling_map=cm, basis_gates=self.bp.basis_gates)
        ai = AIRouting(coupling_map=cm, optimization_level=self.opt_level,
                       layout_mode="optimize", local_mode=True)
        pm.layout._tasks[2 if self.opt_level > 1 else 3][0].tasks = (ai,)
        pm.routing = None
        return pm.run(circuit)

    def _ai_full(self, circuit: QuantumCircuit) -> QuantumCircuit:
        from qiskit_ibm_transpiler.ai.routing import AIRouting
        from qiskit_ibm_transpiler.ai.synthesis import AILinearFunctionSynthesis
        from qiskit_ibm_transpiler.ai.collection import CollectLinearFunctions
        cm = copy.deepcopy(self._coupling_map)
        cm.make_symmetric()
        ai  = AIRouting(coupling_map=cm, optimization_level=self.opt_level,
                        layout_mode="optimize", local_mode=True)
        synth = AILinearFunctionSynthesis(coupling_map=cm, local_mode=True)
        cf  = CollectLinearFunctions(do_commutative_analysis=True)
        cb  = CollectLinearFunctions(do_commutative_analysis=True, collect_from_back=True)
        return PassManager([ai, cf, synth, cb, synth]).run(circuit)

    def _ai_hybrid_pm(self, circuit: QuantumCircuit) -> QuantumCircuit:
        from qiskit_ibm_transpiler import generate_ai_pass_manager
        cm = copy.deepcopy(self._coupling_map)
        cm.make_symmetric()
        pm = generate_ai_pass_manager(
            coupling_map=cm, optimization_level=self.opt_level,
            ai_optimization_level=self.opt_level, ai_layout_mode="optimize",
            include_ai_synthesis=True,
        )
        return pm.run(circuit)

    # ── Phase 1: New differentiated strategies ────────────────────────────────

    def _depth_first(self, circuit: QuantumCircuit) -> QuantumCircuit:
        """
        Depth-first optimization: aggressive depth reduction.
        Tries 5 random seeds with L3, returns shallowest result.
        Strategy focus = DEPTH. Noise Agent will critique fidelity.
        """
        best, best_depth = None, float('inf')
        for seed in [7, 13, 42, 99, 137]:
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates,
                              optimization_level=3, seed_transpiler=seed)
                if r.depth() < best_depth:
                    best_depth, best = r.depth(), r
            except Exception:
                continue
        if best is None:
            return self._qiskit(circuit, 3)
        best.name = f"depth_first(seed_best={best_depth})"
        return best

    def _noise_aware(self, circuit: QuantumCircuit) -> QuantumCircuit:
        """
        Noise-aware optimization: minimize 2-qubit gates on the BEST qubits
        (ranked by T1/T2 quality). Prefers layouts that avoid noisy edges.
        Strategy focus = FIDELITY. Will agree with Noise Agent.
        """
        n = circuit.num_qubits
        # best_qubits is pre-sorted by T1*T2 quality in BackendProfile
        top = self.bp.best_qubits[:min(n, len(self.bp.best_qubits))]
        if len(top) < n:
            top = list(range(n))
        # Try layouts anchored on the highest-quality qubit cluster
        best, best_score = None, float('inf')
        for start in range(min(3, max(1, len(top) - n + 1))):
            layout = top[start:start + n]
            if len(layout) < n:
                layout = top[:n] if len(top) >= n else list(range(n))
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates, optimization_level=3,
                              initial_layout=layout, seed_transpiler=77)
                # Optimise for low nonlocal count (proxy for fidelity)
                score = r.num_nonlocal_gates() * 3 + r.depth()
                if score < best_score:
                    best_score, best = score, r
            except Exception:
                continue
        return best if best else self._qiskit(circuit, 2)

    def _swap_minimize(self, circuit: QuantumCircuit) -> QuantumCircuit:
        """
        SWAP minimization: multiple SABRE routing attempts, pick fewest SWAPs.
        Reduces fidelity-killing SWAP overhead on NISQ devices.
        """
        best, best_swaps = None, float('inf')
        for seed in [3, 17, 31, 53, 71]:
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates, optimization_level=3,
                              seed_transpiler=seed)
                # Count SWAP gates as proxy
                n_swap = sum(1 for inst in r if inst.operation.name == 'swap')
                n_cx   = r.num_nonlocal_gates()
                score  = n_swap * 3 + n_cx  # SWAPs are expensive
                if score < best_swaps:
                    best_swaps, best = score, r
            except Exception:
                continue
        return best if best else self._qiskit(circuit, 3)

    def _multi_seed_l3(self, circuit: QuantumCircuit) -> QuantumCircuit:
        """
        Multi-seed L3: like Qiskit L3 but exhaustively tries 8 seeds and
        selects the best by combined depth + nonlocal score.
        The current baseline uses only seed=42 — this is its direct challenger.
        """
        SEEDS = [7, 13, 42, 99, 137, 211, 311, 401]
        best, best_score = None, float('inf')
        for seed in SEEDS:
            if self.is_strategy_blacklisted(f"seed_{seed}"):
                continue
            try:
                r = transpile(circuit, coupling_map=self._coupling_map,
                              basis_gates=self.bp.basis_gates,
                              optimization_level=3, seed_transpiler=seed)
                score = r.depth() * 0.6 + r.num_nonlocal_gates() * 0.4
                if score < best_score:
                    best_score, best = score, r
            except Exception:
                continue
        return best if best else self._qiskit(circuit, 3)

    def _wrap_original(self, circuit: QuantumCircuit) -> CandidateCircuit:
        return CandidateCircuit(
            circuit=circuit, strategy="original",
            depth=circuit.depth(), n_gates=circuit.size(),
            n_nonlocal=circuit.num_nonlocal_gates(), transpile_time_s=0.0,
        )


def _pct_j(before: float, after: float) -> float:
    """Percentage change: negative = improvement (after < before)."""
    if abs(before) < 1e-9:
        return 0.0
    return (after - before) / abs(before) * 100
