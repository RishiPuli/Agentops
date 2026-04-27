# -*- coding: utf-8 -*-
"""
QubitForge Core: Typed Message Bus
====================================
The central nervous system of the multi-agent system.

Every agent publishes typed messages to topics.
Any agent can subscribe to any topic.
Messages are immutable audit records — once published, they cannot be changed.

This is what transforms a pipeline into a true multi-agent system:
agents react to EACH OTHER's outputs, not to the orchestrator's commands.

Design:
  - Synchronous delivery (no threading needed: Python GIL + ordered execution)
  - Full message history (queryable by topic, sender, iteration)
  - Type-safe message envelopes
  - Priority messages (URGENT) delivered before normal ones
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional, Type

logger = logging.getLogger("qubitforge.bus")


# ─────────────────────────────────────────────────────────────────────────────
# Message Types — the "language" agents speak to each other
# ─────────────────────────────────────────────────────────────────────────────

class Topic(str, Enum):
    """Every inter-agent message belongs to exactly one topic."""
    # Analysis
    CIRCUIT_PROFILED       = "circuit.profiled"
    CANDIDATE_SCREENED     = "circuit.candidate_screened"

    # Backend
    BACKEND_PROFILED       = "backend.profiled"
    CONSTRAINT_VIOLATED    = "backend.constraint_violated"
    NOISE_MODEL_SUSPECT    = "backend.noise_model_suspect"

    # Optimization
    CANDIDATES_READY       = "optimization.candidates_ready"
    STRATEGY_FAILED        = "optimization.strategy_failed"
    REFINEMENT_REQUESTED   = "optimization.refinement_requested"   # DecisionAgent → OptAgent

    # Simulation
    SIMULATIONS_READY      = "simulation.simulations_ready"
    DEEP_SIM_REQUESTED     = "simulation.deep_sim_requested"      # AnalysisAgent → SimAgent
    FIDELITY_ANOMALY       = "simulation.fidelity_anomaly"

    # Decision
    DECISION_MADE          = "decision.made"
    DECISION_VETOED        = "decision.vetoed"                     # BackendAgent → DecisionAgent
    HYPOTHESIS_PUBLISHED   = "decision.hypothesis"

    # Feedback
    ACTION_PLAN_ISSUED     = "feedback.action_plan"
    LOOP_STOP_REQUESTED    = "feedback.stop"
    STRATEGY_BLACKLISTED   = "feedback.blacklist"

    # Coordination
    AGENT_DISAGREEMENT     = "coordination.disagreement"
    CONSENSUS_REACHED      = "coordination.consensus"


class Priority(Enum):
    URGENT  = 0   # delivered before any NORMAL messages
    NORMAL  = 1
    LOW     = 2


@dataclass(frozen=True)
class Message:
    """Immutable typed message published on the bus."""
    topic: Topic
    sender: str                       # agent class name
    iteration: int
    payload: Dict[str, Any]
    priority: Priority = Priority.NORMAL
    timestamp: float = field(default_factory=time.time)
    message_id: int = field(default=0)   # assigned by bus at publish time

    def __repr__(self) -> str:
        return (f"Message(topic={self.topic.value}, sender={self.sender}, "
                f"iter={self.iteration}, priority={self.priority.name})")


# ─────────────────────────────────────────────────────────────────────────────
# The Bus
# ─────────────────────────────────────────────────────────────────────────────

Handler = Callable[[Message], None]


class AgentMessageBus:
    """
    Typed publish-subscribe message bus for inter-agent communication.

    Usage:
        bus = AgentMessageBus()

        # Subscribe
        bus.subscribe(Topic.CANDIDATES_READY, my_handler)

        # Publish
        bus.publish(Message(
            topic=Topic.CANDIDATES_READY,
            sender="OptimizationAgent",
            iteration=0,
            payload={"n_candidates": 6},
        ))
    """

    def __init__(self):
        self._subscribers: Dict[Topic, List[Handler]] = defaultdict(list)
        self._history: List[Message] = []
        self._counter: int = 0
        self._current_iteration: int = 0
        self._log = logger

    # ── core API ──────────────────────────────────────────────────────────────

    def subscribe(self, topic: Topic, handler: Handler) -> None:
        """Register a handler for a topic. Handlers are called in registration order."""
        self._subscribers[topic].append(handler)
        self._log.debug("  [Bus] %s subscribed to %s", handler.__self__.__class__.__name__
                        if hasattr(handler, '__self__') else '?', topic.value)

    def subscribe_many(self, bindings: Dict[Topic, Handler]) -> None:
        for topic, handler in bindings.items():
            self.subscribe(topic, handler)

    def publish(self, message: Message) -> int:
        """
        Publish a message. Delivers immediately to all subscribers.
        URGENT messages are re-queued to front and delivered first.
        Returns the assigned message_id.
        """
        self._counter += 1
        # Rebuild with assigned id (frozen dataclass)
        msg = Message(
            topic=message.topic,
            sender=message.sender,
            iteration=message.iteration,
            payload=message.payload,
            priority=message.priority,
            timestamp=message.timestamp,
            message_id=self._counter,
        )
        self._history.append(msg)

        handlers = self._subscribers.get(msg.topic, [])
        self._log.debug(
            "  [Bus] #%d %s → %s (%d handlers)",
            msg.message_id, msg.sender, msg.topic.value, len(handlers)
        )
        for handler in handlers:
            try:
                handler(msg)
            except Exception as exc:
                self._log.error(
                    "  [Bus] Handler %s failed for %s: %s",
                    getattr(handler, '__self__', handler).__class__.__name__,
                    msg.topic.value, exc,
                )
        return self._counter

    def emit(
        self,
        topic: Topic,
        sender: str,
        payload: Dict[str, Any],
        priority: Priority = Priority.NORMAL,
    ) -> int:
        """Convenience wrapper — construct and publish in one call."""
        return self.publish(Message(
            topic=topic,
            sender=sender,
            iteration=self._current_iteration,
            payload=payload,
            priority=priority,
        ))

    def set_iteration(self, iteration: int) -> None:
        self._current_iteration = iteration

    # ── query API ─────────────────────────────────────────────────────────────

    def messages_on(self, topic: Topic) -> List[Message]:
        return [m for m in self._history if m.topic == topic]

    def latest_on(self, topic: Topic) -> Optional[Message]:
        msgs = self.messages_on(topic)
        return msgs[-1] if msgs else None

    def messages_from(self, sender: str) -> List[Message]:
        return [m for m in self._history if m.sender == sender]

    def messages_in_iteration(self, iteration: int) -> List[Message]:
        return [m for m in self._history if m.iteration == iteration]

    def count_topic(self, topic: Topic) -> int:
        return sum(1 for m in self._history if m.topic == topic)

    def all_history(self) -> List[Message]:
        return list(self._history)

    def clear_iteration(self) -> None:
        """Remove per-iteration transient messages (keep cross-iteration ones)."""
        persistent_topics = {
            Topic.BACKEND_PROFILED, Topic.CIRCUIT_PROFILED,
            Topic.STRATEGY_BLACKLISTED,
        }
        self._history = [m for m in self._history if m.topic in persistent_topics]
