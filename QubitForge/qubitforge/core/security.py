# -*- coding: utf-8 -*-
"""
QubitForge AgentOps — Security, Input Validation & Fail-Safe Execution
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass
class ValidationResult:
    valid:   bool
    error:   Optional[str] = None
    warning: Optional[str] = None


ALLOWED_BACKENDS  = {"fake_5q", "fake_7q", "fake_16q"}
MAX_QASM_LEN      = 8_000   # characters
MAX_ITERATIONS    = 4
MIN_ITERATIONS    = 1
ALLOWED_SAMPLES   = {"bell", "ghz4", "qft4", "su2_5q", "su2_adv", "random5"}


def validate_qasm(qasm: str) -> ValidationResult:
    """Validate QASM 2.0 string for safety and correctness."""
    if not qasm or not qasm.strip():
        return ValidationResult(False, "QASM string is empty")
    if len(qasm) > MAX_QASM_LEN:
        return ValidationResult(False, f"QASM too long ({len(qasm)} chars; max {MAX_QASM_LEN})")
    if "OPENQASM" not in qasm:
        return ValidationResult(False, "Missing OPENQASM header declaration")
    if "qreg" not in qasm:
        return ValidationResult(False, "No qubit register (qreg) found in QASM")
    # Detect suspiciously large circuits
    qreg_match = re.search(r"qreg\s+\w+\[(\d+)\]", qasm)
    if qreg_match:
        n = int(qreg_match.group(1))
        if n > 16:
            return ValidationResult(False, f"Circuit has {n} qubits — max supported is 16")
        if n > 8:
            return ValidationResult(True, warning=f"Large circuit ({n}q) — optimization may be slow")
    # Check for injection-style content
    forbidden = ["import ", "exec(", "eval(", "__", "os.", "sys."]
    for f in forbidden:
        if f in qasm:
            return ValidationResult(False, f"Forbidden content in QASM: '{f}'")
    return ValidationResult(True)


def validate_backend(backend: str) -> ValidationResult:
    if backend not in ALLOWED_BACKENDS:
        return ValidationResult(False,
            f"Unknown backend '{backend}'. Allowed: {sorted(ALLOWED_BACKENDS)}")
    return ValidationResult(True)


def validate_iterations(n: int) -> ValidationResult:
    if not isinstance(n, int):
        return ValidationResult(False, "Iterations must be an integer")
    if n < MIN_ITERATIONS or n > MAX_ITERATIONS:
        return ValidationResult(False,
            f"Iterations must be between {MIN_ITERATIONS} and {MAX_ITERATIONS}")
    return ValidationResult(True)


def validate_sample(sample: str) -> ValidationResult:
    if sample not in ALLOWED_SAMPLES:
        return ValidationResult(False,
            f"Unknown sample '{sample}'. Allowed: {sorted(ALLOWED_SAMPLES)}")
    return ValidationResult(True)


def validate_request(sample: Optional[str], qasm: Optional[str],
                     backend: str, iterations: int) -> ValidationResult:
    """Full request validation before sending to agents."""
    bv = validate_backend(backend)
    if not bv.valid:
        return bv
    iv = validate_iterations(iterations)
    if not iv.valid:
        return iv
    if sample:
        sv = validate_sample(sample)
        if not sv.valid:
            return sv
    elif qasm:
        qv = validate_qasm(qasm)
        if not qv.valid:
            return qv
        if qv.warning:
            return ValidationResult(True, warning=qv.warning)
    else:
        return ValidationResult(False, "Must provide either a sample name or QASM code")
    return ValidationResult(True)


class FailSafeExecutor:
    """Wraps agent calls with timeout-style protection and error capture."""

    def __init__(self, max_retries: int = 1):
        self.max_retries = max_retries

    def run(self, fn, *args, **kwargs) -> Tuple[bool, any, Optional[str]]:
        """Returns (success, result, error_msg)."""
        for attempt in range(self.max_retries + 1):
            try:
                result = fn(*args, **kwargs)
                return True, result, None
            except Exception as e:
                import traceback
                err = f"Attempt {attempt+1}/{self.max_retries+1}: {e}\n{traceback.format_exc()[-400:]}"
                if attempt == self.max_retries:
                    return False, None, err
        return False, None, "Unknown failure"
