# -*- coding: utf-8 -*-
"""QubitForge — Streamlit Interface (Light Theme)"""
import sys, io, traceback
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))

# Optional: silence Qiskit deprecation warning on Python 3.9
import warnings; warnings.filterwarnings("ignore", category=DeprecationWarning)

import streamlit as st

st.set_page_config(page_title="QubitForge · Quantum Optimizer", page_icon="⚛️", layout="wide")

st.markdown("""
<style>
body, .stApp { background: #F8FAFC !important; color: #1E293B !important; }
section[data-testid="stSidebar"] { background: #EEF2FF !important; }
.qf-header { background: linear-gradient(135deg,#4F46E5,#7C3AED);
  padding:20px 24px; border-radius:12px; color:#fff; margin-bottom:20px; }
.qf-header h1 { margin:0; font-size:1.8rem; }
.qf-header p  { margin:4px 0 0; opacity:.85; font-size:.9rem; }
.qf-card { background:#fff; border:1px solid #E2E8F0; border-radius:10px;
  padding:18px; margin:10px 0; }
.qf-section { font-size:.95rem; font-weight:700; color:#4F46E5;
  border-bottom:2px solid #4F46E5; padding-bottom:4px; margin:18px 0 10px; }
.agent-row { background:#F8FAFC; border-left:4px solid #4F46E5;
  padding:10px 14px; margin:6px 0; border-radius:0 8px 8px 0; }
.badge-green { background:#D1FAE5; color:#065F46; padding:2px 8px;
  border-radius:12px; font-size:.8rem; font-weight:600; }
.badge-red { background:#FEE2E2; color:#991B1B; padding:2px 8px;
  border-radius:12px; font-size:.8rem; font-weight:600; }
.badge-blue { background:#EEF2FF; color:#3730A3; padding:2px 8px;
  border-radius:12px; font-size:.8rem; font-weight:600; }
.conflict-box { background:#FFF7ED; border:1px solid #FED7AA;
  border-radius:8px; padding:12px; margin:6px 0; }
.resolution-box { background:#F0FDF4; border:1px solid #BBF7D0;
  border-radius:8px; padding:12px; margin:6px 0; }
</style>
""", unsafe_allow_html=True)

SAMPLES = {
    "Bell State (2q)": "bell",
    "GHZ State (4q)": "ghz4",
    "QFT (4q)": "qft4",
    "EfficientSU2 (5q, reps=2)": "su2_5q",
    "EfficientSU2 High-Entangle (5q, reps=3)": "su2_adv",
    "Random Circuit (5q)": "random5",
}
BACKENDS = ["fake_5q", "fake_7q", "fake_16q"]

SAMPLE_HINTS = {
    "bell": "Simple 2-qubit entanglement — fast baseline test",
    "ghz4": "4-qubit cat state — moderate entanglement",
    "qft4": "Quantum Fourier Transform — structured, deep circuit",
    "su2_5q": "Variational circuit — standard optimization target",
    "su2_adv": "⚔️ Adversarial: full entanglement, max depth",
    "random5": "⚔️ Adversarial: chaotic topology, stress test",
}


def build_circuit(sample, qasm_str):
    from qiskit import QuantumCircuit
    from qiskit.circuit.library import EfficientSU2, QFT
    from qiskit.circuit.random import random_circuit
    if sample == "su2_5q":
        qc = EfficientSU2(5, reps=2, entanglement="linear").decompose()
        qc.name = "EfficientSU2(reps=2)"; return qc
    if sample == "su2_adv":
        qc = EfficientSU2(5, reps=3, entanglement="full").decompose()
        qc.name = "EfficientSU2_HE"; return qc
    if sample == "random5":
        qc = random_circuit(5, depth=6, max_operands=2, seed=42)
        qc.name = "RandomCircuit"; return qc
    if sample == "qft4":
        qc = QFT(4).decompose(); qc.name = "QFT_4q"; return qc
    if sample == "ghz4":
        qc = QuantumCircuit(4, 4, name="GHZ_4q"); qc.h(0)
        for i in range(3): qc.cx(i, i+1)
        qc.measure_all(); return qc
    if sample == "bell":
        qc = QuantumCircuit(2, 2, name="Bell")
        qc.h(0); qc.cx(0, 1); qc.measure_all(); return qc
    if qasm_str:
        return QuantumCircuit.from_qasm_str(qasm_str)
    raise ValueError("No circuit provided")


def circuit_to_image(qc):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        qc2 = qc.assign_parameters({p: 0.0 for p in qc.parameters}) if qc.parameters else qc
        fig = qc2.draw("mpl", style={"backgroundcolor": "#FFFFFF"}, fold=20)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=80, bbox_inches="tight", facecolor="#FFFFFF")
        plt.close(fig); buf.seek(0); return buf.read()
    except Exception:
        return None


def run_forge(qc, backend, max_iter):
    from qubitforge import QubitForgeOrchestrator
    forge = QubitForgeOrchestrator(backend_name=backend, max_iterations=max_iter, verbose=False)
    return forge.run(qc)


# ── Sidebar ────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("## ⚛️ QubitForge")
    st.caption("Research-Grade Quantum Circuit Optimizer · v4")
    st.divider()

    mode = st.radio("Input Mode", ["Sample Circuit", "Custom QASM"], horizontal=True)

    if mode == "Sample Circuit":
        sname = st.selectbox("Circuit", list(SAMPLES.keys()), index=3)
        sample_key = SAMPLES[sname]
        qasm_input = None
        st.info(SAMPLE_HINTS.get(sample_key, ""))
    else:
        sample_key = None
        qasm_input = st.text_area(
            "Paste QASM Code",
            placeholder='OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[2]; creg c[2];\nh q[0]; cx q[0],q[1];\nmeasure q -> c;',
            height=180
        )

    st.divider()
    backend = st.selectbox("🖥️ Backend", BACKENDS)
    max_iter = st.slider("🔄 Max Iterations", 1, 4, 3,
                         help="More iterations = deeper search. 3 is recommended.")
    st.divider()

    run_btn = st.button("⚡ Optimize Circuit", type="primary", use_container_width=True)
    if st.button("↩ Reset", use_container_width=True):
        for k in ["result", "error", "qc_orig"]:
            st.session_state.pop(k, None)
        st.rerun()

# ── Header ──────────────────────────────────────────────────────────────────────
st.markdown("""
<div class="qf-header">
  <h1>⚛️ QubitForge</h1>
  <p>Research-Grade Quantum Circuit Optimizer &nbsp;·&nbsp; 7-Agent Autonomous System &nbsp;·&nbsp; v4</p>
</div>
""", unsafe_allow_html=True)

# ── Run ─────────────────────────────────────────────────────────────────────────
if run_btn:
    st.session_state.pop("result", None)
    st.session_state.pop("error", None)
    with st.spinner("⚡ Multi-agent optimization running…"):
        try:
            qc = build_circuit(sample_key, qasm_input)
            st.session_state["qc_orig"] = qc
            result = run_forge(qc, backend, max_iter)
            st.session_state["result"] = result
        except Exception:
            st.session_state["error"] = traceback.format_exc()

# ── Error State ─────────────────────────────────────────────────────────────────
if "error" in st.session_state:
    st.error("❌ Optimization failed")
    st.code(st.session_state["error"], language="python")

# ── Results ──────────────────────────────────────────────────────────────────────
elif "result" in st.session_state:
    r = st.session_state["result"]
    qc_orig = st.session_state.get("qc_orig")
    bl = r.baseline_metrics or {}
    fm = r.final_metrics or {}
    expl = r.explainability
    hc = r.health_check

    # ── Win Banner
    is_win = expl.is_improvement if expl else False
    if is_win:
        st.success(f"✅ QubitForge beat Qiskit L3 baseline! Strategy: **{r.winning_strategy}** · {r.iterations_run} iteration(s)")
    else:
        st.warning(f"⚠️ Baseline matched (circuit near-optimal). Strategy: **{r.winning_strategy}** · {r.iterations_run} iteration(s)")

    # ── Key Metrics
    st.markdown('<div class="qf-section">📊 Results: Before vs After Qiskit L3 Baseline</div>', unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    bd = bl.get("depth", 0); fd = fm.get("depth", 0)
    bnl = bl.get("n_nonlocal", 0); fnl = fm.get("n_nonlocal", 0)
    bfid = bl.get("fidelity", 0.0); ffid = fm.get("estimated_fidelity", 0.0)

    c1.metric("Circuit Depth", fd, f"{fd - bd:+d} (baseline {bd})",
              delta_color="inverse" if fd <= bd else "normal")
    c2.metric("Non-Local Gates", fnl, f"{fnl - bnl:+d} (baseline {bnl})",
              delta_color="inverse" if fnl <= bnl else "normal")
    c3.metric("Fidelity", f"{ffid:.4f}", f"{ffid - bfid:+.4f} vs {bfid:.4f}")
    c4.metric("Bus Messages", r.bus_message_count, f"{r.conflicts_detected} conflict(s)")

    # ── Validation Scorecard
    st.markdown('<div class="qf-section">✅ Final Validation</div>', unsafe_allow_html=True)
    v1, v2, v3 = st.columns(3)
    beat_depth = fd < bd; beat_nl = fnl < bnl; beat_fid = ffid > bfid
    v1.markdown(f"{'✅' if beat_depth else '⚠️'} **Beat Depth**<br>{bd} → {fd}", unsafe_allow_html=True)
    v2.markdown(f"{'✅' if beat_nl else '⚠️'} **Beat Non-Local**<br>{bnl} → {fnl}", unsafe_allow_html=True)
    v3.markdown(f"{'✅' if beat_fid else '⚠️'} **Beat Fidelity**<br>{bfid:.4f} → {ffid:.4f}", unsafe_allow_html=True)
    if hc:
        st.markdown(f"🩺 **Health Check:** `{hc.verdict}`")

    # ── Explainability
    if expl:
        with st.expander("🧠 Explainability Report", expanded=True):
            col_a, col_b = st.columns(2)
            with col_a:
                st.markdown(f"**🔄 What Changed**\n\n{expl.what_changed}")
                if expl.why_improved:
                    st.markdown(f"**💡 Why It Improved**\n\n{expl.why_improved}")
                if expl.failure_explanation:
                    st.warning(f"**No Improvement:** {expl.failure_explanation}")
            with col_b:
                st.markdown(f"**🏆 Main Contributor**\n\n{expl.main_contributor}")
                st.markdown(f"**⚖️ Trade-offs**\n\n{expl.trade_offs}")
            if expl.agent_conflict_summary:
                st.markdown(f"**⚡ Conflict Summary:** {expl.agent_conflict_summary}")
            if expl.impact_statement:
                st.info(f"**Impact:** {expl.impact_statement}")

    # ── Agent Influence Ranking
    if r.agent_reasoning:
        with st.expander("🏆 Agent Influence Ranking", expanded=False):
            st.caption("Ranked by confidence · which agent drove the final decision most")
            medals = ["🥇", "🥈", "🥉"]
            sorted_agents = sorted(r.agent_reasoning.items(), key=lambda x: -x[1].confidence)
            for i, (ag, reas) in enumerate(sorted_agents):
                medal = medals[i] if i < 3 else f"#{i+1}"
                pct = reas.confidence * 100
                st.markdown(
                    f"<div class='agent-row'><b>{medal} {ag}</b> &nbsp;"
                    f"<span class='badge-blue'>{pct:.1f}%</span><br>"
                    f"<small style='color:#475569'>{reas.result_summary[:250]}</small>"
                    f"</div>",
                    unsafe_allow_html=True
                )
                st.progress(reas.confidence)

    # ── Strategy Evolution
    iters = r.report.get("iteration_history", [])
    if iters:
        with st.expander("🔄 Strategy Evolution per Iteration", expanded=False):
            FOCUS = ["depth-focused (find shallowest)", "noise-aware (maximize fidelity)", "hybrid compromise (Pareto balance)"]
            for i, it in enumerate(iters):
                focus = FOCUS[min(i, 2)]
                winner = it.get("best_strategy", "?")
                depth = it.get("best_depth", 0)
                nl = it.get("best_nonlocal", 0)
                fid = it.get("best_fidelity", 0.0)
                conf = it.get("confidence", 0.0)
                feedback = it.get("feedback_reason", "")
                st.markdown(
                    f"**Iter {i+1}** · Focus: `{focus}` · Winner: `{winner}`  \n"
                    f"depth={depth} · non-local={nl} · fidelity={fid:.4f} · confidence={conf:.1%}"
                )
                if feedback:
                    st.caption(f"↩ Feedback: {feedback}")

    # ── Conflict Trace
    with st.expander("⚡ Agent Conflict Trace", expanded=False):
        if r.conflict_log:
            st.caption(f"{r.conflicts_detected} conflict(s) detected — agents disagreed and resolved via Pareto trade-off")
            for i, (c, res) in enumerate(zip(r.conflict_log, r.resolution_log)):
                st.markdown(f"<div class='conflict-box'><b>⚡ Conflict #{i+1}</b><br>{c[:300]}</div>", unsafe_allow_html=True)
                st.markdown(f"<div class='resolution-box'><b>✅ Resolved:</b> {res[:300]}</div>", unsafe_allow_html=True)
        else:
            st.success("No agent conflicts detected. All agents converged on winner without disagreement.")

    # ── Hardware Reasoning
    with st.expander("🖥️ Hardware-Aware Reasoning", expanded=False):
        hw1, hw2 = st.columns(2)
        hw1.markdown(f"**Backend:** `{backend}`")
        hw1.markdown("**Noise Model:** thermal_relaxation (T1/T2) + depolarizing on CX")
        hw2.markdown("**Post-Route Passes:** CommutativeCancellation + Optimize1qGatesDecomposition + InverseCancellation")
        if r.weight_rationale:
            st.markdown(f"**Weight Rationale:** {r.weight_rationale}")

    # ── Circuit Images
    with st.expander("🔬 Circuit Visualization", expanded=False):
        img_cols = st.columns(2)
        with img_cols[0]:
            st.markdown("**Original Circuit**")
            if qc_orig:
                img = circuit_to_image(qc_orig)
                if img:
                    st.image(img, use_container_width=True)
                else:
                    st.caption("Circuit diagram unavailable")
        with img_cols[1]:
            st.markdown("**Optimized Circuit**")
            oimg = circuit_to_image(r.optimized_circuit)
            if oimg:
                st.image(oimg, use_container_width=True)
            else:
                st.caption("Circuit diagram unavailable")

    # ── AgentOps Log
    with st.expander("📋 Raw Agent Reasoning Log", expanded=False):
        if r.agent_reasoning:
            for ag, reas in r.agent_reasoning.items():
                st.markdown(f"**{ag}** — confidence: {reas.confidence:.2f}")
                st.markdown(f"> {reas.result_summary[:300]}")
                if reas.caveats:
                    st.caption("Caveats: " + " · ".join(reas.caveats[:3]))

# ── Idle State ──────────────────────────────────────────────────────────────────
else:
    col_info, col_feat = st.columns([1, 1])
    with col_info:
        st.markdown('<div class="qf-section">🚀 Getting Started</div>', unsafe_allow_html=True)
        st.markdown("""
1. **Select** a quantum circuit from the sidebar (or paste QASM)
2. **Choose** a fake backend (5q / 7q / 16q)
3. **Set** Max Iterations (3 recommended)
4. **Click** ⚡ Optimize Circuit

The 7-agent system will run, compete, conflict-resolve, and return the
hardware-optimal circuit with full explainability.
        """)
    with col_feat:
        st.markdown('<div class="qf-section">🧠 System Features</div>', unsafe_allow_html=True)
        features = [
            ("⚡", "7 Autonomous Agents", "CircuitAnalysis, BackendIntel, Optimization, NoiseSimulation, Decision, Feedback, AgentOps"),
            ("🎯", "Bayesian Strategy Selection", "Thompson sampling across 8+ transpilation strategies"),
            ("🌡️", "Thermal Noise Model", "T1/T2 relaxation + depolarizing on CX gates"),
            ("🔧", "Post-Route Optimization", "CommutativeCancellation + Optimize1qGates + InverseCancellation"),
            ("⚡", "Agent Conflict Resolution", "OptimizationAgent vs NoiseAgent tension → Pareto trade-off"),
            ("🔄", "Strategy Evolution", "Depth-focused → noise-aware → hybrid across iterations"),
            ("💾", "Cross-Run Memory", "Fingerprint-based strategy recall across experiments"),
        ]
        for icon, title, desc in features:
            st.markdown(f"**{icon} {title}**  \n{desc}")

st.divider()
st.caption("QubitForge v4 · 7-Agent Autonomous Quantum Circuit Optimizer · Thermal Noise · Post-Route Optimization")
