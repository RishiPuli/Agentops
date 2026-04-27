# -*- coding: utf-8 -*-
"""
Agent 4 (Autonomous): Noise Simulation Agent
=============================================
Not just a fidelity estimator — a smart simulation allocator and critic.

Autonomous behaviors:
  - Reacts to CANDIDATE_SCREENED: uses screening results to decide
    HOW DEEPLY to simulate each candidate (deep/quick/skip)
  - BUG FIX: minimum deep-sim guarantee — any non-skipped candidate with
    n_nonlocal > 3 is promoted to deep simulation regardless of screening
  - Reacts to NOISE_MODEL_SUSPECT: switches to conservative fidelity model
  - Publishes FIDELITY_ANOMALY when a plausible candidate has very low fidelity
  - Generates NoiseCritique per candidate: describes the observed trade-off
    ("depth reduced but error probability increased by X%")
  - Self-critique reasoning with simulation method confidence
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Dict, List, Optional

from qiskit import QuantumCircuit

from ..core.agent_base import AutonomousAgent
from ..core.message_bus import AgentMessageBus, Topic, Priority
from ..core.reasoning import AgentReasoning, NoiseCritique
from .optimization_agent import CandidateCircuit
from .backend_intelligence_agent import BackendProfile

logger = logging.getLogger("qubitforge.noise_simulation")


@dataclass
class SimulationResult:
    strategy: str
    estimated_fidelity: float
    error_accumulation: float
    readout_penalty: float
    is_simulatable: bool
    simulation_method: str
    simulation_depth: str = "quick"   # "quick" | "deep" | "skipped"
    n_shots: int = 0
    metadata: Dict = None
    critique: Optional[NoiseCritique] = None   # NEW: per-result critique

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}


class NoiseSimulationAgent(AutonomousAgent):
    """
    Noise-aware, adaptive simulation agent and critic.

    Subscribes to:
      - CANDIDATE_SCREENED      → use screening instructions (deep/quick/skip)
      - NOISE_MODEL_SUSPECT     → switch to conservative fidelity model
      - STRATEGY_FAILED         → bump simulation depth for surviving strategies

    Publishes:
      - SIMULATIONS_READY       (full simulation results with critiques)
      - FIDELITY_ANOMALY        (if a plausible candidate has unexpectedly low fidelity)
    """

    SHOTS_DEEP    = 2048
    SHOTS_QUICK   = 512
    SHOTS_DEFAULT = 1024
    # Any non-skipped candidate with this many nonlocal gates gets deep simulation
    MIN_NONLOCAL_FOR_DEEP = 3

    def __init__(self, bus: AgentMessageBus, backend_profile: BackendProfile,
                 baseline_metrics: Optional[Dict] = None):
        super().__init__(bus, "NoiseSimulationAgent")
        self.bp = backend_profile
        self.baseline = baseline_metrics or {}
        self._aer_available = self._check_aer()
        self._sim_instructions: Dict[str, str] = {}   # strategy → "deep"|"quick"|"skip"
        self._conservative_mode: bool = False
        self._last_reasoning: Optional[AgentReasoning] = None

    def _register_subscriptions(self):
        self.bus.subscribe(Topic.CANDIDATE_SCREENED,   self._on_candidate_screened)
        self.bus.subscribe(Topic.NOISE_MODEL_SUSPECT,  self._on_noise_model_suspect)
        self.bus.subscribe(Topic.STRATEGY_FAILED,      self._on_strategy_failed)
        # Capture baseline from Orchestrator
        self.bus.subscribe(Topic.HYPOTHESIS_PUBLISHED, self._on_hypothesis)

    # ── primary action ────────────────────────────────────────────────────────

    def run(self, candidates: List[CandidateCircuit]) -> List[SimulationResult]:
        self._log.info(
            "[NoiseSimulationAgent] Simulating %d candidates | aer=%s | conservative=%s",
            len(candidates), self._aer_available, self._conservative_mode,
        )
        results = []
        for c in candidates:
            instruction = self._sim_instructions.get(c.strategy, "quick")

            # BUG FIX #2: guarantee at least one real simulation per meaningful candidate
            # Screening may have set "quick", but if the circuit has real 2-qubit gates,
            # we MUST run Aer (not analytic only) to get a meaningful fidelity estimate.
            if (instruction == "quick"
                    and self._aer_available
                    and c.n_nonlocal >= self.MIN_NONLOCAL_FOR_DEEP):
                instruction = "deep"
                self._log.info(
                    "  [NoiseSimulationAgent] Auto-upgrading '%s' to deep sim "
                    "(nonlocal=%d >= %d)",
                    c.strategy, c.n_nonlocal, self.MIN_NONLOCAL_FOR_DEEP,
                )

            if instruction == "skip":
                self._log.info("  [NoiseSimulationAgent] Skipping '%s' (screened out)", c.strategy)
                results.append(SimulationResult(
                    strategy=c.strategy, estimated_fidelity=0.0,
                    error_accumulation=999.0, readout_penalty=1.0,
                    is_simulatable=False, simulation_method="skipped",
                    simulation_depth="skipped",
                ))
                continue

            result = self._simulate(c, instruction)
            critique = self._build_critique(c, result)
            result.critique = critique
            results.append(result)

            self._log.info(
                "  [%s] fidelity=%.4f err_acc=%.4f method=%s depth=%s",
                result.strategy, result.estimated_fidelity,
                result.error_accumulation, result.simulation_method,
                result.simulation_depth,
            )
            if critique:
                self._log.info(
                    "  [NoiseSimulationAgent] Critique '%s': %s (recommend=%s conf=%.2f)",
                    c.strategy, critique.critique[:80], critique.recommendation, critique.confidence,
                )
            self._detect_anomaly(c, result)

        # Build overall agent reasoning
        self._last_reasoning = self._build_reasoning(results)

        # Publish all results for peer consumption
        self.emit(Topic.SIMULATIONS_READY, {
            "simulations": {
                r.strategy: {
                    "fidelity":     round(r.estimated_fidelity, 4),
                    "err_acc":      round(r.error_accumulation, 4),
                    "method":       r.simulation_method,
                    "depth":        r.simulation_depth,
                    "critique":     r.critique.critique if r.critique else "N/A",
                    "recommend":    r.critique.recommendation if r.critique else "unknown",
                }
                for r in results if r.simulation_depth != "skipped"
            },
            "agent_confidence":  self._last_reasoning.confidence,
            "agent_reasoning":   self._last_reasoning.reasoning,
        })
        return results

    def get_reasoning(self) -> Optional[AgentReasoning]:
        return self._last_reasoning

    # ── reactive handlers ─────────────────────────────────────────────────────

    def _on_candidate_screened(self, msg) -> None:
        strategy     = msg.payload.get("strategy", "")
        priority_sim = msg.payload.get("priority_sim", "quick")
        if strategy:
            self._sim_instructions[strategy] = priority_sim
            if priority_sim == "skip":
                self._log.info(
                    "  [NoiseSimulationAgent] <- CANDIDATE_SCREENED: '%s' -> SKIP", strategy
                )
            elif priority_sim == "deep":
                self._log.info(
                    "  [NoiseSimulationAgent] <- CANDIDATE_SCREENED: '%s' -> DEEP sim", strategy
                )

    def _on_noise_model_suspect(self, msg) -> None:
        self._conservative_mode = True
        self._log.warning(
            "  [NoiseSimulationAgent] <- NOISE_MODEL_SUSPECT — switching to conservative mode. "
            "Fidelity estimates will be scaled down by 15%%."
        )

    def _on_strategy_failed(self, msg) -> None:
        self._log.info(
            "  [NoiseSimulationAgent] <- STRATEGY_FAILED — upgrading all to deep simulation."
        )
        for strategy in list(self._sim_instructions.keys()):
            if self._sim_instructions[strategy] != "skip":
                self._sim_instructions[strategy] = "deep"

    def _on_hypothesis(self, msg) -> None:
        """Capture baseline metrics from Orchestrator."""
        if msg.payload.get("agent") == "Orchestrator":
            ev = msg.payload.get("evidence", {})
            if "depth" in ev:
                self.baseline = ev

    # ── critique generation ───────────────────────────────────────────────────

    def _build_critique(
        self, candidate: CandidateCircuit, result: SimulationResult
    ) -> Optional[NoiseCritique]:
        """
        Generate a structured critique comparing this candidate against the
        baseline. This is the NoiseAgent's interpretation of the trade-off.
        """
        if result.simulation_depth == "skipped":
            return None

        bl_depth    = self.baseline.get("depth",    candidate.depth)
        bl_nonlocal = self.baseline.get("n_nonlocal", candidate.n_nonlocal)
        bl_fidelity = self.baseline.get("fidelity", result.estimated_fidelity)

        depth_delta_pct    = _pct(bl_depth,    candidate.depth)     # negative = improvement
        nonlocal_delta_pct = _pct(bl_nonlocal, candidate.n_nonlocal)
        fidelity_delta_pct = _pct(1 - bl_fidelity, 1 - result.estimated_fidelity)  # positive = improvement (less error)
        err_delta_pct      = _pct(1, result.error_accumulation / max(self.baseline.get("n_nonlocal", 1) * self.bp.mean_cx_error, 1e-9))

        # Classify trade-off type
        depth_improved    = depth_delta_pct < -1.0
        fidelity_improved = fidelity_delta_pct > 1.0
        depth_worsened    = depth_delta_pct > 5.0
        fidelity_worsened = fidelity_delta_pct < -5.0

        if depth_improved and fidelity_improved:
            tt = "pure_improvement"
            critique = (
                f"'{candidate.strategy}': Both depth ({depth_delta_pct:+.1f}%) and "
                f"fidelity ({fidelity_delta_pct:+.1f}%) improved vs baseline. "
                "Unconditional improvement."
            )
            recommendation = "accept"
            conf = 0.90
        elif depth_improved and fidelity_worsened:
            tt = "depth_vs_fidelity"
            critique = (
                f"'{candidate.strategy}': Depth reduced by {abs(depth_delta_pct):.1f}%, "
                f"but fidelity dropped by {abs(fidelity_delta_pct):.1f}%. "
                "Trade-off: shallower circuit accumulates fewer decoherence errors, "
                "but more SWAP gates may be present."
            )
            recommendation = "borderline" if abs(fidelity_delta_pct) < 10 else "reject"
            conf = 0.75
        elif depth_worsened and fidelity_improved:
            tt = "fidelity_vs_depth"
            critique = (
                f"'{candidate.strategy}': Fidelity improved by {fidelity_delta_pct:+.1f}% "
                f"despite depth increase of {depth_delta_pct:+.1f}%. "
                "This suggests SWAP-efficient routing: fewer 2-qubit gate errors despite added depth."
            )
            recommendation = "borderline" if depth_delta_pct > 20 else "accept"
            conf = 0.72
        elif depth_worsened and fidelity_worsened:
            tt = "regression"
            critique = (
                f"'{candidate.strategy}': Regression — depth increased {depth_delta_pct:+.1f}% "
                f"AND fidelity dropped {fidelity_delta_pct:+.1f}%. Reject."
            )
            recommendation = "reject"
            conf = 0.88
        else:
            tt = "neutral"
            critique = (
                f"'{candidate.strategy}': No meaningful change vs baseline "
                f"(depth {depth_delta_pct:+.1f}%, fidelity {fidelity_delta_pct:+.1f}%)."
            )
            recommendation = "borderline"
            conf = 0.60

        return NoiseCritique(
            strategy=candidate.strategy,
            trade_off_type=tt,
            critique=critique,
            depth_delta_pct=depth_delta_pct,
            fidelity_delta_pct=fidelity_delta_pct,
            err_acc_delta_pct=err_delta_pct,
            recommendation=recommendation,
            confidence=conf,
            simulation_method=result.simulation_method,
        )

    def _build_reasoning(self, results: List[SimulationResult]) -> AgentReasoning:
        """Overall self-critique for this simulation round."""
        n_aer     = sum(1 for r in results if r.simulation_method == "aer_noise")
        n_analytic = sum(1 for r in results if r.simulation_method == "analytic")
        n_skip    = sum(1 for r in results if r.simulation_method == "skipped")
        total     = len(results)

        if n_aer > 0:
            conf = 0.85
            method_desc = f"Aer noise model used for {n_aer}/{total} candidates"
        elif n_analytic > 0:
            conf = 0.65
            method_desc = f"Analytic model only (no Aer) for {n_analytic}/{total} candidates"
        else:
            conf = 0.10
            method_desc = "All candidates skipped"

        if self._conservative_mode:
            conf *= 0.90
            method_desc += " (conservative mode: -15% fidelity applied)"

        caveats = []
        if n_analytic > 0 and n_aer == 0:
            caveats.append(
                "Analytic fidelity = exp(-err_acc) * decoherence. "
                "No Aer simulation ran. Results are approximations."
            )
        if self._conservative_mode:
            caveats.append("Noise model flagged as suspect; conservative scaling applied.")

        return AgentReasoning(
            agent="NoiseSimulationAgent",
            result_summary=(
                f"Simulated {total - n_skip} candidates (skipped {n_skip}). "
                f"Methods: {n_aer} Aer, {n_analytic} analytic."
            ),
            confidence=conf,
            reasoning=(
                f"Fidelity estimated via: {method_desc}. "
                f"Backend: cx_error={self.bp.mean_cx_error:.4f}, "
                f"T1={self.bp.mean_t1:.1f}us. "
                f"Conservative mode: {self._conservative_mode}."
            ),
            evidence={
                "n_aer": n_aer, "n_analytic": n_analytic, "n_skip": n_skip,
                "cx_error": self.bp.mean_cx_error, "mean_t1": self.bp.mean_t1,
            },
            caveats=caveats,
        )

    # ── simulation ────────────────────────────────────────────────────────────

    def _simulate(self, candidate: CandidateCircuit, instruction: str) -> SimulationResult:
        if self._aer_available and instruction == "deep":
            return self._aer_simulate(candidate, instruction)
        return self._analytic_simulate(candidate, instruction)

    def _aer_simulate(self, candidate: CandidateCircuit, instruction: str) -> SimulationResult:
        try:
            from qiskit_aer import AerSimulator
            from qiskit_aer.noise import NoiseModel, depolarizing_error
            from qiskit import transpile as qk_transpile

            noise_model = self._build_noise_model()
            qc = candidate.circuit.copy()

            # Bind free parameters (EfficientSU2 etc.) before Aer simulation
            if qc.parameters:
                import math as _math
                param_binds = {p: 0.0 for p in qc.parameters}
                qc = qc.assign_parameters(param_binds)

            if not any(inst.operation.name == "measure" for inst in qc):
                qc.measure_all()

            shots = self.SHOTS_DEEP if instruction == "deep" else self.SHOTS_DEFAULT
            sim   = AerSimulator(noise_model=noise_model)
            qc_t  = qk_transpile(qc, sim)
            job   = sim.run(qc_t, shots=shots)
            counts = job.result().get_counts()
            fidelity = self._fidelity_from_counts(counts, shots)

            if self._conservative_mode:
                fidelity *= 0.85

            err_acc    = self._gate_error_accumulation(candidate.circuit)
            ro_penalty = self._readout_penalty(candidate.circuit)

            return SimulationResult(
                strategy=candidate.strategy, estimated_fidelity=fidelity,
                error_accumulation=err_acc, readout_penalty=ro_penalty,
                is_simulatable=True, simulation_method="aer_noise",
                simulation_depth=instruction, n_shots=shots,
            )
        except Exception as exc:
            self._log.warning("[NoiseSimulationAgent] Aer failed for '%s': %s",
                              candidate.strategy, exc)
            return self._analytic_simulate(candidate, instruction)

    def _analytic_simulate(self, candidate: CandidateCircuit, instruction: str) -> SimulationResult:
        qc          = candidate.circuit
        err_acc     = self._gate_error_accumulation(qc)
        ro_penalty  = self._readout_penalty(qc)
        gate_f      = math.exp(-err_acc)
        gate_time_us = qc.depth() * 100 / 1000.0
        mean_t1     = self.bp.mean_t1 or 100.0
        decoherence = math.exp(-gate_time_us / mean_t1)
        fidelity    = max(0.0, min(1.0, gate_f * decoherence * (1 - ro_penalty)))

        if self._conservative_mode:
            fidelity *= 0.85

        return SimulationResult(
            strategy=candidate.strategy, estimated_fidelity=fidelity,
            error_accumulation=err_acc, readout_penalty=ro_penalty,
            is_simulatable=True, simulation_method="analytic",
            simulation_depth=instruction,
        )

    def _detect_anomaly(self, candidate: CandidateCircuit, result: SimulationResult) -> None:
        if result.simulation_depth == "skipped":
            return
        expected_f = math.exp(-candidate.n_nonlocal * self.bp.mean_cx_error)
        if (result.estimated_fidelity < expected_f * 0.5 and expected_f > 0.30):
            self._log.warning(
                "  [NoiseSimulationAgent] FIDELITY_ANOMALY: '%s' got %.3f "
                "but expected ~%.3f",
                candidate.strategy, result.estimated_fidelity, expected_f,
            )
            self.emit(Topic.FIDELITY_ANOMALY, {
                "strategy":   candidate.strategy,
                "fidelity":   result.estimated_fidelity,
                "expected_f": expected_f,
                "depth":      candidate.depth,
                "n_nonlocal": candidate.n_nonlocal,
            }, priority=Priority.URGENT)

    # ── noise model + helpers ─────────────────────────────────────────────────

    def _build_noise_model(self):
        """
        Phase 3: True thermal relaxation noise model.
        Combines T1/T2 thermal relaxation with gate-specific depolarizing errors.
        Replaces the previous flat depolarizing model which was unphysically aggressive.
        """
        try:
            from qiskit_aer.noise import (
                NoiseModel, thermal_relaxation_error, depolarizing_error,
            )
            noise_model = NoiseModel(basis_gates=self.bp.basis_gates)

            # Gate times (nanoseconds → seconds)
            SQ_GATE_TIME  = 50e-9   # 50 ns for H, X, SX, RZ
            CX_GATE_TIME  = 250e-9  # 250 ns for CX/CNOT

            # Per-qubit thermal relaxation
            for qubit in range(self.bp.n_qubits):
                t1 = self.bp.t1_us.get(qubit, 100.0) * 1e-6   # μs → seconds
                t2_raw = self.bp.t2_us.get(qubit, 80.0) * 1e-6
                t2 = min(t2_raw, 2.0 * t1 - 1e-12)            # Physical: T2 ≤ 2*T1

                # Single-qubit gate thermal relaxation
                sq_err = thermal_relaxation_error(t1, t2, SQ_GATE_TIME)
                noise_model.add_quantum_error(
                    sq_err, ['h', 'x', 'sx', 'rz', 'id', 'u', 'u1', 'u2', 'u3'], [qubit]
                )

            # Two-qubit (CX) errors: tensor product of per-qubit thermal + depolarizing
            for ge in self.bp.gate_errors:
                if ge.gate not in ('cx', 'ecr', 'cz') or len(ge.qubits) != 2:
                    continue
                q0, q1 = ge.qubits
                t1_q0  = self.bp.t1_us.get(q0, 100.0) * 1e-6
                t2_q0  = min(self.bp.t2_us.get(q0, 80.0) * 1e-6, 2.0 * t1_q0 - 1e-12)
                t1_q1  = self.bp.t1_us.get(q1, 100.0) * 1e-6
                t2_q1  = min(self.bp.t2_us.get(q1, 80.0) * 1e-6, 2.0 * t1_q1 - 1e-12)
                # Thermal part: tensor product of qubit 0 and qubit 1 relaxation
                thermal_q0 = thermal_relaxation_error(t1_q0, t2_q0, CX_GATE_TIME)
                thermal_q1 = thermal_relaxation_error(t1_q1, t2_q1, CX_GATE_TIME)
                two_q_thermal = thermal_q0.expand(thermal_q1)
                # Depolarizing part: from measured gate error rate
                dep_rate = max(0.0, ge.error_rate)
                if dep_rate > 0:
                    dep_err   = depolarizing_error(dep_rate, 2)
                    combined  = two_q_thermal.compose(dep_err)
                else:
                    combined = two_q_thermal
                try:
                    noise_model.add_quantum_error(combined, ge.gate, list(ge.qubits))
                except Exception:
                    pass  # skip if already registered for this pair

            self._log.debug(
                "[NoiseSimulationAgent] Thermal relaxation model built: "
                "%d qubits, SQ_time=%dns, CX_time=%dns",
                self.bp.n_qubits, int(SQ_GATE_TIME*1e9), int(CX_GATE_TIME*1e9)
            )
            return noise_model

        except Exception as e:
            self._log.warning(
                "[NoiseSimulationAgent] Thermal relaxation model failed (%s) — "
                "falling back to depolarizing", e
            )
            return self._build_depolarizing_noise_model()

    def _build_depolarizing_noise_model(self):
        """Fallback: flat depolarizing model (original implementation)."""
        from qiskit_aer.noise import NoiseModel, depolarizing_error
        noise_model = NoiseModel(basis_gates=self.bp.basis_gates)
        registered: set = set()
        for ge in self.bp.gate_errors:
            key = (ge.gate, ge.qubits)
            if key in registered:
                continue
            registered.add(key)
            nq = len(ge.qubits)
            if nq in (1, 2):
                noise_model.add_quantum_error(
                    depolarizing_error(ge.error_rate, nq), ge.gate, list(ge.qubits)
                )
        return noise_model

    def _gate_error_accumulation(self, qc: QuantumCircuit) -> float:
        err_map: Dict = {}
        for ge in self.bp.gate_errors:
            err_map[(ge.gate, ge.qubits)] = ge.error_rate
        total = 0.0
        for inst in qc:
            gate  = inst.operation.name
            qidxs = tuple(qc.find_bit(q).index for q in inst.qubits)
            err   = err_map.get((gate, qidxs)) or err_map.get((gate, qidxs[::-1]))
            if err is None:
                err = self.bp.mean_cx_error if inst.operation.num_qubits >= 2 else 1e-3
            total += err
        return total

    def _readout_penalty(self, qc: QuantumCircuit) -> float:
        measured = set()
        for inst in qc:
            if inst.operation.name == "measure":
                measured.add(qc.find_bit(inst.qubits[0]).index)
        if not measured:
            measured = set(range(qc.num_qubits))
        total = sum(self.bp.readout_errors.get(q, 0.02) for q in measured)
        return min(total / max(len(measured), 1), 1.0)

    def _fidelity_from_counts(self, counts: Dict, shots: int) -> float:
        if not counts:
            return 0.0
        return max(counts.values()) / shots

    @staticmethod
    def _check_aer() -> bool:
        try:
            from qiskit_aer import AerSimulator  # noqa: F401
            return True
        except ImportError:
            return False


def _pct(before: float, after: float) -> float:
    """Return percentage change: negative means improvement (after < before)."""
    if abs(before) < 1e-9:
        return 0.0
    return (after - before) / abs(before) * 100
