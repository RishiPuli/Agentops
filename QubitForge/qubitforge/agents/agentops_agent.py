# -*- coding: utf-8 -*-
"""
Agent 7: AgentOps / Observability Agent
==========================================
Full-stack observability for the QubitForge multi-agent system.

Responsibilities:
  - Structured JSON event logging (every agent decision)
  - Per-iteration metrics tracking
  - Circuit diff reporting (before/after)
  - Experiment history (persisted to disk)
  - Rich console output for human review
  - Final report generation
  - Explainability: WHY each decision was made

Design: event-sourced. Every agent emits events via `record()`.
This agent is the single write path for all audit data.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("qubitforge.agentops")


@dataclass
class AgentEvent:
    """Immutable audit record for a single agent action."""
    timestamp: str
    experiment_id: str
    iteration: int
    agent: str
    event_type: str         # "start" | "result" | "decision" | "error" | "final"
    data: Dict[str, Any]
    elapsed_ms: Optional[float] = None


class AgentOpsAgent:
    """
    Observability backbone for the QubitForge system.

    Usage:
        ops = AgentOpsAgent(experiment_id="run_001", log_dir="./logs")
        ops.start_experiment(circuit, backend_name)
        ops.record("CircuitAnalysisAgent", "result", {"depth": 12})
        ops.record("DecisionAgent", "decision", {"winner": "ai_full"})
        report = ops.finalize(best_circuit, baseline_metrics)
    """

    def __init__(
        self,
        experiment_id: Optional[str] = None,
        log_dir: str = "./qubitforge_logs",
        verbose: bool = True,
    ):
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.experiment_id = experiment_id or f"qf_{ts}"
        self.log_dir = Path(log_dir)
        self.verbose = verbose
        self._events: List[AgentEvent] = []
        self._t0 = time.time()
        self._iteration = 0
        self._iteration_metrics: List[Dict[str, Any]] = []

        # Setup dirs
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._event_file = self.log_dir / f"{self.experiment_id}_events.jsonl"
        self._report_file = self.log_dir / f"{self.experiment_id}_report.json"

        self._setup_logging()
        logger.info("[AgentOpsAgent] Experiment '%s' initialized | log_dir=%s",
                    self.experiment_id, self.log_dir)

    # ── public API ────────────────────────────────────────────────────────────

    def start_experiment(self, circuit_name: str, n_qubits: int, backend_name: str):
        self.record("Orchestrator", "start", {
            "circuit_name": circuit_name,
            "n_qubits": n_qubits,
            "backend_name": backend_name,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        if self.verbose:
            print(f"\n{'='*65}")
            print(f"  QubitForge Experiment: {self.experiment_id}")
            print(f"  Circuit: {circuit_name} ({n_qubits}q) → Backend: {backend_name}")
            print(f"{'='*65}")

    def set_iteration(self, iteration: int):
        self._iteration = iteration
        if self.verbose:
            print(f"\n{'─'*65}")
            print(f"  ITERATION {iteration + 1}")
            print(f"{'─'*65}")

    def record(
        self,
        agent: str,
        event_type: str,
        data: Dict[str, Any],
        elapsed_ms: Optional[float] = None,
    ):
        event = AgentEvent(
            timestamp=datetime.now(timezone.utc).isoformat(),
            experiment_id=self.experiment_id,
            iteration=self._iteration,
            agent=agent,
            event_type=event_type,
            data=data,
            elapsed_ms=elapsed_ms,
        )
        self._events.append(event)
        self._write_event(event)

        if self.verbose:
            self._print_event(event)

    def record_iteration_summary(
        self,
        iteration: int,
        candidates_count: int,
        best_strategy: str,
        best_depth: int,
        best_nonlocal: int,
        best_fidelity: float,
        confidence: float,
        feedback_reason: str,
    ):
        summary = {
            "iteration": iteration,
            "candidates": candidates_count,
            "best_strategy": best_strategy,
            "best_depth": best_depth,
            "best_nonlocal": best_nonlocal,
            "best_fidelity": round(best_fidelity, 4),
            "confidence": round(confidence, 3),
            "feedback_reason": feedback_reason,
        }
        self._iteration_metrics.append(summary)
        self.record("Orchestrator", "iteration_summary", summary)

        if self.verbose:
            print(f"\n  ╔{'═'*55}╗")
            print(f"  ║  Iteration {iteration+1} Summary{' '*43}║")
            print(f"  ╠{'═'*55}╣")
            print(f"  ║  Best strategy  : {best_strategy:<35} ║")
            print(f"  ║  Depth          : {best_depth:<35} ║")
            print(f"  ║  Non-local gates: {best_nonlocal:<35} ║")
            print(f"  ║  Est. fidelity  : {best_fidelity:<35.4f} ║")
            print(f"  ║  Confidence     : {confidence:<35.3f} ║")
            print(f"  ║  Feedback       : {feedback_reason[:35]:<35} ║")
            print(f"  ╚{'═'*55}╝")

    def finalize(
        self,
        best_strategy: str,
        best_depth: int,
        best_nonlocal: int,
        best_gates: int,           # BUG FIX: was missing, causing wrong gate_reduction
        best_fidelity: float,
        baseline_metrics: Dict[str, float],
        recommendation: str,
        total_iterations: int,
        reasoning_log: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        """Generate and persist the final experiment report."""
        elapsed_total = (time.time() - self._t0) * 1000

        report = {
            "experiment_id": self.experiment_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "total_elapsed_ms": round(elapsed_total, 1),
            "total_iterations": total_iterations,
            "final_result": {
                "strategy":           best_strategy,
                "depth":              best_depth,
                "n_nonlocal":         best_nonlocal,
                "n_gates":            best_gates,
                "estimated_fidelity": round(best_fidelity, 4),
            },
            "baseline": baseline_metrics,
            "improvements": self._compute_improvements(
                best_depth, best_nonlocal, best_gates, best_fidelity, baseline_metrics
            ),
            "iteration_history": self._iteration_metrics,
            "total_events": len(self._events),
            "recommendation": recommendation,
        }
        if reasoning_log:
            report["reasoning_log"] = reasoning_log

        with open(self._report_file, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, default=str)

        self.record("Orchestrator", "final", {
            "report_path": str(self._report_file),
            "elapsed_ms": round(elapsed_total, 1),
        })

        if self.verbose:
            self._print_final_report(report)

        logger.info("[AgentOpsAgent] Report saved to %s", self._report_file)
        return report

    # ── private ───────────────────────────────────────────────────────────────

    def _write_event(self, event: AgentEvent):
        """Append event to JSONL file (one JSON object per line)."""
        try:
            with open(self._event_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(event), default=str) + "\n")
        except Exception as exc:
            logger.warning("[AgentOpsAgent] Failed to write event: %s", exc)

    def _print_event(self, event: AgentEvent):
        """Human-readable console output for agent events."""
        icon = {
            "start": "🚀", "result": "📊", "decision": "🎯",
            "error": "❌", "final": "✅", "iteration_summary": "📋",
        }.get(event.event_type, "•")
        # Only print high-value events to keep console clean
        if event.event_type in ("start", "decision", "error", "final"):
            print(f"  {icon} [{event.agent}] {event.event_type}: ", end="")
            key_data = {k: v for k, v in event.data.items()
                        if k not in ("recommendation",) and not isinstance(v, dict)}
            print(json.dumps(key_data, default=str))

    def _compute_improvements(
        self,
        depth: int,
        n_nonlocal: int,
        n_gates: int,              # BUG FIX #3: was missing, so gate_reduction was wrong
        fidelity: float,
        baseline: Dict[str, float],
    ) -> Dict[str, str]:
        def pct(b, a):
            if b == 0:
                return "N/A"
            return f"{(b - a) / b * 100:+.1f}%"

        return {
            "depth_reduction":    pct(baseline.get("depth",     depth),     depth),
            "nonlocal_reduction": pct(baseline.get("n_nonlocal", n_nonlocal), n_nonlocal),
            "gate_reduction":     pct(baseline.get("n_gates",   n_gates),   n_gates),   # FIXED
            "fidelity_gain": pct(
                1.0 - baseline.get("fidelity", 0.5),
                1.0 - fidelity,
            ) if "fidelity" in baseline else "N/A",
        }

    def _print_final_report(self, report: Dict[str, Any]):
        imp = report.get("improvements", {})
        fr = report.get("final_result", {})
        bl = report.get("baseline", {})
        print(f"\n{'='*65}")
        print(f"  QUBITFORGE FINAL REPORT — {report['experiment_id']}")
        print(f"{'='*65}")
        print(f"  Total time      : {report['total_elapsed_ms']:.0f} ms")
        print(f"  Total iterations: {report['total_iterations']}")
        print(f"  Winning strategy: {fr.get('strategy')}")
        print(f"")
        print(f"  {'Metric':<20} {'Baseline':>10} {'QubitForge':>12} {'Δ':>10}")
        print(f"  {'─'*54}")
        print(f"  {'Depth':<20} {bl.get('depth', '?'):>10} {fr.get('depth', '?'):>12} {imp.get('depth_reduction', '?'):>10}")
        print(f"  {'Non-local gates':<20} {bl.get('n_nonlocal', '?'):>10} {fr.get('n_nonlocal', '?'):>12} {imp.get('nonlocal_reduction', '?'):>10}")
        print(f"  {'Est. fidelity':<20} {bl.get('fidelity', '?'):>10} {fr.get('estimated_fidelity', '?'):>12} {imp.get('fidelity_gain', '?'):>10}")
        print(f"{'='*65}\n")

    def _setup_logging(self):
        log_file = self.log_dir / f"{self.experiment_id}.log"
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
        fh.setFormatter(fmt)
        logging.getLogger("qubitforge").addHandler(fh)
        logging.getLogger("qubitforge").setLevel(logging.DEBUG)
