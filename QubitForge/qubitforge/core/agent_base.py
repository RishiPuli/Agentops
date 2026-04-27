# -*- coding: utf-8 -*-
"""
QubitForge Core: Autonomous Agent Base Class
=============================================
Every QubitForge agent extends this class.

What this gives each agent:
  1. Bus connectivity — publish/subscribe to any topic
  2. Internal memory — persists learned patterns across iterations
  3. Reasoning engine — generates structured hypotheses about current state
  4. Self-assessment — each agent scores its own confidence
  5. Peer querying — agents can read what other agents published
  6. Disagreement mechanism — agents can formally challenge peer decisions
  7. Blacklist management — agents can flag strategies/qubits as failing
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from .message_bus import AgentMessageBus, Message, Priority, Topic

logger = logging.getLogger("qubitforge.agent_base")


# ─────────────────────────────────────────────────────────────────────────────
# Shared reasoning structures
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Hypothesis:
    """A structured belief an agent holds about the current system state."""
    agent: str
    claim: str                  # what the agent believes
    confidence: float           # [0, 1]
    evidence: Dict[str, Any]    # supporting data
    iteration: int
    actionable: bool            # does this require another agent to act?
    target_agent: Optional[str] = None   # which agent should act on this
    suggested_action: Optional[str] = None


@dataclass
class AgentMemory:
    """
    Per-agent persistent memory across iterations and runs.
    Agents use this to avoid repeating mistakes and to build
    cumulative knowledge about circuit-backend pairs.
    """
    # Strategy performance: strategy_name → list of (depth, n_nonlocal, fidelity)
    strategy_outcomes: Dict[str, List[Dict[str, float]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    # Which strategies were blacklisted in this run
    blacklisted_strategies: Set[str] = field(default_factory=set)
    # Accumulated hypotheses
    hypotheses: List[Hypothesis] = field(default_factory=list)
    # Cross-iteration notes: any key → value store
    notes: Dict[str, Any] = field(default_factory=dict)
    # How many iterations have been run
    n_iterations: int = 0

    def record_outcome(self, strategy: str, depth: int, n_nonlocal: int, fidelity: float):
        self.strategy_outcomes[strategy].append({
            "depth": depth, "n_nonlocal": n_nonlocal, "fidelity": fidelity
        })

    def best_known_strategy(self) -> Optional[str]:
        if not self.strategy_outcomes:
            return None
        return min(
            self.strategy_outcomes,
            key=lambda s: sum(o["depth"] + o["n_nonlocal"] for o in self.strategy_outcomes[s])
            / len(self.strategy_outcomes[s]),
        )

    def mean_fidelity(self, strategy: str) -> Optional[float]:
        outcomes = self.strategy_outcomes.get(strategy)
        if not outcomes:
            return None
        return sum(o["fidelity"] for o in outcomes) / len(outcomes)

    def blacklist(self, strategy: str, reason: str):
        self.blacklisted_strategies.add(strategy)
        self.notes[f"blacklist_{strategy}"] = reason

    def is_blacklisted(self, strategy: str) -> bool:
        return strategy in self.blacklisted_strategies

    def add_hypothesis(self, h: Hypothesis):
        self.hypotheses.append(h)

    def latest_hypothesis(self) -> Optional[Hypothesis]:
        return self.hypotheses[-1] if self.hypotheses else None


# ─────────────────────────────────────────────────────────────────────────────
# Base Class
# ─────────────────────────────────────────────────────────────────────────────

class AutonomousAgent(ABC):
    """
    Base class for all QubitForge agents.

    Provides:
    - Bus connectivity (publish + subscribe)
    - Internal memory across iterations
    - Structured hypothesis generation
    - Peer disagreement/challenge mechanism
    - Self-timing and confidence tracking
    """

    def __init__(self, bus: AgentMessageBus, name: str):
        self.bus = bus
        self.name = name
        self.memory = AgentMemory()
        self._log = logging.getLogger(f"qubitforge.{name.lower().replace(' ', '_')}")
        self._confidence: float = 1.0
        self._last_run_ms: float = 0.0
        self._iteration: int = 0

        # Register subscriptions
        self._register_subscriptions()

    # ── abstract interface ────────────────────────────────────────────────────

    @abstractmethod
    def _register_subscriptions(self) -> None:
        """Subscribe to topics this agent wants to react to."""
        pass

    # ── publishing helpers ────────────────────────────────────────────────────

    def emit(self, topic: Topic, payload: Dict[str, Any],
             priority: Priority = Priority.NORMAL) -> int:
        return self.bus.emit(topic, self.name, payload, priority)

    def emit_urgent(self, topic: Topic, payload: Dict[str, Any]) -> int:
        return self.emit(topic, payload, Priority.URGENT)

    # ── reasoning engine ──────────────────────────────────────────────────────

    def hypothesize(
        self,
        claim: str,
        confidence: float,
        evidence: Dict[str, Any],
        actionable: bool = False,
        target_agent: Optional[str] = None,
        suggested_action: Optional[str] = None,
    ) -> Hypothesis:
        """
        Generate a structured hypothesis and publish it on the bus.
        Other agents can subscribe to HYPOTHESIS_PUBLISHED to react.
        """
        h = Hypothesis(
            agent=self.name,
            claim=claim,
            confidence=confidence,
            evidence=evidence,
            iteration=self._iteration,
            actionable=actionable,
            target_agent=target_agent,
            suggested_action=suggested_action,
        )
        self.memory.add_hypothesis(h)
        self._log.info("  [%s] 🧠 Hypothesis (conf=%.2f): %s", self.name, confidence, claim)
        if actionable:
            self.emit(Topic.HYPOTHESIS_PUBLISHED, {
                "agent": self.name,
                "claim": claim,
                "confidence": confidence,
                "evidence": evidence,
                "target_agent": target_agent,
                "suggested_action": suggested_action,
            }, priority=Priority.URGENT if confidence > 0.8 else Priority.NORMAL)
        return h

    # ── disagreement / challenge ──────────────────────────────────────────────

    def challenge(
        self,
        peer_name: str,
        objection: str,
        evidence: Dict[str, Any],
        severity: float = 0.5,   # [0, 1]
    ) -> None:
        """
        Formally challenge another agent's output.
        Published as AGENT_DISAGREEMENT on the bus.
        Peers can subscribe and react.
        """
        self._log.warning(
            "  [%s] ⚡ Challenging %s: %s (severity=%.2f)",
            self.name, peer_name, objection, severity,
        )
        self.emit(Topic.AGENT_DISAGREEMENT, {
            "challenger": self.name,
            "target": peer_name,
            "objection": objection,
            "evidence": evidence,
            "severity": severity,
        }, priority=Priority.URGENT if severity > 0.7 else Priority.NORMAL)

    # ── peer querying ─────────────────────────────────────────────────────────

    def latest_from_peer(self, topic: Topic) -> Optional[Dict[str, Any]]:
        """Read the most recent message on a topic from any sender."""
        msg = self.bus.latest_on(topic)
        return msg.payload if msg else None

    def all_from_peer(self, topic: Topic) -> List[Dict[str, Any]]:
        return [m.payload for m in self.bus.messages_on(topic)]

    # ── memory helpers ────────────────────────────────────────────────────────

    def update_iteration(self, iteration: int) -> None:
        self._iteration = iteration

    def recall_best_strategy(self) -> Optional[str]:
        return self.memory.best_known_strategy()

    def is_strategy_blacklisted(self, strategy: str) -> bool:
        return self.memory.is_blacklisted(strategy)

    def blacklist_strategy(self, strategy: str, reason: str) -> None:
        self.memory.blacklist(strategy, reason)
        self.emit(Topic.STRATEGY_BLACKLISTED, {
            "agent": self.name,
            "strategy": strategy,
            "reason": reason,
        })
        self._log.warning("  [%s] 🚫 Blacklisted strategy '%s': %s",
                          self.name, strategy, reason)

    # ── timing / confidence ───────────────────────────────────────────────────

    def timed(self, fn, *args, **kwargs):
        """Run a function and record its elapsed time."""
        t0 = time.time()
        result = fn(*args, **kwargs)
        self._last_run_ms = (time.time() - t0) * 1000
        return result
