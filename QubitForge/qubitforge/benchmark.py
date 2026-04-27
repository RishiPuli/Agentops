# -*- coding: utf-8 -*-
"""
QubitForge Benchmark Suite
===========================
Compares QubitForge against Qiskit Level-1/2/3 transpiler on a
standardized circuit suite. Produces a detailed metric table.

Usage:
    python benchmark.py --backend fake_5q --circuits all
    python benchmark.py --backend ibm_torino --circuits su2,qv,ghz
    python benchmark.py --quick   # fast subset
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional

from qiskit import QuantumCircuit, transpile
from qiskit.circuit.library import (
    EfficientSU2,
    QuantumVolume,
    QFT,
)
from qiskit.transpiler import CouplingMap

# Suppress noisy sub-loggers for cleaner output
logging.getLogger("qiskit").setLevel(logging.WARNING)
logging.getLogger("qubitforge").setLevel(logging.INFO)

logger = logging.getLogger("qubitforge.benchmark")


# ─────────────────────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class BenchmarkEntry:
    circuit_name: str
    n_qubits: int
    original_depth: int
    original_n_gates: int
    original_n_nonlocal: int

    qiskit_l1_depth: int = 0
    qiskit_l1_nonlocal: int = 0
    qiskit_l1_time_s: float = 0.0

    qiskit_l2_depth: int = 0
    qiskit_l2_nonlocal: int = 0
    qiskit_l2_time_s: float = 0.0

    qiskit_l3_depth: int = 0
    qiskit_l3_nonlocal: int = 0
    qiskit_l3_time_s: float = 0.0

    qubitforge_depth: int = 0
    qubitforge_nonlocal: int = 0
    qubitforge_fidelity: float = 0.0
    qubitforge_strategy: str = ""
    qubitforge_iterations: int = 0
    qubitforge_time_s: float = 0.0

    # Computed improvements vs Qiskit L3
    depth_improvement_pct: float = 0.0
    nonlocal_improvement_pct: float = 0.0
    fidelity_vs_baseline_pct: float = 0.0

    meets_depth_target: bool = False       # ≥ 20% reduction
    meets_nonlocal_target: bool = False    # ≥ 25% reduction


@dataclass
class BenchmarkSummary:
    backend_name: str
    n_circuits: int
    entries: List[BenchmarkEntry] = field(default_factory=list)
    mean_depth_improvement: float = 0.0
    mean_nonlocal_improvement: float = 0.0
    circuits_meeting_depth_target: int = 0
    circuits_meeting_nonlocal_target: int = 0
    total_time_s: float = 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Circuit suite
# ─────────────────────────────────────────────────────────────────────────────

def build_circuit_suite(n_qubits_list: List[int]) -> Dict[str, QuantumCircuit]:
    circuits = {}

    for n in n_qubits_list:
        # GHZ
        ghz = QuantumCircuit(n, name=f"ghz_{n}q")
        ghz.h(0)
        for i in range(n - 1):
            ghz.cx(i, i + 1)
        circuits[f"ghz_{n}q"] = ghz

        # EfficientSU2 (representative variational circuit)
        su2 = EfficientSU2(n, entanglement="linear", reps=2).decompose()
        su2.name = f"su2_{n}q"
        circuits[f"su2_{n}q"] = su2

        if n >= 4:
            # QFT (structured entanglement)
            qft = QFT(n).decompose()
            qft.name = f"qft_{n}q"
            circuits[f"qft_{n}q"] = qft

        if n <= 12:
            # Quantum Volume (dense random)
            qv = QuantumVolume(n, depth=min(n, 6), seed=42).decompose()
            qv.name = f"qv_{n}q"
            circuits[f"qv_{n}q"] = qv

    # Adder / arithmetic circuit
    adder = _build_adder(4)
    circuits["adder_4q"] = adder

    return circuits


def _build_adder(n: int) -> QuantumCircuit:
    qc = QuantumCircuit(n, name="adder_4q")
    for i in range(n // 2):
        qc.cx(i, i + n // 2)
    for i in range(n - 1):
        qc.cx(i, i + 1)
    qc.h(0)
    for i in range(n - 1):
        qc.cx(i, i + 1)
    return qc


# ─────────────────────────────────────────────────────────────────────────────
# Benchmarker
# ─────────────────────────────────────────────────────────────────────────────

class QubitForgeBenchmark:

    def __init__(self, backend_name: str = "fake_5q", max_qubits: int = 10):
        self.backend_name = backend_name
        self.max_qubits = max_qubits
        self._coupling_map = None
        self._basis_gates = None

    def run(
        self,
        circuit_filter: Optional[List[str]] = None,
        max_iterations: int = 3,
        quick: bool = False,
    ) -> BenchmarkSummary:
        from qubitforge.orchestrator import QubitForgeOrchestrator
        from qubitforge.agents.backend_intelligence_agent import BackendIntelligenceAgent

        # Get backend profile
        ba = BackendIntelligenceAgent(self.backend_name)
        bp = ba.run()
        self._coupling_map = CouplingMap(bp.coupling_map)
        self._basis_gates = bp.basis_gates

        # Build circuit suite
        n_qubits_list = [4, 5] if quick else [4, 5, 8, 10]
        n_qubits_list = [n for n in n_qubits_list if n <= self.max_qubits]
        all_circuits = build_circuit_suite(n_qubits_list)

        if circuit_filter:
            all_circuits = {k: v for k, v in all_circuits.items()
                            if any(f in k for f in circuit_filter)}

        summary = BenchmarkSummary(
            backend_name=self.backend_name,
            n_circuits=len(all_circuits),
        )

        print(f"\n{'━'*72}")
        print(f"  QubitForge Benchmark  |  Backend: {self.backend_name}")
        print(f"  Circuits: {len(all_circuits)}  |  Max qubits: {self.max_qubits}")
        print(f"{'━'*72}\n")

        t_total_start = time.time()

        for circuit_name, circuit in all_circuits.items():
            print(f"  ▶ {circuit_name} ({circuit.num_qubits}q) ... ", end="", flush=True)
            entry = self._benchmark_one(
                circuit_name, circuit, bp, max_iterations
            )
            summary.entries.append(entry)
            print(
                f"QF depth={entry.qubitforge_depth} "
                f"(vs L3={entry.qiskit_l3_depth}) "
                f"Δdepth={entry.depth_improvement_pct:+.1f}% "
                f"Δnonlocal={entry.nonlocal_improvement_pct:+.1f}%"
            )

        summary.total_time_s = time.time() - t_total_start
        self._compute_summary_stats(summary)
        self._print_summary_table(summary)
        self._save_results(summary)

        return summary

    def _benchmark_one(
        self, name: str, circuit: QuantumCircuit, bp, max_iterations: int
    ) -> BenchmarkEntry:
        from qubitforge.orchestrator import QubitForgeOrchestrator

        entry = BenchmarkEntry(
            circuit_name=name,
            n_qubits=circuit.num_qubits,
            original_depth=circuit.depth(),
            original_n_gates=circuit.size(),
            original_n_nonlocal=circuit.num_nonlocal_gates(),
        )

        # Qiskit baselines
        for level, attr_depth, attr_nl, attr_t in [
            (1, "qiskit_l1_depth", "qiskit_l1_nonlocal", "qiskit_l1_time_s"),
            (2, "qiskit_l2_depth", "qiskit_l2_nonlocal", "qiskit_l2_time_s"),
            (3, "qiskit_l3_depth", "qiskit_l3_nonlocal", "qiskit_l3_time_s"),
        ]:
            try:
                t0 = time.time()
                r = transpile(
                    circuit,
                    coupling_map=self._coupling_map,
                    basis_gates=self._basis_gates,
                    optimization_level=level,
                    seed_transpiler=42,
                )
                setattr(entry, attr_depth, r.depth())
                setattr(entry, attr_nl, r.num_nonlocal_gates())
                setattr(entry, attr_t, round(time.time() - t0, 3))
            except Exception as exc:
                logger.warning("Qiskit L%d failed for %s: %s", level, name, exc)

        # QubitForge
        try:
            forge = QubitForgeOrchestrator(
                backend_name=self.backend_name,
                max_iterations=max_iterations,
                optimization_level=3,
                verbose=False,
                log_dir=f"./qubitforge_logs/benchmark",
            )
            t0 = time.time()
            result = forge.run(circuit)
            entry.qubitforge_depth = result.final_metrics["depth"]
            entry.qubitforge_nonlocal = result.final_metrics["n_nonlocal"]
            entry.qubitforge_fidelity = result.estimated_fidelity
            entry.qubitforge_strategy = result.winning_strategy
            entry.qubitforge_iterations = result.iterations_run
            entry.qubitforge_time_s = round(time.time() - t0, 3)
        except Exception as exc:
            logger.warning("QubitForge failed for %s: %s", name, exc)
            entry.qubitforge_depth = entry.qiskit_l3_depth
            entry.qubitforge_nonlocal = entry.qiskit_l3_nonlocal
            entry.qubitforge_fidelity = 0.0

        # Compute improvements vs Qiskit L3
        l3_depth = entry.qiskit_l3_depth or 1
        l3_nl = entry.qiskit_l3_nonlocal or 1
        entry.depth_improvement_pct = (l3_depth - entry.qubitforge_depth) / l3_depth * 100
        entry.nonlocal_improvement_pct = (l3_nl - entry.qubitforge_nonlocal) / l3_nl * 100
        entry.meets_depth_target = entry.depth_improvement_pct >= 20.0
        entry.meets_nonlocal_target = entry.nonlocal_improvement_pct >= 25.0

        return entry

    def _compute_summary_stats(self, summary: BenchmarkSummary):
        if not summary.entries:
            return
        summary.mean_depth_improvement = sum(
            e.depth_improvement_pct for e in summary.entries
        ) / len(summary.entries)
        summary.mean_nonlocal_improvement = sum(
            e.nonlocal_improvement_pct for e in summary.entries
        ) / len(summary.entries)
        summary.circuits_meeting_depth_target = sum(
            1 for e in summary.entries if e.meets_depth_target
        )
        summary.circuits_meeting_nonlocal_target = sum(
            1 for e in summary.entries if e.meets_nonlocal_target
        )

    def _print_summary_table(self, summary: BenchmarkSummary):
        print(f"\n{'━'*90}")
        print(f"  BENCHMARK RESULTS  |  Backend: {summary.backend_name}")
        print(f"{'━'*90}")
        hdr = f"  {'Circuit':<18} {'Orig':>5} {'L1':>5} {'L2':>5} {'L3':>5} {'QF':>5} {'Δ depth':>9} {'Δ nonlocal':>12} {'Fidelity':>10} {'✓':>4}"
        print(hdr)
        print(f"  {'─'*86}")
        for e in summary.entries:
            check = "✅" if e.meets_depth_target else "  "
            print(
                f"  {e.circuit_name:<18} {e.original_depth:>5} "
                f"{e.qiskit_l1_depth:>5} {e.qiskit_l2_depth:>5} {e.qiskit_l3_depth:>5} "
                f"{e.qubitforge_depth:>5} "
                f"{e.depth_improvement_pct:>+8.1f}% "
                f"{e.nonlocal_improvement_pct:>+11.1f}% "
                f"{e.qubitforge_fidelity:>10.4f} "
                f"{check:>4}"
            )
        print(f"  {'─'*86}")
        print(f"  {'MEAN':<18} {'':>5} {'':>5} {'':>5} {'':>5} {'':>5} "
              f"{summary.mean_depth_improvement:>+8.1f}% "
              f"{summary.mean_nonlocal_improvement:>+11.1f}%")
        print(f"\n  Circuits meeting ≥20% depth target   : "
              f"{summary.circuits_meeting_depth_target}/{summary.n_circuits}")
        print(f"  Circuits meeting ≥25% nonlocal target: "
              f"{summary.circuits_meeting_nonlocal_target}/{summary.n_circuits}")
        print(f"  Total benchmark time: {summary.total_time_s:.1f}s")
        print(f"{'━'*90}\n")

    def _save_results(self, summary: BenchmarkSummary):
        out_dir = Path("./qubitforge_logs/benchmark")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"benchmark_{self.backend_name}.json"
        data = {
            "backend": summary.backend_name,
            "mean_depth_improvement_pct": round(summary.mean_depth_improvement, 2),
            "mean_nonlocal_improvement_pct": round(summary.mean_nonlocal_improvement, 2),
            "n_circuits": summary.n_circuits,
            "circuits_meeting_depth_target": summary.circuits_meeting_depth_target,
            "circuits_meeting_nonlocal_target": summary.circuits_meeting_nonlocal_target,
            "total_time_s": round(summary.total_time_s, 2),
            "entries": [asdict(e) for e in summary.entries],
        }
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        print(f"  Results saved to: {out_file}\n")


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="QubitForge Benchmark Suite")
    parser.add_argument("--backend", default="fake_5q",
                        choices=["fake_5q", "ibm_torino", "ibm_brisbane"],
                        help="Target backend")
    parser.add_argument("--circuits", default="all",
                        help="Comma-separated circuit filters (e.g. 'su2,ghz') or 'all'")
    parser.add_argument("--max-qubits", type=int, default=10,
                        help="Max qubit count per circuit")
    parser.add_argument("--max-iterations", type=int, default=3,
                        help="Max QubitForge iterations per circuit")
    parser.add_argument("--quick", action="store_true",
                        help="Run a small subset for fast testing")
    args = parser.parse_args()

    circuit_filter = None if args.circuits == "all" else args.circuits.split(",")

    bench = QubitForgeBenchmark(backend_name=args.backend, max_qubits=args.max_qubits)
    bench.run(
        circuit_filter=circuit_filter,
        max_iterations=args.max_iterations,
        quick=args.quick,
    )


if __name__ == "__main__":
    main()
