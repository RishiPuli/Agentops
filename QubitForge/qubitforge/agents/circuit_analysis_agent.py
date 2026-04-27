# -*- coding: utf-8 -*-
"""
Agent 1 (Autonomous): Circuit Analysis Agent
=============================================
Not just a metrics extractor — an active reasoner.

Autonomous behaviors:
  - Re-analyzes EACH CANDIDATE circuit (not just the original), screening
    out structurally bad ones before they waste simulation time
  - Publishes hypotheses about WHY a circuit is hard to optimize
  - Reacts to FIDELITY_ANOMALY: if a seemingly simple circuit has low
    fidelity, re-profiles it and publishes a diagnosis
  - Challenges the DecisionAgent if the winner looks structurally worse
    than the original in any critical dimension
  - Maintains depth/nonlocal history to detect optimization stagnation
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from qiskit import QuantumCircuit
from qiskit.converters import circuit_to_dag
from qiskit.dagcircuit import DAGOpNode

from ..core.agent_base import AutonomousAgent
from ..core.message_bus import AgentMessageBus, Topic, Priority
from ..core.reasoning import AgentReasoning

logger = logging.getLogger("qubitforge.circuit_analysis")


@dataclass
class CircuitProfile:
    n_qubits: int
    n_gates: int
    depth: int
    n_nonlocal: int
    n_single_qubit: int
    critical_path_len: int
    gate_distribution: Dict[str, int]
    entanglement_pairs: List[Tuple[int, int]]
    entanglement_density: float
    parallelism_factor: float
    is_already_optimal: bool
    complexity_class: str       # "trivial" | "shallow" | "moderate" | "deep" | "critical"
    optimization_difficulty: float   # [0, 1]  — agent's self-assessed difficulty estimate
    raw_metrics: Dict[str, Any] = field(default_factory=dict)


class CircuitAnalysisAgent(AutonomousAgent):
    """
    Autonomous structural analyzer.

    Subscribes to:
      - CANDIDATES_READY   → screens each candidate, flags junk, emits CANDIDATE_SCREENED
      - FIDELITY_ANOMALY   → re-profiles to explain unexpected fidelity drop
      - DECISION_MADE      → challenges if winner is structurally worse than original

    Publishes:
      - CIRCUIT_PROFILED       (original circuit analysis)
      - CANDIDATE_SCREENED     (per-candidate structural judgment)
      - HYPOTHESIS_PUBLISHED   (reasoning about why something is hard)
      - AGENT_DISAGREEMENT     (if winner is structurally degraded)
    """

    TRIVIAL_DEPTH  = 3
    TRIVIAL_GATES  = 5
    DEEP_DEPTH     = 50
    CRITICAL_DEPTH = 100

    def __init__(self, bus: AgentMessageBus, verbose: bool = False):
        super().__init__(bus, "CircuitAnalysisAgent")
        self.verbose = verbose
        self._original_profile: Optional[CircuitProfile] = None
        # BUG FIX: use the post-routing baseline depth for screening,
        # NOT the raw logical input depth (which is always much smaller).
        self._baseline_depth:     int = 0
        self._baseline_nonlocal:  int = 0
        self._last_reasoning: Optional[AgentReasoning] = None

    def _register_subscriptions(self):
        self.bus.subscribe(Topic.CANDIDATES_READY,    self._on_candidates_ready)
        self.bus.subscribe(Topic.FIDELITY_ANOMALY,    self._on_fidelity_anomaly)
        self.bus.subscribe(Topic.DECISION_MADE,       self._on_decision_made)
        self.bus.subscribe(Topic.HYPOTHESIS_PUBLISHED, self._on_hypothesis)  # capture baseline

    # ── primary action ────────────────────────────────────────────────────────

    def analyze(self, circuit: QuantumCircuit) -> CircuitProfile:
        """Profile the original circuit and publish the result."""
        self._log.info("[CircuitAnalysisAgent] Analyzing '%s' (%dq)",
                       circuit.name, circuit.num_qubits)
        profile = self._build_profile(circuit)
        self._original_profile = profile

        # Build and store self-critique reasoning
        self._last_reasoning = self._build_reasoning(profile)

        self.emit(Topic.CIRCUIT_PROFILED, {
            "n_qubits":              profile.n_qubits,
            "depth":                 profile.depth,
            "n_gates":               profile.n_gates,
            "n_nonlocal":            profile.n_nonlocal,
            "entanglement_density":  round(profile.entanglement_density, 4),
            "critical_path":         profile.critical_path_len,
            "complexity_class":      profile.complexity_class,
            "optimization_difficulty": round(profile.optimization_difficulty, 3),
            "is_already_optimal":    profile.is_already_optimal,
            "reasoning": {
                "confidence":       self._last_reasoning.confidence,
                "summary":          self._last_reasoning.result_summary,
            },
        })

        # Generate structural hypothesis
        self._generate_optimization_hypothesis(profile)
        return profile

    def get_reasoning(self) -> Optional[AgentReasoning]:
        return self._last_reasoning

    def _build_reasoning(self, profile: CircuitProfile) -> AgentReasoning:
        """Self-critique: how confident is this analysis?"""
        # High confidence on structural metrics (deterministic)
        # Lower confidence on complexity classification for edge cases
        conf = 0.95 if profile.n_qubits <= 20 else 0.80
        caveats = []
        if profile.n_qubits > 50:
            caveats.append("Large qubit count — critical path estimation may be slow.")
        if profile.entanglement_density > 0.8:
            caveats.append("Very high entanglement — layout options are severely constrained.")
        summary = (
            f"{profile.complexity_class.capitalize()} circuit: "
            f"depth={profile.depth}, nonlocal={profile.n_nonlocal}, "
            f"ent_density={profile.entanglement_density:.2f}, "
            f"difficulty={profile.optimization_difficulty:.2f}"
        )
        return AgentReasoning(
            agent="CircuitAnalysisAgent",
            result_summary=summary,
            confidence=conf,
            reasoning=(
                f"Structural metrics (depth, gates, entanglement) are computed deterministically "
                f"from the circuit DAG. Difficulty estimate uses a weighted heuristic "
                f"(depth=35%, entanglement=35%, criticality=30%). "
                f"Complexity class '{profile.complexity_class}' based on depth thresholds."
            ),
            evidence={
                "depth": profile.depth, "n_nonlocal": profile.n_nonlocal,
                "ent_density": profile.entanglement_density,
                "critical_path": profile.critical_path_len,
            },
            caveats=caveats,
        )

    # ── reactive handlers ─────────────────────────────────────────────────────

    def _on_hypothesis(self, msg) -> None:
        """Capture baseline metrics published by the Orchestrator."""
        if msg.payload.get("agent") == "Orchestrator":
            ev = msg.payload.get("evidence", {})
            if "depth" in ev and ev["depth"] > 0:
                self._baseline_depth    = ev["depth"]
                self._baseline_nonlocal = ev.get("n_nonlocal", 0)
                self._log.info(
                    "  [CircuitAnalysisAgent] Captured baseline: depth=%d nonlocal=%d",
                    self._baseline_depth, self._baseline_nonlocal,
                )


    def _on_candidates_ready(self, msg) -> None:
        """
        React to new candidates: profile each one, flag structurally bad ones.
        Emits CANDIDATE_SCREENED for each, letting the NoiseSimulationAgent
        decide how deeply to simulate each one.

        BUG FIX: compare candidate depth against the POST-ROUTING BASELINE
        (self._baseline_depth), not the raw logical input depth. The orchestrator
        publishes baseline metrics via HYPOTHESIS_PUBLISHED before candidates arrive.
        """
        candidates_data = msg.payload.get("candidates", [])
        if not candidates_data:
            return

        self._log.info(
            "  [CircuitAnalysisAgent] ← CANDIDATES_READY (%d) — screening... "
            "(baseline_depth=%d, baseline_nonlocal=%d)",
            len(candidates_data), self._baseline_depth, self._baseline_nonlocal,
        )

        # Reference depths: prefer post-routing baseline over raw input
        ref_depth    = self._baseline_depth    if self._baseline_depth    > 0 else getattr(self._original_profile, "depth",    9999)
        ref_nonlocal = self._baseline_nonlocal if self._baseline_nonlocal > 0 else getattr(self._original_profile, "n_nonlocal", 9999)

        for cand_info in candidates_data:
            strategy   = cand_info.get("strategy", "?")
            depth      = cand_info.get("depth", 0)
            n_nonlocal = cand_info.get("n_nonlocal", 0)
            n_gates    = cand_info.get("n_gates", 0)

            # A candidate is junk only if it is 30%+ WORSE than the BASELINE (post-routing)
            is_junk = (
                depth      > ref_depth    * 1.30 and
                n_nonlocal > ref_nonlocal * 1.30
            )
            # A candidate warrants deep simulation if it is clearly better than baseline
            depth_ok    = depth      <= ref_depth    * 1.05  # within 5% of baseline
            nonlocal_ok = n_nonlocal <= ref_nonlocal * 1.05

            priority_sim = "deep" if (depth_ok and nonlocal_ok) else "quick"
            if is_junk:
                priority_sim = "skip"

            self.emit(Topic.CANDIDATE_SCREENED, {
                "strategy":     strategy,
                "depth":        depth,
                "n_nonlocal":   n_nonlocal,
                "n_gates":      n_gates,
                "depth_ok":     depth_ok,
                "nonlocal_ok":  nonlocal_ok,
                "is_junk":      is_junk,
                "priority_sim": priority_sim,   # instruction to NoiseSimulationAgent
            })

            if is_junk:
                self._log.warning(
                    "  [CircuitAnalysisAgent] 🗑 Candidate '%s' flagged as junk "
                    "(depth %d vs orig %d, nonlocal %d vs %d)",
                    strategy, depth, orig.depth if orig else "?",
                    n_nonlocal, orig.n_nonlocal if orig else "?",
                )

    def _on_fidelity_anomaly(self, msg) -> None:
        """
        React to unexpectedly low fidelity.
        Generate hypothesis about the structural cause.
        """
        strategy  = msg.payload.get("strategy", "?")
        fidelity  = msg.payload.get("fidelity", 0.0)
        depth     = msg.payload.get("depth", 0)
        n_nonlocal = msg.payload.get("n_nonlocal", 0)

        self._log.info(
            "  [CircuitAnalysisAgent] ← FIDELITY_ANOMALY from '%s' (f=%.3f). Diagnosing...",
            strategy, fidelity,
        )

        orig = self._original_profile
        if orig:
            if n_nonlocal > orig.n_nonlocal * 1.5:
                self.hypothesize(
                    claim=f"Low fidelity for '{strategy}' caused by SWAP overhead: "
                          f"n_nonlocal exploded from {orig.n_nonlocal} → {n_nonlocal}.",
                    confidence=0.85,
                    evidence={"strategy": strategy, "orig_nl": orig.n_nonlocal, "new_nl": n_nonlocal},
                    actionable=True,
                    target_agent="FeedbackAgent",
                    suggested_action=f"blacklist_strategy:{strategy}",
                )
            elif depth > orig.depth * 1.5:
                self.hypothesize(
                    claim=f"Low fidelity for '{strategy}' caused by depth explosion: "
                          f"{orig.depth} → {depth}.",
                    confidence=0.75,
                    evidence={"strategy": strategy, "orig_depth": orig.depth, "new_depth": depth},
                    actionable=True,
                    target_agent="OptimizationAgent",
                    suggested_action="prefer_layout_search",
                )
            else:
                self.hypothesize(
                    claim=f"Low fidelity for '{strategy}' not explained by structural metrics. "
                          "Noise model may be inaccurate.",
                    confidence=0.60,
                    evidence={"strategy": strategy, "fidelity": fidelity},
                    actionable=True,
                    target_agent="BackendIntelligenceAgent",
                    suggested_action="recalibrate_noise_model",
                )

    def _on_decision_made(self, msg) -> None:
        """
        React to winner announcement: challenge it if it's structurally worse.
        """
        winner_strategy = msg.payload.get("winner", "?")
        winner_depth    = msg.payload.get("depth", 0)
        winner_nl       = msg.payload.get("n_nonlocal", 0)
        orig = self._original_profile

        if not orig:
            return

        # Challenge: winner is deeper AND has more non-local gates than original
        if winner_depth > orig.depth and winner_nl > orig.n_nonlocal:
            self.challenge(
                peer_name="DecisionAgent",
                objection=(
                    f"Winner '{winner_strategy}' is structurally WORSE than original: "
                    f"depth {orig.depth}→{winner_depth}, nonlocal {orig.n_nonlocal}→{winner_nl}. "
                    "Re-evaluate with stricter constraints."
                ),
                evidence={"orig_depth": orig.depth, "orig_nl": orig.n_nonlocal,
                          "winner_depth": winner_depth, "winner_nl": winner_nl},
                severity=0.80,
            )

    # ── structural profiling ──────────────────────────────────────────────────

    def _build_profile(self, circuit: QuantumCircuit) -> CircuitProfile:
        gate_dist   = self._gate_distribution(circuit)
        n_nonlocal  = circuit.num_nonlocal_gates()
        n_single    = circuit.size() - n_nonlocal
        ent_pairs   = self._entanglement_pairs(circuit)
        ent_density = self._entanglement_density(n_nonlocal, circuit.num_qubits)
        critical    = self._critical_path(circuit)
        parallel    = circuit.size() / max(circuit.depth(), 1)
        complexity  = self._classify_complexity(circuit.depth(), circuit.size())
        difficulty  = self._estimate_difficulty(circuit, ent_density, critical)
        already_opt = circuit.depth() <= 2 and circuit.size() <= 3

        return CircuitProfile(
            n_qubits=circuit.num_qubits,
            n_gates=circuit.size(),
            depth=circuit.depth(),
            n_nonlocal=n_nonlocal,
            n_single_qubit=n_single,
            critical_path_len=critical,
            gate_distribution=gate_dist,
            entanglement_pairs=ent_pairs,
            entanglement_density=ent_density,
            parallelism_factor=parallel,
            is_already_optimal=already_opt,
            complexity_class=complexity,
            optimization_difficulty=difficulty,
            raw_metrics={
                "n_barriers":       sum(1 for g in circuit if g.operation.name == "barrier"),
                "n_measurements":   sum(1 for g in circuit if g.operation.name == "measure"),
                "has_classical_control": any(
                    getattr(g.operation, "condition", None) is not None for g in circuit
                ),
            },
        )

    def _generate_optimization_hypothesis(self, profile: CircuitProfile) -> None:
        """Publish an initial hypothesis about how easy/hard this circuit is to optimize."""
        if profile.is_already_optimal:
            self.hypothesize(
                "Circuit is trivially optimal — skip optimization loop.",
                confidence=0.99, evidence={"depth": profile.depth, "gates": profile.n_gates},
                actionable=True, target_agent="Orchestrator",
                suggested_action="skip_loop",
            )
        elif profile.complexity_class == "critical":
            self.hypothesize(
                f"Very deep circuit (depth={profile.depth}). "
                "AI routing will be essential — prioritize ai_full strategy.",
                confidence=0.80,
                evidence={"depth": profile.depth, "complexity": profile.complexity_class},
                actionable=True, target_agent="OptimizationAgent",
                suggested_action="prefer_ai_full",
            )
        elif profile.entanglement_density > 0.6:
            self.hypothesize(
                f"High entanglement density ({profile.entanglement_density:.2f}). "
                "Synthesis passes likely to help — prioritize ai_full and commutation_sweep.",
                confidence=0.72,
                evidence={"ent_density": profile.entanglement_density},
                actionable=True, target_agent="OptimizationAgent",
                suggested_action="prefer_synthesis",
            )
        elif profile.parallelism_factor > 3.0:
            self.hypothesize(
                f"High parallelism (factor={profile.parallelism_factor:.1f}). "
                "Layout quality dominates — prioritize layout_search.",
                confidence=0.68,
                evidence={"parallelism": profile.parallelism_factor},
                actionable=True, target_agent="OptimizationAgent",
                suggested_action="prefer_layout_search",
            )

    def _gate_distribution(self, circuit: QuantumCircuit) -> Dict[str, int]:
        dist: Dict[str, int] = {}
        for inst in circuit:
            name = inst.operation.name
            dist[name] = dist.get(name, 0) + 1
        return dict(sorted(dist.items(), key=lambda x: -x[1]))

    def _entanglement_pairs(self, circuit: QuantumCircuit) -> List[Tuple[int, int]]:
        pairs = set()
        for inst in circuit:
            if inst.operation.num_qubits >= 2:
                qidxs = [circuit.find_bit(q).index for q in inst.qubits]
                for i in range(len(qidxs) - 1):
                    for j in range(i + 1, len(qidxs)):
                        pairs.add((min(qidxs[i], qidxs[j]), max(qidxs[i], qidxs[j])))
        return sorted(pairs)

    def _entanglement_density(self, n_nonlocal: int, n_qubits: int) -> float:
        max_pairs = n_qubits * (n_qubits - 1) / 2
        return n_nonlocal / max_pairs if max_pairs > 0 else 0.0

    def _critical_path(self, circuit: QuantumCircuit) -> int:
        try:
            dag = circuit_to_dag(circuit)
            dist: Dict[Any, int] = {}
            for node in dag.topological_op_nodes():
                pred_max = max(
                    (dist.get(p, 0) for p in dag.predecessors(node)
                     if isinstance(p, DAGOpNode)), default=0,
                )
                dist[node] = pred_max + 1
            return max(dist.values()) if dist else 0
        except Exception:
            return circuit.depth()

    def _classify_complexity(self, depth: int, n_gates: int) -> str:
        if depth <= self.TRIVIAL_DEPTH and n_gates <= self.TRIVIAL_GATES:
            return "trivial"
        if depth <= 15:
            return "shallow"
        if depth <= self.DEEP_DEPTH:
            return "moderate"
        if depth <= self.CRITICAL_DEPTH:
            return "deep"
        return "critical"

    def _estimate_difficulty(
        self, circuit: QuantumCircuit, ent_density: float, critical_path: int
    ) -> float:
        """Heuristic difficulty score [0, 1]."""
        d = circuit.depth()
        n = circuit.size()
        normalized_depth   = min(d / 100.0, 1.0)
        normalized_ent     = min(ent_density, 1.0)
        normalized_critical = min(critical_path / max(d, 1), 1.0)   # how serial is the circuit
        return round(
            0.35 * normalized_depth + 0.35 * normalized_ent + 0.30 * normalized_critical,
            3,
        )
