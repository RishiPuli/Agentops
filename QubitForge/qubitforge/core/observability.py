# -*- coding: utf-8 -*-
"""
QubitForge AgentOps — Observability, Drift Detection & Metrics
Tracks per-agent execution time, success/failure, strategy performance,
drift signals and generates structured logs.
"""
from __future__ import annotations
import time
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from pathlib import Path


@dataclass
class AgentMetric:
    agent:          str
    iteration:      int
    exec_time_s:    float
    success:        bool
    strategy:       str  = ""
    depth:          int  = 0
    fidelity:       float = 0.0
    confidence:     float = 0.0
    error_msg:      str  = ""
    timestamp:      float = field(default_factory=time.time)


@dataclass
class DriftSignal:
    detected:       bool
    metric:         str          # "fidelity" | "depth" | "success_rate"
    current_value:  float
    baseline_value: float
    delta_pct:      float
    severity:       str          # "LOW" | "MEDIUM" | "HIGH"
    recommendation: str


class ObservabilityEngine:
    """Full observability: metrics, drift detection, structured event log."""

    DRIFT_THRESHOLDS = {"LOW": 0.05, "MEDIUM": 0.15, "HIGH": 0.30}

    def __init__(self, log_dir: str = "./qubitforge_logs"):
        self._metrics:     List[AgentMetric]   = []
        self._run_history: List[dict]           = []   # cross-run summaries
        self._events:      List[dict]           = []   # structured event stream
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._run_start = time.time()

    # ── metric recording ─────────────────────────────────────────────────────

    def record(self, agent: str, iteration: int, exec_time_s: float,
               success: bool, strategy: str = "", depth: int = 0,
               fidelity: float = 0.0, confidence: float = 0.0,
               error_msg: str = "") -> AgentMetric:
        m = AgentMetric(agent=agent, iteration=iteration,
                        exec_time_s=exec_time_s, success=success,
                        strategy=strategy, depth=depth, fidelity=fidelity,
                        confidence=confidence, error_msg=error_msg)
        self._metrics.append(m)
        self._emit_event("metric", {
            "agent": agent, "iter": iteration, "exec_s": exec_time_s,
            "ok": success, "strategy": strategy, "fid": fidelity,
        })
        return m

    def _emit_event(self, kind: str, payload: dict):
        self._events.append({
            "t":       round(time.time() - self._run_start, 3),
            "kind":    kind,
            "payload": payload,
        })

    # ── computed metrics ──────────────────────────────────────────────────────

    def agent_summary(self) -> List[dict]:
        by_agent: Dict[str, List[AgentMetric]] = {}
        for m in self._metrics:
            by_agent.setdefault(m.agent, []).append(m)
        out = []
        for agent, ms in by_agent.items():
            successes = sum(1 for m in ms if m.success)
            out.append({
                "agent":        agent,
                "calls":        len(ms),
                "success_rate": round(successes / len(ms), 3),
                "avg_time_s":   round(sum(m.exec_time_s for m in ms) / len(ms), 3),
                "max_time_s":   round(max(m.exec_time_s for m in ms), 3),
                "avg_fidelity": round(sum(m.fidelity for m in ms) / len(ms), 4),
                "avg_confidence": round(sum(m.confidence for m in ms) / len(ms), 3),
                "errors":       [m.error_msg for m in ms if m.error_msg],
            })
        return out

    def strategy_performance(self) -> List[dict]:
        by_strat: Dict[str, List[AgentMetric]] = {}
        for m in self._metrics:
            if m.strategy:
                by_strat.setdefault(m.strategy, []).append(m)
        out = []
        for strat, ms in sorted(by_strat.items(),
                                 key=lambda x: -sum(m.fidelity for m in x[1])/len(x[1])):
            wins = sum(1 for m in ms if m.success)
            out.append({
                "strategy":     strat,
                "trials":       len(ms),
                "win_rate":     round(wins / len(ms), 3),
                "avg_depth":    round(sum(m.depth for m in ms) / len(ms), 1),
                "avg_fidelity": round(sum(m.fidelity for m in ms) / len(ms), 4),
                "avg_time_s":   round(sum(m.exec_time_s for m in ms) / len(ms), 3),
            })
        return out

    def total_run_time(self) -> float:
        return round(time.time() - self._run_start, 2)

    def error_count(self) -> int:
        return sum(1 for m in self._metrics if not m.success)

    def iteration_count(self) -> int:
        return max((m.iteration for m in self._metrics), default=0) + 1

    # ── drift detection ───────────────────────────────────────────────────────

    def detect_drift(self, current_fidelity: float,
                     baseline_fidelity: float) -> DriftSignal:
        if baseline_fidelity <= 0:
            return DriftSignal(False, "fidelity", current_fidelity,
                               baseline_fidelity, 0.0, "LOW", "Baseline unavailable")
        delta = (baseline_fidelity - current_fidelity) / baseline_fidelity
        severity = "LOW"
        for sev, thresh in [("HIGH", 0.30), ("MEDIUM", 0.15), ("LOW", 0.05)]:
            if delta >= thresh:
                severity = sev
                break
        detected = delta >= 0.05
        recs = {
            "LOW":    "Minor drift — monitor next 2 runs",
            "MEDIUM": "Moderate drift — increase iterations or switch backend",
            "HIGH":   "Severe drift — circuit topology may be incompatible with backend",
        }
        return DriftSignal(
            detected=detected, metric="fidelity",
            current_value=round(current_fidelity, 4),
            baseline_value=round(baseline_fidelity, 4),
            delta_pct=round(delta * 100, 2),
            severity=severity,
            recommendation=recs[severity],
        )

    # ── structured log export ─────────────────────────────────────────────────

    def export_log(self, run_id: str) -> str:
        path = self._log_dir / f"obs_{run_id}.json"
        data = {
            "run_id":      run_id,
            "total_s":     self.total_run_time(),
            "agents":      self.agent_summary(),
            "strategies":  self.strategy_performance(),
            "events":      self._events[-100:],
        }
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return str(path)

    def events(self) -> List[dict]:
        return list(self._events)
