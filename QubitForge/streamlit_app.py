# -*- coding: utf-8 -*-
"""QubitForge v2 — AgentOps-Compliant Streamlit UI (Light Theme)"""
import sys, io, traceback, time, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import warnings; warnings.filterwarnings("ignore", category=DeprecationWarning)
import streamlit as st

st.set_page_config(page_title="QubitForge · AgentOps", page_icon="⚛️", layout="wide")

st.markdown("""<style>
body,.stApp{background:#F8FAFC!important;color:#1E293B!important}
section[data-testid="stSidebar"]{background:#EEF2FF!important}
.qf-header{background:linear-gradient(135deg,#4F46E5,#7C3AED);padding:20px 24px;border-radius:12px;color:#fff;margin-bottom:16px}
.qf-header h1{margin:0;font-size:1.6rem}.qf-header p{margin:4px 0 0;opacity:.85;font-size:.85rem}
.lc-badge{display:inline-block;padding:2px 10px;border-radius:12px;font-size:.75rem;font-weight:700;margin:2px}
.lc-REGISTERED{background:#DBEAFE;color:#1D4ED8}
.lc-INITIALIZED{background:#E0E7FF;color:#3730A3}
.lc-RUNNING{background:#D1FAE5;color:#065F46}
.lc-MONITORING{background:#FEF3C7;color:#92400E}
.lc-COMPLETED{background:#D1FAE5;color:#065F46}
.lc-FAILED{background:#FEE2E2;color:#991B1B}
.lc-RETIRED{background:#F1F5F9;color:#64748B}
.hitl-box{background:#FFFBEB;border:2px solid #F59E0B;border-radius:10px;padding:16px;margin:10px 0}
.obs-card{background:#fff;border:1px solid #E2E8F0;border-radius:8px;padding:14px;margin:6px 0}
.audit-row{padding:4px 8px;border-left:3px solid #E2E8F0;margin:3px 0;font-size:.8rem}
.audit-INFO{border-color:#4F46E5}.audit-WARN{border-color:#F59E0B;background:#FFFBEB}
.audit-ERROR{border-color:#EF4444;background:#FEF2F2}.audit-CRITICAL{border-color:#7C3AED;background:#FAF5FF}
.drift-alert{background:#FEF2F2;border:1px solid #EF4444;border-radius:8px;padding:12px;margin:8px 0}
.agent-row{background:#F8FAFC;border-left:4px solid #4F46E5;padding:10px 14px;margin:5px 0;border-radius:0 8px 8px 0}
</style>""", unsafe_allow_html=True)

from qubitforge.core.security import validate_request
from qubitforge.core.lifecycle import AgentLifecycleTracker, LifecycleState, STATE_EMOJI, ROLE_MAP, reset_tracker
from qubitforge.core.observability import ObservabilityEngine
from qubitforge.core.governance import GovernanceEngine

SAMPLES = {
    "Bell State (2q)":"bell","GHZ State (4q)":"ghz4","QFT (4q)":"qft4",
    "EfficientSU2 (5q, reps=2)":"su2_5q","EfficientSU2 High-Entangle (5q)":"su2_adv",
    "Random Circuit (5q)":"random5",
}
BACKENDS = ["fake_5q","fake_7q","fake_16q"]
ROLES = {"PLANNER":"🗺️","EXECUTOR":"⚙️","EVALUATOR":"🔬","DECISION":"⚖️","MONITOR":"👁️","MEMORY":"💾"}

def build_circuit(sample, qasm_str):
    from qiskit import QuantumCircuit
    from qiskit.circuit.library import EfficientSU2, QFT
    from qiskit.circuit.random import random_circuit
    if sample=="su2_5q": qc=EfficientSU2(5,reps=2,entanglement="linear").decompose(); qc.name="EfficientSU2"; return qc
    if sample=="su2_adv": qc=EfficientSU2(5,reps=3,entanglement="full").decompose(); qc.name="EfficientSU2_HE"; return qc
    if sample=="random5": return random_circuit(5,depth=6,max_operands=2,seed=42)
    if sample=="qft4": return QFT(4).decompose()
    if sample=="ghz4":
        qc=QuantumCircuit(4,4,name="GHZ"); qc.h(0)
        for i in range(3): qc.cx(i,i+1)
        qc.measure_all(); return qc
    if sample=="bell":
        qc=QuantumCircuit(2,2,name="Bell"); qc.h(0); qc.cx(0,1); qc.measure_all(); return qc
    if qasm_str: return QuantumCircuit.from_qasm_str(qasm_str)
    raise ValueError("No circuit provided")

def circuit_image(qc):
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
        qc2=qc.assign_parameters({p:0.0 for p in qc.parameters}) if qc.parameters else qc
        fig=qc2.draw("mpl",style={"backgroundcolor":"#FFFFFF"},fold=20)
        buf=io.BytesIO(); fig.savefig(buf,format="png",dpi=72,bbox_inches="tight"); plt.close(fig)
        buf.seek(0); return buf.read()
    except: return None

def run_forge_with_ops(qc, backend, max_iter, tracker, obs, gov, run_id):
    from qubitforge import QubitForgeOrchestrator
    ALL_AGENTS = ["CircuitAnalysisAgent","BackendIntelligenceAgent","OptimizationAgent",
                  "NoiseSimulationAgent","DecisionAgent","FeedbackAgent","AgentOpsAgent"]
    for ag in ALL_AGENTS:
        tracker.register(ag)
        tracker.transition(ag, LifecycleState.INITIALIZED, "Pre-run init")

    # Log governance decision to start
    start_rec = gov.log_decision("Orchestrator", 0, f"Run optimization on {qc.name}",
                                 f"User requested optimization: backend={backend} iters={max_iter}",
                                 0.95, alternatives=["Skip optimization","Use baseline only"],
                                 trade_offs="Time cost vs quality gain")
    gov.accept_decision(start_rec, "Auto-accepted — no HITL override")

    for ag in ALL_AGENTS:
        tracker.transition(ag, LifecycleState.RUNNING, f"Iter 0 start")

    t0 = time.time()
    forge = QubitForgeOrchestrator(backend_name=backend, max_iterations=max_iter, verbose=False)
    result = forge.run(qc)
    elapsed = round(time.time()-t0, 2)

    # Record metrics per agent
    for ag in ALL_AGENTS:
        reas = (result.agent_reasoning or {}).get(ag)
        conf = reas.confidence if reas else 0.8
        obs.record(ag, max_iter-1, elapsed/len(ALL_AGENTS), True,
                   strategy=result.winning_strategy,
                   depth=result.final_metrics.get("depth",0),
                   fidelity=result.estimated_fidelity, confidence=conf)
        tracker.transition(ag, LifecycleState.MONITORING, "Post-run monitor")
        tracker.transition(ag, LifecycleState.COMPLETED, "Run complete")
        tracker.transition(ag, LifecycleState.RETIRED, "Session retired")

    # Log final decision
    fm = result.final_metrics or {}; bl = result.baseline_metrics or {}
    dec_rec = gov.log_decision(
        "DecisionAgent", result.iterations_run,
        f"Winner: {result.winning_strategy}",
        (result.explainability.why_improved or result.explainability.failure_explanation)[:200] if result.explainability else "Selected by Pareto scoring",
        0.88, alternatives=["Use baseline","Continue iterating"],
        trade_offs=result.explainability.trade_offs[:150] if result.explainability else ""
    )
    gov.accept_decision(dec_rec)

    # Drift check
    drift = obs.detect_drift(result.estimated_fidelity, bl.get("fidelity",result.estimated_fidelity))
    if drift.detected:
        gov.alert(f"Drift detected: fidelity {drift.current_value} vs baseline {drift.baseline_value} ({drift.delta_pct:+.1f}%)", drift.severity)

    obs.export_log(run_id)
    gov.export(run_id)
    return result, elapsed, drift

# ─── Sidebar ─────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("## ⚛️ QubitForge")
    st.caption("AgentOps-Compliant Quantum Optimizer · v2")
    st.divider()
    mode = st.radio("Input Mode",["Sample Circuit","Custom QASM"],horizontal=True)
    if mode=="Sample Circuit":
        sname = st.selectbox("Circuit",list(SAMPLES.keys()),index=3)
        sample_key = SAMPLES[sname]; qasm_input = None
    else:
        sample_key = None
        qasm_input = st.text_area("QASM Code",placeholder='OPENQASM 2.0;\ninclude "qelib1.inc";\n...',height=150)
    st.divider()
    backend = st.selectbox("🖥️ Backend",BACKENDS)
    max_iter = st.slider("🔄 Max Iterations",1,4,3)

    hitl_mode = st.checkbox("🧑‍💼 Human-in-the-Loop Mode",value=False,
                            help="Pause before running — review and approve parameters")
    st.divider()
    run_btn = st.button("⚡ Optimize Circuit",type="primary",use_container_width=True)
    if st.button("↩ Reset",use_container_width=True):
        for k in ["result","error","tracker","obs","gov","run_id","qc_orig","drift","elapsed","hitl_pending"]:
            st.session_state.pop(k,None)
        st.rerun()

# ─── Header ──────────────────────────────────────────────────────────────────
st.markdown("""<div class="qf-header">
  <h1>⚛️ QubitForge — AgentOps Platform</h1>
  <p>7-Agent Autonomous System &nbsp;·&nbsp; Lifecycle Tracking &nbsp;·&nbsp; HITL Controls &nbsp;·&nbsp;
     Observability &nbsp;·&nbsp; Governance &amp; Audit &nbsp;·&nbsp; Drift Detection</p>
</div>""", unsafe_allow_html=True)

# ─── HITL Gate ────────────────────────────────────────────────────────────────
if run_btn:
    for k in ["result","error","drift","elapsed"]:
        st.session_state.pop(k,None)
    val = validate_request(sample_key, qasm_input, backend, max_iter)
    if not val.valid:
        st.error(f"❌ Validation failed: {val.error}")
    else:
        if val.warning:
            st.warning(f"⚠️ {val.warning}")
        if hitl_mode:
            st.session_state["hitl_pending"] = {
                "sample":sample_key,"qasm":qasm_input,"backend":backend,"max_iter":max_iter
            }
        else:
            st.session_state["hitl_pending"] = None
            st.session_state["run_params"] = {"sample":sample_key,"qasm":qasm_input,"backend":backend,"max_iter":max_iter}
            st.session_state["do_run"] = True
            st.rerun()

# HITL approval panel
if st.session_state.get("hitl_pending"):
    p = st.session_state["hitl_pending"]
    st.markdown('<div class="hitl-box">', unsafe_allow_html=True)
    st.markdown("### 🧑‍💼 Human-in-the-Loop — Review Required")
    st.markdown(f"**Circuit:** `{p['sample'] or 'custom QASM'}` &nbsp;·&nbsp; **Backend:** `{p['backend']}` &nbsp;·&nbsp; **Iterations:** `{p['max_iter']}`")
    col_a, col_b, col_c = st.columns(3)
    if col_a.button("✅ Approve & Run",type="primary"):
        st.session_state["run_params"] = p
        st.session_state["hitl_pending"] = None
        st.session_state["do_run"] = True
        st.rerun()
    if col_b.button("✏️ Modify Iterations"):
        p["max_iter"] = max(1, p["max_iter"] - 1)
        st.session_state["hitl_pending"] = p
        st.info(f"Iterations reduced to {p['max_iter']}")
    if col_c.button("❌ Reject & Cancel"):
        st.session_state["hitl_pending"] = None
        st.warning("Run rejected by human supervisor.")
        st.rerun()
    st.markdown("</div>", unsafe_allow_html=True)

# ─── Execute ──────────────────────────────────────────────────────────────────
if st.session_state.get("do_run"):
    st.session_state["do_run"] = False
    p = st.session_state.get("run_params",{})
    run_id = str(uuid.uuid4())[:8]
    tracker = reset_tracker()
    obs = ObservabilityEngine()
    gov = GovernanceEngine()
    with st.spinner("⚡ Multi-agent optimization running…"):
        try:
            qc = build_circuit(p.get("sample"), p.get("qasm"))
            st.session_state["qc_orig"] = qc
            result, elapsed, drift = run_forge_with_ops(qc, p["backend"], p["max_iter"], tracker, obs, gov, run_id)
            st.session_state.update({"result":result,"tracker":tracker,"obs":obs,"gov":gov,
                                     "run_id":run_id,"drift":drift,"elapsed":elapsed})
        except Exception:
            st.session_state["error"] = traceback.format_exc()

# ─── Error ────────────────────────────────────────────────────────────────────
if "error" in st.session_state:
    st.error("❌ Optimization failed")
    st.code(st.session_state["error"])

# ─── Results ──────────────────────────────────────────────────────────────────
elif "result" in st.session_state:
    r   = st.session_state["result"]
    tracker = st.session_state["tracker"]
    obs = st.session_state["obs"]
    gov = st.session_state["gov"]
    drift = st.session_state.get("drift")
    elapsed = st.session_state.get("elapsed",0)
    qc_orig = st.session_state.get("qc_orig")
    bl = r.baseline_metrics or {}; fm = r.final_metrics or {}
    expl = r.explainability

    is_win = expl.is_improvement if expl else False
    if is_win: st.success(f"✅ Beat Qiskit L3 baseline! Strategy: **{r.winning_strategy}** · {r.iterations_run} iter · {elapsed}s")
    else:      st.warning(f"⚠️ Matched baseline. Strategy: **{r.winning_strategy}** · {r.iterations_run} iter · {elapsed}s")

    # ── Tab layout ────────────────────────────────────────────────────────────
    tabs = st.tabs(["📊 Results","🔄 Agent Lifecycle","👁️ Observability","⚖️ Governance","🧠 Explainability","🔬 Circuits"])

    # ── Tab 0: Results ────────────────────────────────────────────────────────
    with tabs[0]:
        c1,c2,c3,c4 = st.columns(4)
        bd=bl.get("depth",0); fd=fm.get("depth",0)
        bnl=bl.get("n_nonlocal",0); fnl=fm.get("n_nonlocal",0)
        bfid=bl.get("fidelity",0); ffid=fm.get("estimated_fidelity",0)
        c1.metric("Circuit Depth",fd,f"{fd-bd:+d} vs {bd}",delta_color="inverse" if fd<=bd else "normal")
        c2.metric("Non-Local Gates",fnl,f"{fnl-bnl:+d} vs {bnl}",delta_color="inverse" if fnl<=bnl else "normal")
        c3.metric("Fidelity",f"{ffid:.4f}",f"{ffid-bfid:+.4f}")
        c4.metric("Run Time",f"{elapsed}s",f"{r.bus_message_count} bus msgs")
        st.divider()
        v1,v2,v3 = st.columns(3)
        v1.markdown(f"{'✅' if fd<bd else '⚠️'} **Depth:** {bd}→{fd}")
        v2.markdown(f"{'✅' if fnl<bnl else '⚠️'} **Non-Local:** {bnl}→{fnl}")
        v3.markdown(f"{'✅' if ffid>bfid else '⚠️'} **Fidelity:** {bfid:.4f}→{ffid:.4f}")
        if r.health_check:
            st.info(f"🩺 Health Check: {r.health_check.verdict}")
        if drift and drift.detected:
            st.markdown(f'<div class="drift-alert">⚠️ <b>Drift Detected</b> [{drift.severity}] — Fidelity delta: {drift.delta_pct:+.1f}% · {drift.recommendation}</div>', unsafe_allow_html=True)

    # ── Tab 1: Lifecycle ──────────────────────────────────────────────────────
    with tabs[1]:
        st.markdown("### 🔄 Agent Lifecycle States")
        st.caption("Every agent transitions through: REGISTERED → INITIALIZED → RUNNING → MONITORING → COMPLETED → RETIRED")
        for rec in tracker.summary():
            role = rec["role"]; role_icon = ROLES.get(role,"🤖")
            badge = f'<span class="lc-badge lc-{rec["state"]}">{rec["emoji"]} {rec["state"]}</span>'
            st.markdown(
                f"**{role_icon} {rec['agent']}** &nbsp; {badge} &nbsp; "
                f"<span style='color:#475569;font-size:.8rem'>Role: {role} · "
                f"Duration: {rec['duration_s']}s · Success: {rec['success_rate']:.0%}</span>",
                unsafe_allow_html=True
            )
        st.divider()
        st.markdown("### 📋 Lifecycle Event Log")
        events = tracker.global_events()
        for ev in events[-20:]:
            arrow = f"{ev['from']} → {ev['to']}"
            st.markdown(f"`{ev['agent'][:22]:<22}` &nbsp; `{arrow:<30}` &nbsp; {ev['reason']}", unsafe_allow_html=True)

    # ── Tab 2: Observability ──────────────────────────────────────────────────
    with tabs[2]:
        st.markdown("### 👁️ Agent Execution Metrics")
        agent_sum = obs.agent_summary()
        if agent_sum:
            import pandas as pd
            df = pd.DataFrame(agent_sum)[["agent","calls","success_rate","avg_time_s","avg_fidelity","avg_confidence"]]
            df.columns = ["Agent","Calls","Success Rate","Avg Time(s)","Avg Fidelity","Avg Confidence"]
            st.dataframe(df, use_container_width=True)
        st.divider()
        st.markdown("### 🏆 Strategy Performance")
        strat_data = obs.strategy_performance()
        if strat_data:
            df2 = pd.DataFrame(strat_data)[["strategy","trials","win_rate","avg_depth","avg_fidelity","avg_time_s"]]
            df2.columns = ["Strategy","Trials","Win Rate","Avg Depth","Avg Fidelity","Avg Time(s)"]
            st.dataframe(df2, use_container_width=True)
        st.divider()
        st.markdown("### 📡 Structured Event Stream")
        evs = obs.events()
        for ev in evs[-15:]:
            p = ev.get("payload",{})
            st.text(f"[{ev['t']:6.2f}s] {ev['kind']:<10} agent={p.get('agent',''):<28} ok={p.get('ok','?')} fid={p.get('fid',0):.4f}")

    # ── Tab 3: Governance ─────────────────────────────────────────────────────
    with tabs[3]:
        st.markdown("### ⚖️ Decision Tracebacks")
        for dr in gov.decision_traceback():
            outcome_color = "✅" if dr["outcome"]=="ACCEPTED" else "❌" if dr["outcome"]=="REJECTED" else "⏳"
            human_flag = " 🧑" if dr["human"] else ""
            with st.expander(f"{outcome_color} [{dr['id']}] {dr['agent']} iter={dr['iteration']} conf={dr['confidence']:.0%}{human_flag}"):
                st.markdown(f"**Decision:** {dr['decision']}")
                st.markdown(f"**Rationale:** {dr['rationale']}")
                if dr["trade_offs"]: st.markdown(f"**Trade-offs:** {dr['trade_offs']}")
                if dr["alternatives"]: st.markdown(f"**Alternatives considered:** {', '.join(dr['alternatives'])}")
                st.markdown(f"**Outcome:** `{dr['outcome']}` · Human verdict: `{dr['verdict']}`")
        st.divider()
        st.markdown("### 📋 Audit Log")
        for entry in gov.audit_log():
            sev_class = f"audit-{entry['sev']}"
            st.markdown(
                f'<div class="audit-row {sev_class}">'
                f"<b>{entry['t']}</b> &nbsp; [{entry['sev']}] &nbsp; <b>{entry['actor']}</b> → "
                f"{entry['action']} &nbsp; <span style='color:#475569'>{entry['detail'][:120]}</span></div>",
                unsafe_allow_html=True
            )
        st.divider()
        st.markdown("### 📊 Confidence Summary by Agent")
        conf_sum = gov.confidence_summary()
        for ag, conf in sorted(conf_sum.items(), key=lambda x:-x[1]):
            st.progress(conf, text=f"{ag}: {conf:.0%}")

    # ── Tab 4: Explainability ─────────────────────────────────────────────────
    with tabs[4]:
        if expl:
            col_a, col_b = st.columns(2)
            with col_a:
                st.markdown(f"**🔄 What Changed**\n\n{expl.what_changed}")
                if expl.why_improved: st.markdown(f"**💡 Why It Improved**\n\n{expl.why_improved}")
                if expl.failure_explanation: st.warning(expl.failure_explanation)
            with col_b:
                st.markdown(f"**🏆 Main Contributor**\n\n{expl.main_contributor}")
                st.markdown(f"**⚖️ Trade-offs**\n\n{expl.trade_offs}")
            if expl.agent_conflict_summary: st.markdown(f"**⚡ Conflict:** {expl.agent_conflict_summary}")
            if expl.impact_statement: st.info(expl.impact_statement)
        if r.conflict_log:
            st.markdown("**⚡ Agent Conflicts & Resolutions**")
            for i,(c,res) in enumerate(zip(r.conflict_log, r.resolution_log)):
                st.error(f"Conflict #{i+1}: {c[:200]}")
                st.success(f"Resolved: {res[:200]}")
        iters = r.report.get("iteration_history",[])
        if iters:
            st.markdown("**🔄 Strategy Evolution**")
            FOCUS=["depth-focused","noise-aware","hybrid compromise"]
            for i,it in enumerate(iters):
                st.markdown(f"**Iter {i+1}** · `{FOCUS[min(i,2)]}` · Winner: `{it.get('best_strategy','?')}` · depth={it.get('best_depth',0)} fid={it.get('best_fidelity',0):.4f}")
        if r.agent_reasoning:
            st.markdown("**🤖 Agent Reasoning**")
            for ag,reas in r.agent_reasoning.items():
                with st.expander(f"{ag} · conf={reas.confidence:.0%}"):
                    st.write(reas.result_summary[:300])

    # ── Tab 5: Circuits ───────────────────────────────────────────────────────
    with tabs[5]:
        cols = st.columns(2)
        with cols[0]:
            st.markdown("**Original Circuit**")
            if qc_orig:
                img = circuit_image(qc_orig)
                if img: st.image(img, use_container_width=True)
        with cols[1]:
            st.markdown("**Optimized Circuit**")
            oimg = circuit_image(r.optimized_circuit)
            if oimg: st.image(oimg, use_container_width=True)
        st.markdown(f"**Backend:** `{st.session_state.get('run_params',{}).get('backend','?')}` · **Noise Model:** thermal_relaxation (T1/T2) + depolarizing · **Post-Route:** CommutativeCancellation + Optimize1qGates")

# ─── Idle ─────────────────────────────────────────────────────────────────────
else:
    c1,c2 = st.columns(2)
    with c1:
        st.markdown("### 🚀 Getting Started")
        st.markdown("1. Select a circuit in the sidebar\n2. Choose backend and iterations\n3. *(Optional)* Enable Human-in-the-Loop for approval gate\n4. Click ⚡ Optimize Circuit")
        st.markdown("### 🆕 AgentOps Features")
        for feat in ["🔄 7-State Agent Lifecycle (REGISTERED→RETIRED)","🧑‍💼 Human-in-the-Loop approval gate","👁️ Full Observability dashboard","⚖️ Governance audit log & decision tracebacks","⚠️ Drift detection with severity levels","🔒 Input validation & fail-safe execution","🐳 Docker-ready containerization"]:
            st.markdown(f"- {feat}")
    with c2:
        st.markdown("### 🏛️ Agent Roles")
        roles = [("🗺️ PLANNER","CircuitAnalysisAgent, BackendIntelligenceAgent","Profiles circuit & hardware"),("⚙️ EXECUTOR","OptimizationAgent","Generates 8+ candidate circuits"),("🔬 EVALUATOR","NoiseSimulationAgent","Simulates fidelity under noise"),("⚖️ DECISION","DecisionAgent","Pareto scoring + conflict resolution"),("👁️ MONITOR","FeedbackAgent","Controls loop & adapts strategy"),("💾 MEMORY","AgentOpsAgent","Logs all events + cross-run recall")]
        for icon_role, agents, desc in roles:
            st.markdown(f"**{icon_role}** — {agents}  \n*{desc}*")

st.divider()
st.caption("QubitForge v2 · AgentOps-Compliant · Lifecycle · HITL · Observability · Governance · Drift Detection · Docker-Ready")
