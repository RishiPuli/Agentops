# -*- coding: utf-8 -*-
"""
Agent 5 (Autonomous): Decision Agent
=====================================
Not just a scorer — an adversarial validator and active requester.

Autonomous behaviors:
  - Reacts to DECISION_VETOED (BackendAgent veto): overrides the winning
    choice and falls back to the next-best non-vetoed candidate
  - Has an internal "devil's advocate" mode: for each finalist, generates
    one argument AGAINST choosing it, then weighs the objections
  - Publishes REFINEMENT_REQUESTED: if NO candidate is clearly better
    than baseline, asks OptimizationAgent for more candidates before deciding
  - Publishes HYPOTHESIS_PUBLISHED: shares its reasoning about WHY
    a particular strategy won — feeds into FeedbackAgent's model
  - Reacts to AGENT_DISAGREEMENT: if CircuitAnalysisAgent challenged
    the winner, re-evaluates with stricter structural constraints
  - Updates OptimizationAgent's Bayesian model: records win/loss for
    the winner and runner-up respectively
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from ..core.agent_base import AutonomousAgent
from ..core.message_bus import AgentMessageBus, Topic, Priority
from ..core.reasoning import (
    AgentReasoning, AgentConflict, TradeOffResolution, compute_adaptive_weights,
)
from .optimization_agent import CandidateCircuit
from .noise_simulation_agent import SimulationResult
from .circuit_analysis_agent import CircuitProfile
from .backend_intelligence_agent import BackendProfile

logger = logging.getLogger("qubitforge.decision")


@dataclass
class DecisionResult:
    best_circuit: CandidateCircuit
    best_simulation: SimulationResult
    pareto_scores: Dict[str, float]
    objective_breakdown: Dict[str, Dict[str, float]]
    iteration: int
    confidence: float
    recommendation: str
    needs_further_iteration: bool
    vetoed_strategies: Set[str]
    devil_advocate_notes: Dict[str, str]     # strategy -> argument against
    conflicts: List                          # List[AgentConflict]
    resolutions: List                        # List[TradeOffResolution]
    weight_rationale: str = ""              # why these weights were chosen


class DecisionAgent(AutonomousAgent):
    """
    Multi-objective Pareto selector with adversarial self-validation.

    Subscribes to:
      - DECISION_VETOED      → override selection immediately
      - AGENT_DISAGREEMENT   → re-evaluate with structural penalty applied

    Publishes:
      - DECISION_MADE            (winner announcement for all peers)
      - REFINEMENT_REQUESTED     (asks OptimizationAgent for more candidates)
      - HYPOTHESIS_PUBLISHED     (explains reasoning behind the decision)
    """

    DEFAULT_WEIGHTS = {
        "fidelity":   0.35,
        "depth":      0.25,
        "n_nonlocal": 0.25,
        "n_gates":    0.10,
        "err_acc":    0.05,
    }

    MIN_FIDELITY = 0.50
    # If winner improves baseline by less than this → request refinement
    REFINEMENT_THRESHOLD = 0.05

    def __init__(
        self,
        bus: AgentMessageBus,
        backend_profile: BackendProfile,
        circuit_profile: CircuitProfile,
        baseline_metrics: Optional[Dict[str, float]] = None,
        weights: Optional[Dict[str, float]] = None,
        iteration: int = 0,
    ):
        super().__init__(bus, "DecisionAgent")
        self.bp = backend_profile
        self.cp = circuit_profile
        self.baseline = baseline_metrics or {}
        self._iteration = iteration
        self._vetoed: Set[str] = set()
        self._structural_penalty_active: bool = False

        # Adaptive weights: computed from backend noise + circuit structure
        adaptive_w, self._weight_rationale = compute_adaptive_weights(
            mean_cx_error=backend_profile.mean_cx_error,
            n_qubits=circuit_profile.n_qubits,
            circuit_depth=circuit_profile.depth,
            entanglement_density=circuit_profile.entanglement_density,
        )
        # Caller-supplied weights override adaptive (e.g. FeedbackAgent adjustments)
        self.weights = weights if weights is not None else adaptive_w
        self._log.info(
            "[DecisionAgent] Adaptive weights: %s | Rationale: %s",
            {k: round(v, 2) for k, v in self.weights.items()},
            self._weight_rationale[:80],
        )

        # Collected conflicts and resolutions for this run
        self._conflicts: List[AgentConflict] = []
        self._resolutions: List[TradeOffResolution] = []
        self._last_reasoning: Optional[AgentReasoning] = None

    def _register_subscriptions(self):
        self.bus.subscribe(Topic.DECISION_VETOED,     self._on_veto)
        self.bus.subscribe(Topic.AGENT_DISAGREEMENT,  self._on_disagreement)

    # ── primary action ────────────────────────────────────────────────────────

    def run(
        self,
        candidates: List[CandidateCircuit],
        simulations: List[SimulationResult],
    ) -> DecisionResult:
        self._log.info(
            "[DecisionAgent] iter=%d | evaluating %d candidates | vetoed=%s | structural_penalty=%s",
            self._iteration, len(candidates), self._vetoed, self._structural_penalty_active,
        )

        # Pair candidates with simulations; skip skipped/vetoed
        paired = self._pair(candidates, simulations)
        if not paired:
            raise RuntimeError("[DecisionAgent] No valid pairs after filtering.")

        # Build objective matrix
        raw = self._build_objective_matrix(paired)

        # Apply structural penalty if CircuitAnalysisAgent challenged us
        if self._structural_penalty_active:
            raw = self._apply_structural_penalty(raw, paired)

        # Normalize + score
        normalized = self._normalize(raw)
        scores = self._score(normalized)

        # Devil's advocate: generate counter-argument for each top-2 candidate
        top_strategies = sorted(scores, key=scores.__getitem__, reverse=True)[:2]
        devil_notes = {s: self._devil_advocate(s, paired, raw) for s in top_strategies}

        # Apply devil's advocate penalty (small, 5% max)
        for strategy, note in devil_notes.items():
            if "critical" in note.lower():
                scores[strategy] *= 0.95
                self._log.info("  [DecisionAgent] 😈 Devil's advocate penalised '%s'", strategy)

        # Select winner
        best_strategy = max(scores, key=scores.__getitem__)
        best_cand, best_sim = next(
            (c, s) for c, s in paired if c.strategy == best_strategy
        )

        confidence      = self._compute_confidence(scores, best_strategy)
        needs_more      = self._needs_further_iteration(best_cand, best_sim, confidence)
        recommendation  = self._build_recommendation(best_cand, best_sim, confidence)

        # Check if winner barely beats baseline → request refinement
        if self.baseline:
            baseline_score = (
                self.baseline.get("depth", 999) * 0.4
                + self.baseline.get("n_nonlocal", 999) * 0.4
                + self.baseline.get("n_gates", 999) * 0.2
            )
            winner_score = best_cand.score
            improvement = (baseline_score - winner_score) / max(baseline_score, 1)
            if improvement < self.REFINEMENT_THRESHOLD:
                self._log.info(
                    "  [DecisionAgent] Improvement %.2f%% < threshold. "
                    "Requesting refinement from OptimizationAgent.", improvement * 100,
                )
                self.emit(Topic.REFINEMENT_REQUESTED, {
                    "reason": f"Winner only {improvement*100:.1f}% better than baseline.",
                    "strategy_family": "layout",
                    "winner": best_strategy,
                }, priority=Priority.URGENT)

        # Publish winner for all peers
        self.emit(Topic.DECISION_MADE, {
            "winner":      best_strategy,
            "depth":       best_cand.depth,
            "n_nonlocal":  best_cand.n_nonlocal,
            "n_gates":     best_cand.n_gates,
            "fidelity":    round(best_sim.estimated_fidelity, 4),
            "confidence":  round(confidence, 3),
            "iteration":   self._iteration,
        })

        # Publish reasoning hypothesis
        self.hypothesize(
            claim=(f"Strategy '{best_strategy}' wins with score {scores[best_strategy]:.3f}. "
                   f"Confidence {confidence:.2f}. "
                   + (f"Devil's advocate: {devil_notes.get(best_strategy, 'none')[:80]}"
                      if best_strategy in devil_notes else "")),
            confidence=confidence,
            evidence={
                "winner": best_strategy,
                "scores": {k: round(v, 3) for k, v in scores.items()},
                "devil_notes": devil_notes,
            },
            actionable=False,
        )

        self._log.info(
            "[DecisionAgent] WINNER: %s | score=%.4f | fidelity=%.4f | "
            "depth=%d | nonlocal=%d | confidence=%.2f",
            best_strategy, scores[best_strategy],
            best_sim.estimated_fidelity, best_cand.depth,
            best_cand.n_nonlocal, confidence,
        )

        # Build self-critique reasoning
        self._last_reasoning = self._build_reasoning(
            best_strategy, scores, best_cand, best_sim, confidence,
        )

        # Log any conflict detected vs noise agent's critiques
        conflict = self._detect_conflict_for(best_strategy, paired, scores)
        if conflict:
            self._conflicts.append(conflict)
            resolution = self._resolve_conflict(conflict, best_cand, best_sim, scores)
            self._resolutions.append(resolution)
            self._log.info(
                "[DecisionAgent] CONFLICT DETECTED for '%s': %s | Resolution: %s",
                best_strategy, conflict.conflict_type, resolution.resolution[:80],
            )

        return DecisionResult(
            best_circuit=best_cand,
            best_simulation=best_sim,
            pareto_scores=scores,
            objective_breakdown=raw,
            iteration=self._iteration,
            confidence=confidence,
            recommendation=recommendation,
            needs_further_iteration=needs_more,
            vetoed_strategies=set(self._vetoed),
            devil_advocate_notes=devil_notes,
            conflicts=self._conflicts,
            resolutions=self._resolutions,
            weight_rationale=self._weight_rationale,
        )

    # ── reactive handlers ─────────────────────────────────────────────────────

    def _on_veto(self, msg) -> None:
        """BackendAgent vetoed a strategy — add it to the blocked set."""
        strategy = msg.payload.get("winner", "")
        reason   = msg.payload.get("reason", "")
        if strategy:
            self._vetoed.add(strategy)
            self._log.warning(
                "  [DecisionAgent] ← DECISION_VETOED: blocking '%s'. Reason: %s",
                strategy, reason[:80],
            )

    def _on_disagreement(self, msg) -> None:
        """CircuitAnalysisAgent challenged us — activate structural penalty mode."""
        if msg.payload.get("target") == "DecisionAgent":
            self._structural_penalty_active = True
            self._log.info(
                "  [DecisionAgent] ← AGENT_DISAGREEMENT. "
                "Activating structural penalty for next evaluation."
            )

    # ── devil's advocate ──────────────────────────────────────────────────────

    def _devil_advocate(
        self,
        strategy: str,
        paired: List[Tuple[CandidateCircuit, SimulationResult]],
        raw: Dict[str, Dict[str, float]],
    ) -> str:
        """Generate the strongest argument AGAINST this strategy."""
        cand_sim = {c.strategy: (c, s) for c, s in paired}
        if strategy not in cand_sim:
            return "No data."
        cand, sim = cand_sim[strategy]
        objections = []

        # Fidelity concern
        if sim.estimated_fidelity < self.MIN_FIDELITY:
            objections.append(f"CRITICAL: fidelity={sim.estimated_fidelity:.3f} below {self.MIN_FIDELITY}")
        # Transpile time concern
        if cand.transpile_time_s > 30.0:
            objections.append(f"High latency ({cand.transpile_time_s:.1f}s)")
        # Non-local regression
        if self.baseline:
            orig_nl = self.baseline.get("n_nonlocal", cand.n_nonlocal)
            if cand.n_nonlocal > orig_nl:
                objections.append(f"Non-local increased {orig_nl}→{cand.n_nonlocal}")
        # Depth regression
        if self.baseline:
            orig_d = self.baseline.get("depth", cand.depth)
            if cand.depth > orig_d:
                objections.append(f"Depth increased {orig_d}→{cand.depth}")
        # Simulation was shallow
        if sim.simulation_method == "analytic":
            objections.append("Fidelity from analytic model only (not Aer verified)")

        return "; ".join(objections) if objections else "No significant objections."

    # ── scoring internals ─────────────────────────────────────────────────────

    def _pair(self, candidates, simulations) -> List[Tuple[CandidateCircuit, SimulationResult]]:
        sim_map = {s.strategy: s for s in simulations
                   if s.simulation_depth != "skipped"}
        return [
            (c, sim_map[c.strategy])
            for c in candidates
            if c.strategy in sim_map and c.strategy not in self._vetoed
        ]

    def _build_objective_matrix(self, paired):
        return {
            c.strategy: {
                "fidelity":   s.estimated_fidelity,
                "depth":      c.depth,
                "n_nonlocal": c.n_nonlocal,
                "n_gates":    c.n_gates,
                "err_acc":    s.error_accumulation,
            }
            for c, s in paired
        }

    def _apply_structural_penalty(self, raw, paired) -> Dict:
        """If CircuitAnalysisAgent challenged, penalize candidates that are structurally worse."""
        orig_depth = self.cp.depth
        orig_nl    = self.cp.n_nonlocal
        for strategy, objs in raw.items():
            if objs["depth"] > orig_depth or objs["n_nonlocal"] > orig_nl:
                # Artificially worsen fidelity by 10% to penalize structural regression
                raw[strategy]["fidelity"] *= 0.90
                self._log.info("  [DecisionAgent] Applied structural penalty to '%s'", strategy)
        return raw

    def _normalize(self, raw):
        objectives = list(next(iter(raw.values())).keys())
        obj_vals   = {o: [raw[s][o] for s in raw] for o in objectives}
        obj_min    = {o: min(v) for o, v in obj_vals.items()}
        obj_max    = {o: max(v) for o, v in obj_vals.items()}
        normalized = {}
        for strategy, objs in raw.items():
            normalized[strategy] = {}
            for obj, val in objs.items():
                lo, hi = obj_min[obj], obj_max[obj]
                if hi == lo:
                    normalized[strategy][obj] = 1.0
                    continue
                norm = (val - lo) / (hi - lo)
                if obj in ("depth", "n_nonlocal", "n_gates", "err_acc"):
                    norm = 1.0 - norm
                normalized[strategy][obj] = norm
        return normalized

    def _score(self, normalized):
        return {
            s: sum(self.weights.get(o, 0.0) * v for o, v in objs.items())
            for s, objs in normalized.items()
        }

    def _compute_confidence(self, scores, best) -> float:
        sorted_scores = sorted(scores.values(), reverse=True)
        if len(sorted_scores) < 2:
            return 1.0
        return min((sorted_scores[0] - sorted_scores[1]) * 5.0, 1.0)

    def _needs_further_iteration(self, cand, sim, confidence) -> bool:
        if sim.estimated_fidelity < self.MIN_FIDELITY:
            return True
        if confidence < 0.3:
            return True
        if self.baseline:
            baseline_depth = self.baseline.get("depth", cand.depth)
            if (baseline_depth - cand.depth) / max(baseline_depth, 1) < 0.10:
                return True
        return False

    def _build_recommendation(self, cand, sim, confidence) -> str:
        lines = [
            f"Selected strategy: '{cand.strategy}'",
            f"  Circuit depth    : {cand.depth}",
            f"  Non-local gates  : {cand.n_nonlocal}",
            f"  Total gates      : {cand.n_gates}",
            f"  Est. fidelity    : {sim.estimated_fidelity:.4f}",
            f"  Error acc.       : {sim.error_accumulation:.4f}",
            f"  Confidence       : {confidence:.2f}",
        ]
        if self.baseline:
            b_depth = self.baseline.get("depth", cand.depth)
            b_nl    = self.baseline.get("n_nonlocal", cand.n_nonlocal)
            b_g     = self.baseline.get("n_gates", cand.n_gates)
            lines += [
                f"  vs Qiskit L3 baseline:",
                f"    depth    : {b_depth} → {cand.depth} ({_pct(b_depth, cand.depth):+.1f}%)",
                f"    nonlocal : {b_nl} → {cand.n_nonlocal} ({_pct(b_nl, cand.n_nonlocal):+.1f}%)",
                f"    gates    : {b_g} → {cand.n_gates} ({_pct(b_g, cand.n_gates):+.1f}%)",
            ]
        return "\n".join(lines)


def _pct(before, after) -> float:
    if before == 0:
        return 0.0
    return (after - before) / before * 100


# ─────────────────────────────────────────────────────────────────────────────
# Methods added to DecisionAgent at module level (monkey-patched in for clarity)
# ─────────────────────────────────────────────────────────────────────────────

def _detect_conflict_for(
    self,
    strategy: str,
    paired: List[Tuple],
    scores: Dict[str, float],
) -> Optional["AgentConflict"]:
    """
    Detect conflict between OptimizationAgent's structural claim and
    NoiseSimulationAgent's fidelity observation.
    """
    from ..core.reasoning import AgentConflict
    cand_map = {c.strategy: (c, s) for c, s in paired}
    if strategy not in cand_map:
        return None
    cand, sim = cand_map[strategy]

    if not self.baseline:
        return None

    bl_depth    = self.baseline.get("depth",     cand.depth)
    bl_fidelity = self.baseline.get("fidelity",  sim.estimated_fidelity)
    bl_nonlocal = self.baseline.get("n_nonlocal", cand.n_nonlocal)

    depth_improved    = cand.depth    < bl_depth    * 0.98
    fidelity_improved = sim.estimated_fidelity > bl_fidelity * 1.02
    depth_worsened    = cand.depth    > bl_depth    * 1.05
    fidelity_worsened = sim.estimated_fidelity < bl_fidelity * 0.95

    # Conflict: optimization claims improvement but noise says otherwise
    if depth_improved and fidelity_worsened:
        return AgentConflict(
            strategy=strategy,
            optimization_claim=f"Depth reduced {bl_depth} -> {cand.depth} (-{(bl_depth - cand.depth)/bl_depth*100:.1f}%)",
            noise_critique=f"But fidelity dropped {bl_fidelity:.3f} -> {sim.estimated_fidelity:.3f} ({(sim.estimated_fidelity - bl_fidelity)/max(bl_fidelity,1e-9)*100:+.1f}%)",
            conflict_type="depth_vs_fidelity",
            conflict_severity=abs(sim.estimated_fidelity - bl_fidelity) / max(bl_fidelity, 1e-9),
        )
    if depth_worsened and fidelity_improved:
        return AgentConflict(
            strategy=strategy,
            optimization_claim=f"Routing overhead: depth increased {bl_depth} -> {cand.depth}",
            noise_critique=f"But fidelity improved: {bl_fidelity:.3f} -> {sim.estimated_fidelity:.3f} (fewer SWAPs overall)",
            conflict_type="fidelity_vs_depth",
            conflict_severity=(cand.depth - bl_depth) / max(bl_depth, 1),
        )
    return None


DecisionAgent._detect_conflict_for = _detect_conflict_for


def _resolve_conflict(
    self,
    conflict: "AgentConflict",
    best_cand: "CandidateCircuit",
    best_sim: "SimulationResult",
    scores: Dict[str, float],
) -> "TradeOffResolution":
    """Resolve a conflict between optimization and noise agents."""
    from ..core.reasoning import TradeOffResolution

    w = self.weights
    fidelity_dominant = w.get("fidelity", 0) > 0.35
    depth_dominant    = w.get("depth", 0) > 0.35

    if conflict.conflict_type == "depth_vs_fidelity":
        if fidelity_dominant:
            verdict     = "borderline_accepted"
            resolution  = (
                f"Accepting '{conflict.strategy}' despite fidelity drop, because "
                f"backend is noisy (cx_err={self.bp.mean_cx_error:.4f}) and "
                f"depth reduction is the secondary benefit. Overall Pareto score "
                f"({scores.get(conflict.strategy, 0):.3f}) still leads the field."
            )
        else:
            verdict = "accepted"
            resolution = (
                f"Accepting '{conflict.strategy}'. Depth reduction outweighs the "
                f"small fidelity drop under current weight profile (depth_weight={w.get('depth'):.2f})."
            )
    elif conflict.conflict_type == "fidelity_vs_depth":
        if fidelity_dominant:
            verdict    = "accepted"
            resolution = (
                f"Accepting depth increase for '{conflict.strategy}'. "
                f"Fidelity improvement dominates (weight={w.get('fidelity'):.2f}). "
                "Fewer 2-qubit gate errors outweigh extra decoherence from depth."
            )
        else:
            verdict    = "borderline_accepted"
            resolution = (
                f"Borderline: '{conflict.strategy}' has more depth but better fidelity. "
                "Accepted because overall Pareto score leads; flagged for next iteration."
            )
    else:
        verdict    = "accepted"
        resolution = f"No significant conflict for '{conflict.strategy}'."

    return TradeOffResolution(
        strategy=conflict.strategy,
        conflict=conflict,
        resolution=resolution,
        adaptive_weights_used=dict(w),
        decision_rationale=f"Weight rationale: {self._weight_rationale}",
        confidence=min(best_sim.estimated_fidelity + 0.1, 1.0),
        verdict=verdict,
    )


DecisionAgent._resolve_conflict = _resolve_conflict


def _build_reasoning(
    self,
    best_strategy: str,
    scores: Dict[str, float],
    best_cand: "CandidateCircuit",
    best_sim: "SimulationResult",
    confidence: float,
) -> "AgentReasoning":
    """Self-critique for the decision made this round."""
    from ..core.reasoning import AgentReasoning

    sorted_scores = sorted(scores.values(), reverse=True)
    score_margin  = (sorted_scores[0] - sorted_scores[1]) if len(sorted_scores) > 1 else 0.0

    caveats = []
    if best_sim.simulation_method == "analytic":
        caveats.append("Fidelity is from analytic model only — not verified by Aer simulation.")
    if confidence < 0.30:
        caveats.append(f"Low confidence ({confidence:.2f}) — winner margin is very small.")
    if self._structural_penalty_active:
        caveats.append("Structural penalty was applied (challenger flagged structural regression).")
    if self._vetoed:
        caveats.append(f"Vetoed strategies: {list(self._vetoed)}")

    return AgentReasoning(
        agent="DecisionAgent",
        result_summary=(
            f"Selected '{best_strategy}' with Pareto score {scores[best_strategy]:.3f} "
            f"(margin={score_margin:.3f}). "
            f"Fidelity={best_sim.estimated_fidelity:.4f}, depth={best_cand.depth}, "
            f"nonlocal={best_cand.n_nonlocal}."
        ),
        confidence=confidence,
        reasoning=(
            f"Multi-objective Pareto scoring used weights: {self.weights}. "
            f"Adaptive weight rationale: {self._weight_rationale}. "
            f"Devil's advocate ran on top-2 candidates. "
            f"{len(self._conflicts)} conflict(s) detected and resolved."
        ),
        evidence={
            "winner": best_strategy,
            "score":  round(scores[best_strategy], 4),
            "margin": round(score_margin, 4),
            "fidelity": round(best_sim.estimated_fidelity, 4),
            "weights": self.weights,
        },
        caveats=caveats,
        iteration=self._iteration,
    )


DecisionAgent._build_reasoning = _build_reasoning


def get_reasoning(self) -> Optional["AgentReasoning"]:
    return self._last_reasoning


DecisionAgent.get_reasoning = get_reasoning
