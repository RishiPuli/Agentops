# -*- coding: utf-8 -*-
"""
QubitForge Core: Persistent Cross-Run Agent Memory
===================================================
Stores circuit-strategy performance across runs in a JSON file.
Agents use this to recall what worked for similar circuits.

Circuit fingerprinting:
  (n_qubits, complexity_class, entanglement_density_bucket) → hashkey
  e.g. "5q_moderate_high_ent" → best strategy = "layout_search" with depth=-12%
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger("qubitforge.run_memory")


@dataclass
class RunRecord:
    """Record of a single QubitForge run."""
    fingerprint: str            # circuit feature key
    backend_name: str
    best_strategy: str
    depth_before: int
    depth_after: int
    nonlocal_before: int
    nonlocal_after: int
    fidelity_before: float
    fidelity_after: float
    depth_reduction_pct: float
    iterations: int
    timestamp: float = field(default_factory=time.time)

    @property
    def improved(self) -> bool:
        return self.depth_after < self.depth_before or self.nonlocal_after < self.nonlocal_before


class PersistentRunMemory:
    """
    Lightweight JSON-backed cross-run memory.

    Usage:
        mem = PersistentRunMemory()
        rec = mem.find_similar("5q_moderate_mid_ent", "fake_5q")
        if rec:
            print(f"Previous similar circuit: best={rec.best_strategy}")
        mem.record(RunRecord(...))
    """

    def __init__(self, path: str = "./qubitforge_logs/run_memory.json"):
        self._path = Path(path)
        self._records: List[RunRecord] = self._load()

    def find_similar(
        self,
        fingerprint: str,
        backend_name: str,
        max_results: int = 3,
    ) -> List[RunRecord]:
        """Return the most recent records for this circuit fingerprint + backend."""
        matches = [
            r for r in self._records
            if r.fingerprint == fingerprint and r.backend_name == backend_name
        ]
        return sorted(matches, key=lambda r: r.timestamp, reverse=True)[:max_results]

    def best_strategy_for(self, fingerprint: str, backend_name: str) -> Optional[str]:
        """Return the strategy with best mean depth reduction for this profile."""
        matches = self.find_similar(fingerprint, backend_name, max_results=10)
        if not matches:
            return None
        strategy_scores: Dict[str, List[float]] = {}
        for r in matches:
            strategy_scores.setdefault(r.best_strategy, []).append(r.depth_reduction_pct)
        return max(strategy_scores, key=lambda s: sum(strategy_scores[s]) / len(strategy_scores[s]))

    def record(self, rec: RunRecord) -> None:
        """Append a new run record and persist to disk."""
        self._records.append(rec)
        self._save()
        logger.info("[RunMemory] Recorded run: fingerprint=%s strategy=%s depth_delta=%.1f%%",
                    rec.fingerprint, rec.best_strategy, rec.depth_reduction_pct)

    def summary_for(self, fingerprint: str, backend_name: str) -> str:
        """Human-readable recall summary for the explainability report."""
        matches = self.find_similar(fingerprint, backend_name)
        if not matches:
            return "No previous runs found for this circuit profile."
        best = matches[0]
        return (
            f"Previous similar circuit (fingerprint={fingerprint}): "
            f"best strategy was '{best.best_strategy}' achieving "
            f"{best.depth_reduction_pct:+.1f}% depth reduction. "
            f"Reusing as bias for this run."
        )

    # ── persistence ───────────────────────────────────────────────────────────

    def _load(self) -> List[RunRecord]:
        if not self._path.exists():
            return []
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return [RunRecord(**r) for r in data]
        except Exception as exc:
            logger.warning("[RunMemory] Failed to load: %s", exc)
            return []

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._path.write_text(
                json.dumps([asdict(r) for r in self._records[-200:]], indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("[RunMemory] Failed to save: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Fingerprinting
# ─────────────────────────────────────────────────────────────────────────────

def circuit_fingerprint(n_qubits: int, complexity_class: str, entanglement_density: float) -> str:
    """Produce a human-readable fingerprint for a circuit profile."""
    ent_bucket = (
        "low_ent" if entanglement_density < 0.25 else
        "mid_ent" if entanglement_density < 0.55 else
        "high_ent"
    )
    return f"{n_qubits}q_{complexity_class}_{ent_bucket}"
