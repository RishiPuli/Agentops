# -*- coding: utf-8 -*-
"""
QubitForge AgentOps — Agent Lifecycle Management
Tracks every agent through: REGISTERED → INITIALIZED → RUNNING →
MONITORING → COMPLETED | FAILED → RETIRED
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class LifecycleState(str, Enum):
    REGISTERED  = "REGISTERED"
    INITIALIZED = "INITIALIZED"
    RUNNING     = "RUNNING"
    MONITORING  = "MONITORING"
    COMPLETED   = "COMPLETED"
    FAILED      = "FAILED"
    RETIRED     = "RETIRED"


VALID_TRANSITIONS = {
    LifecycleState.REGISTERED:  {LifecycleState.INITIALIZED, LifecycleState.FAILED},
    LifecycleState.INITIALIZED: {LifecycleState.RUNNING,     LifecycleState.FAILED},
    LifecycleState.RUNNING:     {LifecycleState.MONITORING,  LifecycleState.COMPLETED, LifecycleState.FAILED},
    LifecycleState.MONITORING:  {LifecycleState.RUNNING,     LifecycleState.COMPLETED, LifecycleState.FAILED},
    LifecycleState.COMPLETED:   {LifecycleState.RETIRED},
    LifecycleState.FAILED:      {LifecycleState.RETIRED,     LifecycleState.INITIALIZED},
    LifecycleState.RETIRED:     set(),
}

ROLE_MAP = {
    "CircuitAnalysisAgent":      "PLANNER",
    "BackendIntelligenceAgent":  "PLANNER",
    "OptimizationAgent":         "EXECUTOR",
    "NoiseSimulationAgent":      "EVALUATOR",
    "DecisionAgent":             "DECISION",
    "FeedbackAgent":             "MONITOR",
    "AgentOpsAgent":             "MEMORY",
}

STATE_EMOJI = {
    LifecycleState.REGISTERED:  "📋",
    LifecycleState.INITIALIZED: "🔧",
    LifecycleState.RUNNING:     "⚡",
    LifecycleState.MONITORING:  "👁️",
    LifecycleState.COMPLETED:   "✅",
    LifecycleState.FAILED:      "❌",
    LifecycleState.RETIRED:     "💤",
}


@dataclass
class LifecycleEvent:
    agent:      str
    from_state: LifecycleState
    to_state:   LifecycleState
    timestamp:  float = field(default_factory=time.time)
    reason:     str   = ""
    duration_s: float = 0.0


@dataclass
class AgentLifecycleRecord:
    agent:       str
    role:        str
    state:       LifecycleState        = LifecycleState.REGISTERED
    events:      List[LifecycleEvent]  = field(default_factory=list)
    started_at:  Optional[float]       = None
    finished_at: Optional[float]       = None
    error:       Optional[str]         = None
    iterations:  int                   = 0
    successes:   int                   = 0
    failures:    int                   = 0

    @property
    def duration_s(self) -> float:
        if self.started_at and self.finished_at:
            return round(self.finished_at - self.started_at, 3)
        if self.started_at:
            return round(time.time() - self.started_at, 3)
        return 0.0

    @property
    def success_rate(self) -> float:
        total = self.successes + self.failures
        return round(self.successes / total, 3) if total else 1.0


class AgentLifecycleTracker:
    """Central registry for all agent lifecycle states."""

    def __init__(self):
        self._records: Dict[str, AgentLifecycleRecord] = {}
        self._global_events: List[LifecycleEvent] = []

    def register(self, agent: str) -> AgentLifecycleRecord:
        role = ROLE_MAP.get(agent, "UNKNOWN")
        rec = AgentLifecycleRecord(agent=agent, role=role)
        self._records[agent] = rec
        self._emit(agent, LifecycleState.REGISTERED, LifecycleState.REGISTERED, "Agent registered")
        return rec

    def transition(self, agent: str, to_state: LifecycleState, reason: str = "") -> bool:
        rec = self._records.get(agent)
        if rec is None:
            rec = self.register(agent)
        from_state = rec.state
        allowed = VALID_TRANSITIONS.get(from_state, set())
        if to_state not in allowed and to_state != from_state:
            return False  # invalid transition — silently ignore
        ev = LifecycleEvent(agent=agent, from_state=from_state,
                            to_state=to_state, reason=reason)
        rec.events.append(ev)
        self._global_events.append(ev)
        rec.state = to_state
        if to_state == LifecycleState.RUNNING and rec.started_at is None:
            rec.started_at = time.time()
        if to_state in (LifecycleState.COMPLETED, LifecycleState.FAILED, LifecycleState.RETIRED):
            rec.finished_at = time.time()
        if to_state == LifecycleState.COMPLETED:
            rec.successes += 1
        if to_state == LifecycleState.FAILED:
            rec.failures  += 1
        return True

    def _emit(self, agent: str, from_s: LifecycleState, to_s: LifecycleState, reason: str):
        ev = LifecycleEvent(agent=agent, from_state=from_s, to_state=to_s, reason=reason)
        if agent in self._records:
            self._records[agent].events.append(ev)
        self._global_events.append(ev)

    def all_records(self) -> Dict[str, AgentLifecycleRecord]:
        return dict(self._records)

    def summary(self) -> List[dict]:
        out = []
        for name, rec in self._records.items():
            out.append({
                "agent":        name,
                "role":         rec.role,
                "state":        rec.state.value,
                "emoji":        STATE_EMOJI[rec.state],
                "duration_s":   rec.duration_s,
                "success_rate": rec.success_rate,
                "iterations":   rec.iterations,
                "error":        rec.error or "",
            })
        return out

    def global_events(self) -> List[dict]:
        return [
            {
                "t":      round(ev.timestamp, 2),
                "agent":  ev.agent,
                "from":   ev.from_state.value,
                "to":     ev.to_state.value,
                "reason": ev.reason,
            }
            for ev in self._global_events[-50:]
        ]


# Singleton for the current run
_tracker: Optional[AgentLifecycleTracker] = None


def get_tracker() -> AgentLifecycleTracker:
    global _tracker
    if _tracker is None:
        _tracker = AgentLifecycleTracker()
    return _tracker


def reset_tracker() -> AgentLifecycleTracker:
    global _tracker
    _tracker = AgentLifecycleTracker()
    return _tracker
