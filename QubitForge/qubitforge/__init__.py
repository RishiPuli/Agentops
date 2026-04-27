# -*- coding: utf-8 -*-
"""
QubitForge: Autonomous Quantum Circuit Optimization Agent

True multi-agent system built on a typed message bus.
Agents communicate via publish/subscribe — not via the orchestrator.
"""
from .orchestrator import QubitForgeOrchestrator, QubitForgeResult
from .core.message_bus import AgentMessageBus, Topic, Priority
from .version import __version__

__all__ = [
    "QubitForgeOrchestrator",
    "QubitForgeResult",
    "AgentMessageBus",
    "Topic",
    "Priority",
    "__version__",
]
