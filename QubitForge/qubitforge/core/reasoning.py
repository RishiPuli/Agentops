# -*- coding: utf-8 -*-
"""
QubitForge Core: Shared Reasoning Structures
=============================================
Typed dataclasses for inter-agent reasoning, conflict detection,
trade-off resolution, and explainability.

These are the "language" agents use to reason about each other's outputs,
not just pass data.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


# ─────────────────────────────────────────────────────────────────────────────
# Per-Agent Reasoning (Self-Critique)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class AgentReasoning:
    """
    Structured self-critique output from any agent.
    Every major agent action must produce one of these.
    """
    agent: str
    result_summary: str
    confidence: float             # [0, 1]
    reasoning: str                # why this output is reliable (or not)
    evidence: Dict[str, Any]      # supporting numeric data
    caveats: List[str] = field(default_factory=list)   # known weaknesses
    iteration: int = 0


# ─────────────────────────────────────────────────────────────────────────────
# Optimization Agent Justification
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class StrategyJustification:
    """Why the OptimizationAgent considers this candidate worth submitting."""
    strategy: str
    claim: str                           # e.g. "Reduced depth by 20% via commutation cancellation"
    depth_delta_pct: float               # relative to baseline: negative = improvement
    nonlocal_delta_pct: float
    gates_delta_pct: float
    confidence: float
    reasoning: str
    vs_baseline: Dict[str, Any] = field(default_factory=dict)


# ─────────────────────────────────────────────────────────────────────────────
# Noise Agent Critique
# ─────────────────────────────────────────────────────────────────────────────

TRADE_OFF_TYPES = {
    "pure_improvement":       "All metrics improved — accept unconditionally.",
    "depth_vs_fidelity":      "Depth reduced but error probability increased.",
    "gates_vs_fidelity":      "Gate count reduced but fidelity marginally worse.",
    "fidelity_vs_depth":      "Fidelity improved despite depth increase — net positive.",
    "regression":             "All metrics worsened — reject.",
    "neutral":                "No meaningful change detected.",
}

@dataclass
class NoiseCritique:
    """
    Noise agent's critique of a single candidate.
    Captures the specific trade-off observed.
    """
    strategy: str
    trade_off_type: str                  # key from TRADE_OFF_TYPES
    critique: str                        # full human-readable sentence
    depth_delta_pct: float
    fidelity_delta_pct: float            # positive = improvement
    err_acc_delta_pct: float
    recommendation: str                  # "accept" | "borderline" | "reject"
    confidence: float
    simulation_method: str


# ─────────────────────────────────────────────────────────────────────────────
# Conflict Between Optimization and Noise Agents
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class AgentConflict:
    """A detected disagreement between what the OptimizationAgent claims and
    what the NoiseSimulationAgent measured."""
    strategy: str
    optimization_claim: str              # "Reduced depth by 20%"
    noise_critique: str                  # "But fidelity dropped 8%"
    conflict_type: str                   # "depth_fidelity_tradeoff" | "no_conflict" | etc.
    conflict_severity: float             # [0, 1] — how serious is the disagreement?


@dataclass
class TradeOffResolution:
    """DecisionAgent's resolution of a conflict."""
    strategy: str
    conflict: AgentConflict
    resolution: str                      # "Accepting depth increase due to net fidelity gain"
    adaptive_weights_used: Dict[str, float]
    decision_rationale: str
    confidence: float
    verdict: str                         # "accepted" | "borderline_accepted" | "rejected"


# ─────────────────────────────────────────────────────────────────────────────
# Explainability Report (Final Output)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ExplainabilityReport:
    """
    Human-readable, judge-ready explanation of what happened and why.
    Attached to every QubitForgeResult.
    """
    what_changed: str              # "Depth reduced from 53 to 47; SWAP count dropped by 2"
    why_improved: str              # "Qubits mapped to hardware's highest-T1 pair..."
    main_contributor: str          # "OptimizationAgent (layout_search) + BackendAgent"
    trade_offs: str                # "Gate count slightly increased (+3) to achieve depth reduction"
    agent_conflict_summary: str    # "Noise agent challenged winner; resolved by fidelity gain"
    adaptive_weight_rationale: str # "Backend noisy → fidelity weight boosted to 0.50"
    failure_explanation: str       # "No improvement because..." (empty if improved)
    impact_statement: str          # quantum physics rationale
    confidence_breakdown: Dict[str, float]   # per-agent confidence scores
    is_improvement: bool


# ─────────────────────────────────────────────────────────────────────────────
# Health Check
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class HealthCheckResult:
    passed: bool
    checks_run: int
    checks_passed: int
    failures: List[str]
    warnings: List[str]
    verdict: str   # "VALID OUTPUT" | "INVALID OUTPUT DETECTED: ..."


# ─────────────────────────────────────────────────────────────────────────────
# Adaptive Weight Calculator
# ─────────────────────────────────────────────────────────────────────────────

def compute_adaptive_weights(
    mean_cx_error: float,
    n_qubits: int,
    circuit_depth: int,
    entanglement_density: float,
) -> Tuple[Dict[str, float], str]:
    """
    Compute objective weights based on backend noise level and circuit structure.

    Rules:
    - Backend noisy (cx > 1%)  → prioritize fidelity
    - Circuit deep (> 30)      → prioritize depth reduction
    - High entanglement (> 0.5) → prioritize nonlocal gate reduction
    - Otherwise                → balanced defaults
    Returns (weights_dict, rationale_string).
    """
    noisy  = mean_cx_error > 0.01
    deep   = circuit_depth > 30
    hi_ent = entanglement_density > 0.50

    if noisy and deep:
        w = {"fidelity": 0.45, "depth": 0.30, "n_nonlocal": 0.15, "n_gates": 0.05, "err_acc": 0.05}
        rationale = (
            f"Backend is noisy (cx_err={mean_cx_error:.4f} > 1%) AND circuit is deep "
            f"(depth={circuit_depth} > 30). Balancing fidelity preservation with depth reduction."
        )
    elif noisy and hi_ent:
        w = {"fidelity": 0.50, "depth": 0.15, "n_nonlocal": 0.25, "n_gates": 0.05, "err_acc": 0.05}
        rationale = (
            f"Backend is noisy AND circuit has high entanglement density ({entanglement_density:.2f}). "
            "Prioritizing fidelity and SWAP reduction."
        )
    elif noisy:
        w = {"fidelity": 0.55, "depth": 0.15, "n_nonlocal": 0.20, "n_gates": 0.05, "err_acc": 0.05}
        rationale = (
            f"Backend is noisy (cx_err={mean_cx_error:.4f}). "
            "Fidelity is the dominant objective."
        )
    elif deep:
        w = {"fidelity": 0.20, "depth": 0.45, "n_nonlocal": 0.25, "n_gates": 0.05, "err_acc": 0.05}
        rationale = (
            f"Circuit is deep (depth={circuit_depth}). "
            "Depth reduction is the dominant objective to reduce decoherence window."
        )
    elif hi_ent:
        w = {"fidelity": 0.30, "depth": 0.20, "n_nonlocal": 0.40, "n_gates": 0.05, "err_acc": 0.05}
        rationale = (
            f"High entanglement density ({entanglement_density:.2f}). "
            "Prioritizing non-local gate reduction."
        )
    else:
        w = {"fidelity": 0.35, "depth": 0.25, "n_nonlocal": 0.25, "n_gates": 0.10, "err_acc": 0.05}
        rationale = (
            "Low-noise backend with shallow, low-entanglement circuit. "
            "Using balanced objective weights."
        )
    return w, rationale
