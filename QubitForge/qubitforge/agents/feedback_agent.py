# -*- coding: utf-8 -*-
"""
Agent 6 (Autonomous): Feedback Agent — The Loop Controller
===========================================================
Not just a rule engine — a self-learning adaptive controller.

The key upgrade here is that the FeedbackAgent is NO LONGER just called
at the end of each iteration. It NOW subscribes to ALL major topic events
and fires mid-iteration corrections.

Autonomous behaviors:
  - Reacts to FIDELITY_ANOMALY mid-iteration: immediately blacklists
    the offending strategy via STRATEGY_BLACKLISTED, without waiting
    for the DecisionAgent to finish
  - Reacts to HYPOTHESIS_PUBLISHED: if CircuitAnalysisAgent published
    a high-confidence hypothesis early, the FeedbackAgent absorbs it
    and updates its strategy bias BEFORE the iteration completes
  - Reacts to STRATEGY_FAILED: resets the strategy pool and forces
    a layout-focused retry on the spot
  - Reacts to DECISION_VETOED: notes that something is wrong with
    the coupling map and adjusts next iteration accordingly
  - Maintains a cross-iteration strategy effectiveness model:
    tracks which strategies consistently produce good results
    and biases future iterations toward them
  - Publishes CONSENSUS_REACHED when agents agree on a good result,
    and LOOP_STOP_REQUESTED to terminate the loop early
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from ..core.agent_base import AutonomousAgent
from ..core.message_bus import AgentMessageBus, Topic, Priority
from .decision_agent import DecisionResult

logger = logging.getLogger("qubitforge.feedback")


@dataclass
class ActionPlan:
    """Structured directive issued by the FeedbackAgent after each iteration."""
    should_continue: bool
    reason: str
    next_optimization_level: int
    preferred_strategy: Optional[str]
    skip_ai: bool
    adjust_weights: Optional[Dict[str, float]]
    constraint_tightening: bool
    iteration_limit_reached: bool
    mid_iteration_corrections: List[str] = field(default_factory=list)
    diagnostics: Dict[str, Any] = field(default_factory=dict)


class FeedbackAgent(AutonomousAgent):
    """
    Adaptive, self-learning feedback controller.

    Subscribes to (REACTIVE — fires DURING the current iteration):
      - FIDELITY_ANOMALY        → immediately blacklist offending strategy
      - HYPOTHESIS_PUBLISHED    → absorb peer reasoning into strategy model
      - STRATEGY_FAILED         → reset pool, force layout focus
      - DECISION_VETOED         → note coupling issue, adjust next iteration
      - NOISE_MODEL_SUSPECT     → increase conservatism for next iteration
      - AGENT_DISAGREEMENT      → note structural concern, lower confidence threshold

    Called explicitly (POST-ITERATION):
      - run(decision_result) → ActionPlan
    """

    def __init__(self, bus: AgentMessageBus, max_iterations: int = 3):
        super().__init__(bus, "FeedbackAgent")
        self.max_iterations = max_iterations
        self._history: List[DecisionResult] = []
        # Cross-iteration strategy effectiveness: strategy → list of scores (lower=better)
        self._strategy_scores: Dict[str, List[float]] = {}
        # Mid-iteration state accumulated from reactive handlers
        self._mid_corrections: List[str] = []
        self._force_skip_ai: bool = False
        self._force_layout_focus: bool = False
        self._lower_confidence_threshold: bool = False
        self._coupling_concern: bool = False
        self._conservative_mode: bool = False
        self._absorbed_hypotheses: List[Dict] = []

    def _register_subscriptions(self):
        self.bus.subscribe(Topic.FIDELITY_ANOMALY,      self._on_fidelity_anomaly)
        self.bus.subscribe(Topic.HYPOTHESIS_PUBLISHED,  self._on_hypothesis)
        self.bus.subscribe(Topic.STRATEGY_FAILED,       self._on_strategy_failed)
        self.bus.subscribe(Topic.DECISION_VETOED,       self._on_decision_vetoed)
        self.bus.subscribe(Topic.NOISE_MODEL_SUSPECT,   self._on_noise_suspect)
        self.bus.subscribe(Topic.AGENT_DISAGREEMENT,    self._on_disagreement)

    # ── reactive mid-iteration handlers ──────────────────────────────────────

    def _on_fidelity_anomaly(self, msg) -> None:
        """Immediately blacklist the offending strategy mid-iteration."""
        strategy = msg.payload.get("strategy", "")
        fidelity = msg.payload.get("fidelity", 0.0)
        if strategy:
            self._log.warning(
                "  [FeedbackAgent] ← FIDELITY_ANOMALY mid-iter: blacklisting '%s' (f=%.3f)",
                strategy, fidelity,
            )
            correction = f"Blacklisted '{strategy}' (fidelity anomaly: {fidelity:.3f})"
            self._mid_corrections.append(correction)
            # Immediately publish blacklist so OptimizationAgent reacts
            self.blacklist_strategy(strategy, f"Fidelity anomaly: {fidelity:.3f}")

    def _on_hypothesis(self, msg) -> None:
        """Absorb peer hypotheses to inform upcoming ActionPlan."""
        agent      = msg.payload.get("agent", "?")
        claim      = msg.payload.get("claim", "")
        confidence = msg.payload.get("confidence", 0.0)
        action     = msg.payload.get("suggested_action", "")

        if confidence < 0.60:
            return

        self._log.info(
            "  [FeedbackAgent] ← HYPOTHESIS from %s (conf=%.2f): '%s'",
            agent, confidence, claim[:70],
        )
        self._absorbed_hypotheses.append(msg.payload)

        # React to specific suggested actions
        if action == "prefer_layout_search":
            self._force_layout_focus = True
            self._mid_corrections.append(f"Layout focus: {agent} hypothesis (conf={confidence:.2f})")
        elif action in ("blacklist_strategy", ) and msg.payload.get("suggested_action", "").startswith("blacklist"):
            # e.g. "blacklist_strategy:ai_routing"
            parts = action.split(":")
            if len(parts) == 2:
                self.blacklist_strategy(parts[1], f"Recommended by {agent}")

    def _on_strategy_failed(self, msg) -> None:
        """All strategies underperformed — force layout focus next iteration."""
        self._force_layout_focus = True
        self._force_skip_ai = True
        correction = "All strategies underperformed — forced layout focus and skipped AI"
        self._mid_corrections.append(correction)
        self._log.warning("  [FeedbackAgent] ← STRATEGY_FAILED: %s", correction)

    def _on_decision_vetoed(self, msg) -> None:
        """Coupling constraint violated — note for next iteration."""
        self._coupling_concern = True
        correction = f"Coupling veto: {msg.payload.get('reason', '')[:60]}"
        self._mid_corrections.append(correction)
        self._log.warning("  [FeedbackAgent] ← DECISION_VETOED: noting coupling concern")

    def _on_noise_suspect(self, msg) -> None:
        """Noise model is unreliable — increase conservatism."""
        self._conservative_mode = True
        self._mid_corrections.append(
            f"Conservative mode: noise model confidence={msg.payload.get('noise_confidence',0):.2f}"
        )
        self._log.info("  [FeedbackAgent] ← NOISE_MODEL_SUSPECT: conservative mode ON")

    def _on_disagreement(self, msg) -> None:
        """Structural disagreement detected — lower confidence threshold for early stop."""
        self._lower_confidence_threshold = True
        self._mid_corrections.append(
            f"Structural concern: {msg.payload.get('objection','')[:60]}"
        )
        self._log.info("  [FeedbackAgent] ← AGENT_DISAGREEMENT: lowering confidence threshold")

    # ── primary post-iteration action ─────────────────────────────────────────

    def run(self, result: DecisionResult) -> ActionPlan:
        self._history.append(result)
        iteration = result.iteration

        # Record strategy effectiveness
        best = result.best_circuit
        self._strategy_scores.setdefault(best.strategy, []).append(best.score)

        plan = self._decide(result, iteration)

        self._log.info(
            "[FeedbackAgent] iter=%d | continue=%s | reason='%s' | "
            "mid_corrections=%d | next_opt_level=%d | prefer='%s' | skip_ai=%s",
            iteration, plan.should_continue, plan.reason,
            len(plan.mid_iteration_corrections),
            plan.next_optimization_level, plan.preferred_strategy, plan.skip_ai,
        )

        # Publish terminal signals
        if not plan.should_continue:
            self.emit(Topic.LOOP_STOP_REQUESTED, {
                "reason": plan.reason,
                "iteration": iteration,
                "best_strategy": best.strategy,
            })
            # If high confidence → also publish CONSENSUS_REACHED
            if result.confidence >= 0.7:
                self.emit(Topic.CONSENSUS_REACHED, {
                    "strategy": best.strategy,
                    "confidence": result.confidence,
                    "fidelity": result.best_simulation.estimated_fidelity,
                })

        # Reset mid-iteration state for next iteration
        corrections = list(self._mid_corrections)
        self._mid_corrections.clear()
        self._absorbed_hypotheses.clear()
        plan.mid_iteration_corrections = corrections

        return plan

    # ── decision logic ────────────────────────────────────────────────────────

    def _decide(self, result: DecisionResult, iteration: int) -> ActionPlan:
        best = result.best_circuit
        sim  = result.best_simulation

        # Confidence threshold is lower if structural concerns were raised
        early_stop_threshold = 0.50 if self._lower_confidence_threshold else 0.70
        self._lower_confidence_threshold = False   # reset

        # ── 1. Iteration limit ────────────────────────────────────────────────
        if iteration >= self.max_iterations - 1:
            return self._make_plan(
                should_continue=False,
                reason=f"Iteration limit ({self.max_iterations}) reached",
                opt_level=3, prefer=None, skip_ai=False,
                weights=None, tighten=False, limit=True,
            )

        # ── 2. Convergence ────────────────────────────────────────────────────
        if len(self._history) >= 2:
            prev = self._history[-2]
            same_strategy = prev.best_circuit.strategy == best.strategy
            depth_stale   = abs(prev.best_circuit.depth - best.depth) <= 1
            fidelity_stale = abs(
                prev.best_simulation.estimated_fidelity - sim.estimated_fidelity
            ) < 0.005
            if same_strategy and depth_stale and fidelity_stale:
                return self._make_plan(
                    should_continue=False,
                    reason="Converged: same winner, depth and fidelity unchanged",
                    opt_level=3, prefer=best.strategy, skip_ai=False,
                    weights=None, tighten=False, limit=False,
                )

        # ── 3. Mid-iteration corrections already forced skip-AI ───────────────
        if self._force_skip_ai:
            self._force_skip_ai = False
            return self._make_plan(
                should_continue=True,
                reason="Mid-iter: strategy failure forced AI skip + layout focus",
                opt_level=2, prefer="layout_search", skip_ai=True,
                weights={"fidelity": 0.45, "depth": 0.30, "n_nonlocal": 0.15,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=True, limit=False,
            )

        # ── 4. Coupling concern ───────────────────────────────────────────────
        if self._coupling_concern:
            self._coupling_concern = False
            return self._make_plan(
                should_continue=True,
                reason="Coupling constraint violation noted. Tightening connectivity constraints.",
                opt_level=3, prefer="layout_search", skip_ai=False,
                weights=None, tighten=True, limit=False,
            )

        # ── 5. Critical fidelity ──────────────────────────────────────────────
        if sim.estimated_fidelity < 0.30:
            return self._make_plan(
                should_continue=True,
                reason=f"Fidelity critically low ({sim.estimated_fidelity:.3f}). Heuristic fallback.",
                opt_level=2, prefer="qiskit_l3", skip_ai=True,
                weights={"fidelity": 0.55, "depth": 0.20, "n_nonlocal": 0.15,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=False, limit=False,
            )

        # ── 6. AI dominated the bottom ────────────────────────────────────────
        ai_strategies = {"ai_routing", "ai_full", "ai_hybrid_pm"}
        worst_two = {s for s, _ in sorted(result.pareto_scores.items(), key=lambda x: x[1])[:2]}
        if len(ai_strategies & worst_two) >= 2 and best.strategy not in ai_strategies:
            return self._make_plan(
                should_continue=True,
                reason="AI strategies in bottom-2. Heuristic-only focus.",
                opt_level=3, prefer="layout_search", skip_ai=True,
                weights=None, tighten=True, limit=False,
            )

        # ── 7. Hypothesis-driven layout focus ─────────────────────────────────
        if self._force_layout_focus:
            self._force_layout_focus = False
            return self._make_plan(
                should_continue=True,
                reason="Peer hypothesis recommended layout focus.",
                opt_level=3, prefer="layout_search", skip_ai=False,
                weights={"fidelity": 0.20, "depth": 0.45, "n_nonlocal": 0.25,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=False, limit=False,
            )

        # ── 8. Depth stagnant ─────────────────────────────────────────────────
        orig_depth = self._history[0].best_circuit.depth
        depth_ratio = best.depth / max(orig_depth, 1)
        if depth_ratio > 0.85:
            return self._make_plan(
                should_continue=True,
                reason=f"Depth at {depth_ratio:.1%} of original. Escalating layout search.",
                opt_level=3, prefer="layout_search", skip_ai=False,
                weights={"fidelity": 0.20, "depth": 0.45, "n_nonlocal": 0.25,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=False, limit=False,
            )

        # ── 9. High non-local count ───────────────────────────────────────────
        if best.n_nonlocal > 10:
            return self._make_plan(
                should_continue=True,
                reason=f"High non-local gates ({best.n_nonlocal}). Engaging AI synthesis.",
                opt_level=3, prefer="ai_full", skip_ai=False,
                weights={"fidelity": 0.30, "depth": 0.20, "n_nonlocal": 0.40,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=False, limit=False,
            )

        # ── 10. High confidence + known best strategy ─────────────────────────
        known_best = self._effective_best_strategy()
        if result.confidence >= early_stop_threshold and not result.needs_further_iteration:
            return self._make_plan(
                should_continue=False,
                reason=f"High confidence ({result.confidence:.2f}) ≥ threshold "
                       f"({early_stop_threshold}). Early stopping.",
                opt_level=3, prefer=known_best or best.strategy, skip_ai=False,
                weights=None, tighten=False, limit=False,
            )

        # ── 11. Conservative mode: widen search ──────────────────────────────
        if self._conservative_mode:
            return self._make_plan(
                should_continue=True,
                reason="Conservative mode active (noise model suspect). Widening search.",
                opt_level=3, prefer=known_best, skip_ai=False,
                weights={"fidelity": 0.50, "depth": 0.20, "n_nonlocal": 0.20,
                         "n_gates": 0.05, "err_acc": 0.05},
                tighten=False, limit=False,
            )

        # ── 12. Default ───────────────────────────────────────────────────────
        return self._make_plan(
            should_continue=True,
            reason="Moderate result. Continuing with cross-iteration best strategy bias.",
            opt_level=3, prefer=known_best or best.strategy, skip_ai=False,
            weights=None, tighten=False, limit=False,
        )

    # ── helpers ───────────────────────────────────────────────────────────────

    def _make_plan(
        self, should_continue: bool, reason: str, opt_level: int,
        prefer: Optional[str], skip_ai: bool,
        weights: Optional[Dict], tighten: bool, limit: bool,
    ) -> ActionPlan:
        return ActionPlan(
            should_continue=should_continue,
            reason=reason,
            next_optimization_level=opt_level,
            preferred_strategy=prefer,
            skip_ai=skip_ai,
            adjust_weights=weights,
            constraint_tightening=tighten,
            iteration_limit_reached=limit,
        )

    def _effective_best_strategy(self) -> Optional[str]:
        """
        Return the strategy with the best mean score across ALL iterations.
        This is the cross-iteration learning: the FeedbackAgent remembers
        what worked, not just what happened this round.
        """
        if not self._strategy_scores:
            return None
        return min(
            self._strategy_scores,
            key=lambda s: sum(self._strategy_scores[s]) / len(self._strategy_scores[s]),
        )
