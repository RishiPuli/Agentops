# -*- coding: utf-8 -*-
"""
QubitForge Orchestrator v3 — Autonomous + Intelligent
======================================================
The orchestrator is a THIN WIRING LAYER, not a controller.

Bug fixes applied in this version:
  - Bug #1: CircuitAnalysisAgent now receives baseline metrics via bus
             BEFORE candidates arrive, so junk-screening is calibrated
             against post-routing depth, not raw logical depth.
  - Bug #4: OptimizationAgent is now PERSISTENT across iterations
             (not re-instantiated each loop), so REFINEMENT_REQUESTED
             is not lost between iterations.

Intelligence features added:
  - Adaptive weights (auto-computed from backend noise + circuit structure)
  - Per-agent reasoning captured and attached to result
  - Agent conflict + resolution log attached to result
  - ExplainabilityReport built from all agent outputs
  - HealthCheckResult (anti-hallucination) on final output
  - Failure-aware: if no improvement, explanation is never hidden
  - Persistent cross-run memory (JSON-backed)
  - Impact statement in final output
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from qiskit import QuantumCircuit, transpile
from qiskit.transpiler import CouplingMap

from .core.message_bus import AgentMessageBus, Topic
from .core.reasoning import (
    AgentReasoning, ExplainabilityReport, compute_adaptive_weights,
)
from .core.run_memory import PersistentRunMemory, RunRecord, circuit_fingerprint
from .core.health_check import SystemHealthCheck
from .agents.circuit_analysis_agent import CircuitAnalysisAgent, CircuitProfile
from .agents.backend_intelligence_agent import BackendIntelligenceAgent, BackendProfile
from .agents.optimization_agent import OptimizationAgent
from .agents.noise_simulation_agent import NoiseSimulationAgent
from .agents.decision_agent import DecisionAgent, DecisionResult
from .agents.feedback_agent import FeedbackAgent, ActionPlan
from .agents.agentops_agent import AgentOpsAgent

logger = logging.getLogger("qubitforge.orchestrator")


@dataclass
class QubitForgeResult:
    optimized_circuit: QuantumCircuit
    baseline_circuit: QuantumCircuit
    winning_strategy: str
    iterations_run: int
    baseline_metrics: Dict[str, float]
    final_metrics: Dict[str, float]
    improvements: Dict[str, str]
    estimated_fidelity: float
    experiment_id: str
    bus_message_count: int
    mid_iter_corrections: int
    report: Dict[str, Any]
    # Intelligence layer
    agent_reasoning: Dict[str, AgentReasoning] = field(default_factory=dict)
    explainability: Optional[ExplainabilityReport] = None
    health_check: Optional[Any] = None          # HealthCheckResult
    conflicts_detected: int = 0
    conflict_log: List[str] = field(default_factory=list)
    resolution_log: List[str] = field(default_factory=list)
    weight_rationale: str = ""


class QubitForgeOrchestrator:
    """
    Thin wiring layer for the QubitForge multi-agent system (v3 autonomous + intelligent).
    """

    def __init__(
        self,
        backend_name: str = "fake_5q",
        use_live_backend: bool = False,
        max_iterations: int = 3,
        optimization_level: int = 3,
        log_dir: str = "./qubitforge_logs",
        experiment_id: Optional[str] = None,
        verbose: bool = True,
    ):
        self.backend_name = backend_name
        self.use_live = use_live_backend
        self.max_iterations = max_iterations
        self.opt_level = optimization_level
        self.verbose = verbose

        # ── Shared bus ─────────────────────────────────────────────────────────
        self.bus = AgentMessageBus()

        # ── AgentOps ──────────────────────────────────────────────────────────
        self.ops = AgentOpsAgent(
            experiment_id=experiment_id,
            log_dir=log_dir,
            verbose=verbose,
        )

        # ── Static agents (persistent for the full run) ───────────────────────
        self._analysis_agent = CircuitAnalysisAgent(bus=self.bus, verbose=verbose)
        self._backend_agent  = BackendIntelligenceAgent(
            bus=self.bus, backend_name=backend_name, use_live=use_live_backend,
        )
        self._feedback_agent = FeedbackAgent(bus=self.bus, max_iterations=max_iterations)

        # ── Cross-run memory ───────────────────────────────────────────────────
        self._run_memory = PersistentRunMemory(path=f"{log_dir}/run_memory.json")

        # ── Health check validator ─────────────────────────────────────────────
        self._health_check = SystemHealthCheck()

        # ── Wire AgentOps to all topics ────────────────────────────────────────
        self._wire_agentops_to_bus()

        logger.info(
            "[Orchestrator] QubitForge v3 | backend=%s | max_iter=%d",
            backend_name, max_iterations,
        )

    # ── main entry point ──────────────────────────────────────────────────────

    def run(self, circuit: QuantumCircuit) -> QubitForgeResult:
        t_start = time.time()

        self.ops.start_experiment(
            circuit_name=circuit.name or "unnamed",
            n_qubits=circuit.num_qubits,
            backend_name=self.backend_name,
        )

        # ── Phase 1: Circuit Analysis ─────────────────────────────────────────
        circuit_profile = self._analysis_agent.analyze(circuit)
        if circuit_profile.is_already_optimal:
            logger.info("[Orchestrator] Circuit trivially optimal. Skipping loop.")
            return self._trivial_result(circuit, circuit_profile)

        # ── Phase 2: Backend Intelligence ─────────────────────────────────────
        backend_profile = self._backend_agent.fetch_profile()

        # ── Phase 3: Baseline (published on bus so CircuitAnalysisAgent
        #             uses it for screening calibration — Bug #1 fix) ──────────
        baseline_circuit, baseline_metrics = self._compute_baseline(circuit, backend_profile)
        self.bus.emit(Topic.HYPOTHESIS_PUBLISHED, "Orchestrator", {
            "agent": "Orchestrator",
            "claim": (
                f"Qiskit L3 baseline: depth={baseline_metrics['depth']} "
                f"nonlocal={baseline_metrics['n_nonlocal']}"
            ),
            "confidence": 1.0,
            "evidence": baseline_metrics,  # CircuitAnalysisAgent subscribes to this
            "actionable": False,
        })

        # ── Phase 4: Cross-run memory recall ──────────────────────────────────
        fp = circuit_fingerprint(
            circuit_profile.n_qubits,
            circuit_profile.complexity_class,
            circuit_profile.entanglement_density,
        )
        memory_summary = self._run_memory.summary_for(fp, self.backend_name)
        recalled_strategy = self._run_memory.best_strategy_for(fp, self.backend_name)
        if recalled_strategy:
            logger.info("[Orchestrator] Memory recall: '%s' for fingerprint '%s'",
                        recalled_strategy, fp)

        # ── Bug #4 fix: OptimizationAgent is PERSISTENT across all iterations ─
        opt_agent = OptimizationAgent(
            bus=self.bus,
            backend_profile=backend_profile,
            circuit_profile=circuit_profile,
            optimization_level=self.opt_level,
        )

        # ── Phase 5: Autonomous agent loop ────────────────────────────────────
        current_circuit   = circuit
        best_decision: Optional[DecisionResult] = None
        action_plan: Optional[ActionPlan] = None
        iteration         = 0
        total_corrections = 0
        all_reasoning: Dict[str, AgentReasoning] = {}

        for iteration in range(self.max_iterations):
            self.bus.set_iteration(iteration)
            self.ops.set_iteration(iteration)
            logger.info("[Orchestrator] === Iteration %d ===", iteration)

            feedback: Dict = {}
            decision_weights = None

            # ── Phase 5: Strategy evolution — iteration focus changes each pass ──
            # Iter 0: depth-focused (find the shortest circuit)
            # Iter 1: noise-aware (find the highest fidelity)
            # Iter 2+: hybrid (balance both, compare vs best seen so far)
            FOCUS_SEQUENCE = ["depth", "noise", "hybrid"]
            iteration_focus = FOCUS_SEQUENCE[min(iteration, len(FOCUS_SEQUENCE) - 1)]

            if action_plan is not None:
                feedback = {
                    "skip_ai":            action_plan.skip_ai,
                    "preferred_strategy": action_plan.preferred_strategy
                                          or recalled_strategy,
                    "iteration_focus":    iteration_focus,
                }
                decision_weights = action_plan.adjust_weights
            else:
                feedback = {"iteration_focus": iteration_focus}

            logger.info(
                "[Orchestrator] Iteration %d focus: %s", iteration, iteration_focus.upper()
            )

            # 5a. Optimization (persistent across iterations)
            candidates = opt_agent.run(current_circuit, iteration=iteration, feedback=feedback)

            # 5b. Noise Simulation
            noise_agent = NoiseSimulationAgent(
                bus=self.bus, backend_profile=backend_profile,
                baseline_metrics=baseline_metrics,
            )
            simulations = noise_agent.run(candidates)
            if noise_agent.get_reasoning():
                all_reasoning["NoiseSimulationAgent"] = noise_agent.get_reasoning()

            # 5c. Decision (adaptive weights auto-computed)
            decision_agent = DecisionAgent(
                bus=self.bus,
                backend_profile=backend_profile,
                circuit_profile=circuit_profile,
                baseline_metrics=baseline_metrics,
                weights=decision_weights,
                iteration=iteration,
            )
            decision = decision_agent.run(candidates, simulations)
            best_decision = decision
            if decision_agent.get_reasoning():
                all_reasoning["DecisionAgent"] = decision_agent.get_reasoning()
            if self._analysis_agent.get_reasoning():
                all_reasoning["CircuitAnalysisAgent"] = self._analysis_agent.get_reasoning()

            # 5d. Feedback
            action_plan = self._feedback_agent.run(decision)
            total_corrections += len(action_plan.mid_iteration_corrections)

            # Log via AgentOps
            self.ops.record_iteration_summary(
                iteration=iteration,
                candidates_count=len(candidates),
                best_strategy=decision.best_circuit.strategy,
                best_depth=decision.best_circuit.depth,
                best_nonlocal=decision.best_circuit.n_nonlocal,
                best_fidelity=decision.best_simulation.estimated_fidelity,
                confidence=decision.confidence,
                feedback_reason=action_plan.reason,
            )

            # Log agent conflicts
            for res in decision.resolutions:
                c = res.conflict
                self.ops.record("DecisionAgent", "conflict_resolved", {
                    "strategy":  c.strategy,
                    "opt_claim": c.optimization_claim,
                    "noise_critique": c.noise_critique,
                    "resolution": res.resolution[:100],
                    "verdict":   res.verdict,
                })
                if self.verbose:
                    print(f"\n  [Agent Conflict]")
                    print(f"    Optimization: {c.optimization_claim}")
                    print(f"    Noise Agent:  {c.noise_critique}")
                    print(f"    Decision:     {res.resolution[:100]}")

            if not action_plan.should_continue:
                logger.info("[Orchestrator] Loop terminated: %s", action_plan.reason)
                break

            current_circuit = decision.best_circuit.circuit

        # ── Phase 6: Finalize ─────────────────────────────────────────────────
        assert best_decision is not None
        best_cand = best_decision.best_circuit
        best_sim  = best_decision.best_simulation

        final_metrics = {
            "depth":              best_cand.depth,
            "n_gates":            best_cand.n_gates,
            "n_nonlocal":         best_cand.n_nonlocal,
            "estimated_fidelity": round(best_sim.estimated_fidelity, 4),
        }

        # ── Phase 7: Explainability + Health Check ────────────────────────────
        expl = self._build_explainability(
            best_decision, baseline_metrics, all_reasoning, memory_summary,
            best_decision.weight_rationale,
        )
        hc = self._health_check.validate(
            final_metrics=final_metrics,
            baseline_metrics=baseline_metrics,
            estimated_fidelity=best_sim.estimated_fidelity,
            winning_strategy=best_cand.strategy,
            bus_message_count=len(self.bus.all_history()),
            simulation_method=best_sim.simulation_method,
            input_circuit_depth=circuit_profile.depth,
            improvements=expl.__dict__.get("improvements", {}),
        )
        # Print health check result
        if self.verbose:
            print(f"\n  [Health Check] {hc.verdict}")
            for w in hc.warnings:
                print(f"    WARNING: {w}")

        # ── Phase 8: Impact Statement ─────────────────────────────────────────
        impact = self._build_impact_statement(
            best_cand, best_sim, baseline_metrics, backend_profile,
        )
        if self.verbose:
            print(f"\n  [Impact Statement]\n  {impact}\n")

        # ── AgentOps final report ─────────────────────────────────────────────
        reasoning_log = {
            agent: {
                "confidence": r.confidence,
                "summary": r.result_summary,
                "caveats": r.caveats,
            }
            for agent, r in all_reasoning.items()
        }
        report = self.ops.finalize(
            best_strategy=best_cand.strategy,
            best_depth=best_cand.depth,
            best_nonlocal=best_cand.n_nonlocal,
            best_gates=best_cand.n_gates,
            best_fidelity=best_sim.estimated_fidelity,
            baseline_metrics=baseline_metrics,
            recommendation=best_decision.recommendation,
            total_iterations=iteration + 1,
            reasoning_log=reasoning_log,
        )
        report["bus_messages"]       = len(self.bus.all_history())
        report["mid_iter_corrections"] = total_corrections
        report["vetoed_strategies"]  = list(best_decision.vetoed_strategies)
        report["health_check"]       = hc.verdict
        report["impact_statement"]   = impact

        improvements = report.get("improvements", {})

        # ── Cross-run memory: record this run ─────────────────────────────────
        try:
            self._run_memory.record(RunRecord(
                fingerprint=fp,
                backend_name=self.backend_name,
                best_strategy=best_cand.strategy,
                depth_before=baseline_metrics.get("depth", circuit_profile.depth),
                depth_after=best_cand.depth,
                nonlocal_before=baseline_metrics.get("n_nonlocal", circuit_profile.n_nonlocal),
                nonlocal_after=best_cand.n_nonlocal,
                fidelity_before=baseline_metrics.get("fidelity", 0.5),
                fidelity_after=best_sim.estimated_fidelity,
                depth_reduction_pct=float(
                    improvements.get("depth_reduction", "+0.0%")
                    .replace("%", "").replace("+", "")
                ),
                iterations=iteration + 1,
            ))
        except Exception as e:
            logger.warning("[Orchestrator] Memory record failed: %s", e)

        total_ms = (time.time() - t_start) * 1000
        logger.info(
            "[Orchestrator] Done in %.1fms | %d iters | %d bus msgs | "
            "%d corrections | winner=%s | depth %d->%d | nonlocal %d->%d",
            total_ms, iteration + 1,
            len(self.bus.all_history()), total_corrections,
            best_cand.strategy,
            baseline_metrics.get("depth", -1), best_cand.depth,
            baseline_metrics.get("n_nonlocal", -1), best_cand.n_nonlocal,
        )

        # Collect conflict/resolution strings
        conflict_log    = [f"{r.conflict.optimization_claim} | {r.conflict.noise_critique}" for r in best_decision.resolutions]
        resolution_log  = [r.resolution for r in best_decision.resolutions]

        return QubitForgeResult(
            optimized_circuit=best_cand.circuit,
            baseline_circuit=baseline_circuit,
            winning_strategy=best_cand.strategy,
            iterations_run=iteration + 1,
            baseline_metrics=baseline_metrics,
            final_metrics=final_metrics,
            improvements=improvements,
            estimated_fidelity=best_sim.estimated_fidelity,
            experiment_id=self.ops.experiment_id,
            bus_message_count=len(self.bus.all_history()),
            mid_iter_corrections=total_corrections,
            report=report,
            agent_reasoning=all_reasoning,
            explainability=expl,
            health_check=hc,
            conflicts_detected=len(best_decision.conflicts),
            conflict_log=conflict_log,
            resolution_log=resolution_log,
            weight_rationale=best_decision.weight_rationale,
        )

    # ── bus wiring ────────────────────────────────────────────────────────────

    def _wire_agentops_to_bus(self) -> None:
        ops = self.ops
        def _log(topic_name: str):
            def handler(msg):
                ops.record(msg.sender, msg.topic.value, msg.payload, elapsed_ms=None)
            return handler
        for topic in Topic:
            self.bus.subscribe(topic, _log(topic.value))

    # ── explainability builder ────────────────────────────────────────────────

    def _build_explainability(
        self,
        decision: DecisionResult,
        baseline: Dict[str, float],
        reasoning: Dict[str, AgentReasoning],
        memory_summary: str,
        weight_rationale: str,
    ) -> ExplainabilityReport:
        best = decision.best_circuit
        sim  = decision.best_simulation

        bl_depth = baseline.get("depth", best.depth)
        bl_nl    = baseline.get("n_nonlocal", best.n_nonlocal)
        bl_gates = baseline.get("n_gates", best.n_gates)
        bl_fid   = baseline.get("fidelity", sim.estimated_fidelity)

        # What changed
        depth_delta = bl_depth - best.depth
        nl_delta    = bl_nl - best.n_nonlocal
        fid_delta   = sim.estimated_fidelity - bl_fid
        gate_delta  = bl_gates - best.n_gates

        changed_parts = []
        if abs(depth_delta) >= 1:
            changed_parts.append(
                f"depth {'reduced' if depth_delta > 0 else 'increased'} "
                f"from {bl_depth} to {best.depth} ({depth_delta:+d})"
            )
        if abs(nl_delta) >= 1:
            changed_parts.append(
                f"SWAP/2-qubit gates {'reduced' if nl_delta > 0 else 'increased'} "
                f"from {bl_nl} to {best.n_nonlocal} ({nl_delta:+d})"
            )
        if not changed_parts:
            changed_parts.append("no structural change vs Qiskit L3 baseline")
        what_changed = "; ".join(changed_parts) + "."

        # Why improved (or why not)
        if depth_delta > 0 or nl_delta > 0 or fid_delta > 0:
            why_improved = (
                f"Strategy '{best.strategy}' achieved better qubit mapping by "
                f"{'searching multiple initial layouts' if 'layout' in best.strategy else 'applying commutation and synthesis passes'}. "
                f"Fidelity estimate: {sim.estimated_fidelity:.4f} "
                f"({'improved' if fid_delta > 0 else 'comparable'} vs baseline {bl_fid:.4f})."
            )
            is_improvement = True
        else:
            why_improved = ""
            is_improvement = False

        failure_explanation = ""
        if not is_improvement:
            failure_explanation = (
                f"No improvement over Qiskit L3 baseline. "
                f"Likely causes: (1) circuit is already near-optimal for this backend topology, "
                f"(2) hardware coupling map constrains SWAP count to a minimum that Qiskit L3 already achieves, "
                f"(3) candidate-screening or Aer simulation may need recalibration. "
                f"Memory recall: {memory_summary}"
            )

        # Main contributor
        contributors = []
        for agent, r in reasoning.items():
            if r.confidence >= 0.75:
                contributors.append(f"{agent} (conf={r.confidence:.2f})")
        main_contributor = (
            " + ".join(contributors) if contributors
            else f"OptimizationAgent (strategy={best.strategy})"
        )

        # Trade-offs
        trade_offs = []
        for res in decision.resolutions:
            trade_offs.append(res.resolution[:120])
        if not trade_offs and abs(depth_delta) > 0 and abs(fid_delta) > 0:
            if depth_delta > 0 and fid_delta < 0:
                trade_offs.append(
                    f"Depth reduced by {depth_delta} but fidelity marginally worse ({fid_delta:+.4f}). "
                    "Accepted as the net Pareto score was highest."
                )
        trade_offs_str = " | ".join(trade_offs) if trade_offs else "No significant trade-offs."

        # Conflict summary
        if decision.conflicts:
            c = decision.conflicts[0]
            conflict_summary = (
                f"Conflict detected: Optimization claimed '{c.optimization_claim}' but "
                f"Noise Agent critiqued '{c.noise_critique}'. "
                f"Resolution: {decision.resolutions[0].resolution[:100] if decision.resolutions else 'none'}."
            )
        else:
            conflict_summary = "No agent conflicts detected. All agents agreed on winner."

        # Confidence breakdown
        conf_breakdown = {
            agent: r.confidence for agent, r in reasoning.items()
        }

        # Impact statement
        impact = self._build_impact_statement(best, sim, baseline, None)

        return ExplainabilityReport(
            what_changed=what_changed,
            why_improved=why_improved,
            main_contributor=main_contributor,
            trade_offs=trade_offs_str,
            agent_conflict_summary=conflict_summary,
            adaptive_weight_rationale=weight_rationale,
            failure_explanation=failure_explanation,
            impact_statement=impact,
            confidence_breakdown=conf_breakdown,
            is_improvement=is_improvement,
        )

    def _build_impact_statement(
        self,
        best_cand,
        best_sim,
        baseline: Dict,
        backend_profile: Optional[BackendProfile],
    ) -> str:
        bl_nl  = baseline.get("n_nonlocal", best_cand.n_nonlocal)
        bl_fid = baseline.get("fidelity", best_sim.estimated_fidelity)
        fid_gain = best_sim.estimated_fidelity - bl_fid
        nl_gain  = bl_nl - best_cand.n_nonlocal

        lines = [
            "Quantum hardware impact of this optimization:"
        ]
        if nl_gain > 0:
            lines.append(
                f"  - Reduced 2-qubit gate count by {nl_gain} gates. "
                f"Each eliminated CX gate reduces the expected error contribution "
                f"by ~{baseline.get('cx_error', 0.012):.3f} (depolarizing noise), "
                f"directly improving execution fidelity on real hardware."
            )
        if fid_gain > 0:
            lines.append(
                f"  - Estimated fidelity improved from {bl_fid:.4f} to "
                f"{best_sim.estimated_fidelity:.4f} (+{fid_gain:.4f}). "
                f"This means the optimized circuit has a {fid_gain*100:.1f}% higher "
                f"probability of producing a correct measurement outcome."
            )
        if not nl_gain and not (fid_gain > 0):
            lines.append(
                "  - No measurable improvement over Qiskit L3 baseline in this run. "
                "The circuit may already be hardware-optimal given the coupling constraints."
            )
        lines.append(
            f"  - Strategy '{best_cand.strategy}' selected by autonomous multi-agent "
            f"reasoning with {best_sim.simulation_method} simulation."
        )
        return "\n".join(lines)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _compute_baseline(self, circuit: QuantumCircuit, bp: BackendProfile):
        """
        Phase 1: Multi-seed baseline. Runs Qiskit L3 with 5 seeds and picks
        the best by depth + nonlocal score. This ensures QubitForge is always
        compared against the BEST Qiskit can do, not a lucky or unlucky seed.
        """
        logger.info("[Orchestrator] Computing multi-seed Qiskit L3 baseline (5 seeds)...")
        SEEDS = [42, 7, 13, 99, 137]
        best_circuit, best_metrics = None, None
        best_score = float('inf')
        seed_results = []

        for seed in SEEDS:
            try:
                bl = transpile(
                    circuit,
                    coupling_map=CouplingMap(bp.coupling_map),
                    basis_gates=bp.basis_gates,
                    optimization_level=3,
                    seed_transpiler=seed,
                )
                cx_err = bp.mean_cx_error
                score = bl.depth() * 0.6 + bl.num_nonlocal_gates() * 0.4
                metrics = {
                    "depth":      bl.depth(),
                    "n_gates":    bl.size(),
                    "n_nonlocal": bl.num_nonlocal_gates(),
                    "fidelity":   round(math.exp(-bl.num_nonlocal_gates() * cx_err), 4),
                    "cx_error":   cx_err,
                    "baseline_seed": seed,
                }
                seed_results.append((seed, bl.depth(), bl.num_nonlocal_gates(), score))
                if score < best_score:
                    best_score, best_circuit, best_metrics = score, bl, metrics
            except Exception as e:
                logger.debug("[Orchestrator] Baseline seed=%d failed: %s", seed, e)

        if best_circuit is None:
            logger.warning("[Orchestrator] All baseline seeds failed. Using raw circuit.")
            return circuit, {
                "depth": circuit.depth(), "n_gates": circuit.size(),
                "n_nonlocal": circuit.num_nonlocal_gates(), "fidelity": 0.5,
                "baseline_seed": -1,
            }

        logger.info(
            "[Orchestrator] Multi-seed baseline: best_seed=%d depth=%d nonlocal=%d fidelity=%.4f",
            best_metrics['baseline_seed'], best_metrics['depth'],
            best_metrics['n_nonlocal'], best_metrics['fidelity'],
        )
        logger.info(
            "[Orchestrator] Seed comparison: %s",
            " | ".join(f"s{s}:d={d},nl={nl}" for s, d, nl, _ in seed_results),
        )
        return best_circuit, best_metrics

    def _trivial_result(self, circuit: QuantumCircuit, profile: CircuitProfile) -> QubitForgeResult:
        metrics = {
            "depth": profile.depth, "n_gates": profile.n_gates,
            "n_nonlocal": profile.n_nonlocal, "estimated_fidelity": 0.99,
        }
        report = self.ops.finalize(
            best_strategy="passthrough", best_depth=profile.depth,
            best_nonlocal=profile.n_nonlocal, best_gates=profile.n_gates,
            best_fidelity=0.99, baseline_metrics=metrics,
            recommendation="Circuit already optimal.", total_iterations=0,
        )
        hc = self._health_check.validate(
            final_metrics=metrics, baseline_metrics=metrics,
            estimated_fidelity=0.99, winning_strategy="passthrough",
            bus_message_count=len(self.bus.all_history()),
            simulation_method="analytic", input_circuit_depth=profile.depth,
            improvements={"depth_reduction": "+0.0%"},
        )
        return QubitForgeResult(
            optimized_circuit=circuit, baseline_circuit=circuit,
            winning_strategy="passthrough", iterations_run=0,
            baseline_metrics=metrics, final_metrics=metrics,
            improvements={"depth_reduction": "+0.0%"},
            estimated_fidelity=0.99, experiment_id=self.ops.experiment_id,
            bus_message_count=len(self.bus.all_history()),
            mid_iter_corrections=0, report=report,
            health_check=hc,
        )
