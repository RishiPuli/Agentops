import sys
sys.path.insert(0, '.')
import warnings; warnings.filterwarnings('ignore')

from qiskit import QuantumCircuit
from qiskit.circuit.library import EfficientSU2, QFT
from qiskit.circuit.random import random_circuit
from qubitforge import QubitForgeOrchestrator

def build(key):
    if key == 'ghz4':
        qc = QuantumCircuit(4, 4, name='GHZ'); qc.h(0)
        for i in range(3): qc.cx(i, i+1)
        qc.measure_all(); return qc
    if key == 'qft4':
        return QFT(4).decompose()
    if key == 'su2_adv':
        return EfficientSU2(5, reps=3, entanglement='full').decompose()
    if key == 'random5':
        return random_circuit(5, depth=6, max_operands=2, seed=42)
    if key == 'su2_5q':
        return EfficientSU2(5, reps=2, entanglement='linear').decompose()

tests = [
    ('Bell (2q)', 'bell_inline'),
    ('GHZ4 (4q)', 'ghz4'),
    ('QFT4 (4q)', 'qft4'),
    ('EfficientSU2 High (5q)', 'su2_adv'),
    ('Random Circuit (5q)', 'random5'),
]

passed = 0
for name, key in tests:
    try:
        if key == 'bell_inline':
            qc = QuantumCircuit(2, 2, name='Bell'); qc.h(0); qc.cx(0, 1); qc.measure_all()
        else:
            qc = build(key)
        forge = QubitForgeOrchestrator(backend_name='fake_5q', max_iterations=2, verbose=False)
        r = forge.run(qc)
        d = r.final_metrics.get('depth', '?')
        nl = r.final_metrics.get('n_nonlocal', '?')
        bl_d = r.baseline_metrics.get('depth', '?')
        is_win = r.explainability.is_improvement if r.explainability else False
        status = 'WIN' if is_win else 'MATCH'
        print(f"[PASS][{status}] {name}: strategy={r.winning_strategy} depth={bl_d}->{d} nl={nl} fid={r.estimated_fidelity:.4f}")
        passed += 1
    except Exception as e:
        import traceback
        print(f"[FAIL] {name}: {e}")
        traceback.print_exc()

print(f"\n=== {passed}/{len(tests)} tests passed ===")
