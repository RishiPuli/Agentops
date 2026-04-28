# -*- coding: utf-8 -*-
"""
QubitForge AgentOps — Governance, Audit Logs & Decision Tracebacks
Every decision is logged with: who decided, why, confidence, trade-offs.
"""
from __future__ import annotations
import time
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from pathlib import Path


@dataclass
class DecisionRecord:
    decision_id:     str
    agent:           str
    iteration:       int
    decision:        str          # what was decided
    rationale:       str          # why
    confidence:      float        # 0–1
    alternatives:    List[str]    # other options considered
    trade_offs:      str          # trade-offs accepted
    outcome:         str          # ACCEPTED | REJECTED | PENDING
    timestamp:       float        = field(default_factory=time.time)
    human_reviewed:  bool         = False
    human_verdict:   Optional[str]= None  # APPROVE | REJECT | MODIFY


@dataclass
class AuditEntry:
    entry_id:   str
    timestamp:  float
    actor:      str       # agent name or "HUMAN"
    action:     str       # DECIDE | APPROVE | REJECT | OVERRIDE | ALERT
    subject:    str       # what was acted on
    detail:     str
    severity:   str       # INFO | WARN | ERROR | CRITICAL


class GovernanceEngine:
    """Audit trail, decision tracebacks, explainability log."""

    def __init__(self, log_dir: str = "./qubitforge_logs"):
        self._decisions: List[DecisionRecord] = []
        self._audit:     List[AuditEntry]     = []
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)

    # ── decision logging ──────────────────────────────────────────────────────

    def log_decision(self, agent: str, iteration: int, decision: str,
                     rationale: str, confidence: float,
                     alternatives: List[str] = None,
                     trade_offs: str = "") -> DecisionRecord:
        rec = DecisionRecord(
            decision_id  = str(uuid.uuid4())[:8],
            agent        = agent,
            iteration    = iteration,
            decision     = decision,
            rationale    = rationale,
            confidence   = round(confidence, 3),
            alternatives = alternatives or [],
            trade_offs   = trade_offs,
            outcome      = "PENDING",
        )
        self._decisions.append(rec)
        self._audit_entry(agent, "DECIDE",
                          f"iter={iteration} conf={confidence:.2f}",
                          decision[:120], "INFO")
        return rec

    def accept_decision(self, rec: DecisionRecord, reason: str = ""):
        rec.outcome = "ACCEPTED"
        self._audit_entry(rec.agent, "ACCEPT", rec.decision_id,
                          reason or "Auto-accepted", "INFO")

    def reject_decision(self, rec: DecisionRecord, reason: str = "", by_human: bool = False):
        rec.outcome = "REJECTED"
        rec.human_reviewed = by_human
        rec.human_verdict  = "REJECT" if by_human else None
        actor = "HUMAN" if by_human else rec.agent
        self._audit_entry(actor, "REJECT", rec.decision_id, reason, "WARN")

    def human_approve(self, rec: DecisionRecord, comment: str = ""):
        rec.outcome        = "ACCEPTED"
        rec.human_reviewed = True
        rec.human_verdict  = "APPROVE"
        self._audit_entry("HUMAN", "APPROVE", rec.decision_id,
                          comment or "Human approved", "INFO")

    def human_override(self, rec: DecisionRecord, new_decision: str, comment: str = ""):
        rec.decision       = new_decision
        rec.outcome        = "ACCEPTED"
        rec.human_reviewed = True
        rec.human_verdict  = "MODIFY"
        self._audit_entry("HUMAN", "OVERRIDE", rec.decision_id,
                          f"Override: {new_decision[:80]} — {comment}", "WARN")

    # ── audit trail ───────────────────────────────────────────────────────────

    def _audit_entry(self, actor: str, action: str, subject: str,
                     detail: str, severity: str = "INFO"):
        entry = AuditEntry(
            entry_id  = str(uuid.uuid4())[:8],
            timestamp = time.time(),
            actor     = actor,
            action    = action,
            subject   = subject,
            detail    = detail,
            severity  = severity,
        )
        self._audit.append(entry)

    def alert(self, message: str, severity: str = "WARN"):
        self._audit_entry("SYSTEM", "ALERT", "system", message, severity)

    # ── queries ───────────────────────────────────────────────────────────────

    def decision_traceback(self) -> List[dict]:
        return [
            {
                "id":           r.decision_id,
                "agent":        r.agent,
                "iteration":    r.iteration,
                "decision":     r.decision[:200],
                "rationale":    r.rationale[:200],
                "confidence":   r.confidence,
                "alternatives": r.alternatives[:3],
                "trade_offs":   r.trade_offs[:150],
                "outcome":      r.outcome,
                "human":        r.human_reviewed,
                "verdict":      r.human_verdict or "—",
            }
            for r in self._decisions
        ]

    def audit_log(self, last_n: int = 50) -> List[dict]:
        return [
            {
                "t":       time.strftime("%H:%M:%S", time.localtime(e.timestamp)),
                "actor":   e.actor,
                "action":  e.action,
                "subject": e.subject,
                "detail":  e.detail[:150],
                "sev":     e.severity,
            }
            for e in self._audit[-last_n:]
        ]

    def pending_decisions(self) -> List[DecisionRecord]:
        return [r for r in self._decisions if r.outcome == "PENDING"]

    def export(self, run_id: str) -> str:
        path = self._log_dir / f"governance_{run_id}.json"
        data = {
            "run_id":    run_id,
            "decisions": self.decision_traceback(),
            "audit":     self.audit_log(200),
        }
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return str(path)

    def confidence_summary(self) -> Dict[str, float]:
        by_agent: Dict[str, List[float]] = {}
        for r in self._decisions:
            by_agent.setdefault(r.agent, []).append(r.confidence)
        return {
            ag: round(sum(cs) / len(cs), 3)
            for ag, cs in by_agent.items()
        }
