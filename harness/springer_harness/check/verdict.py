"""Check for one returned unit: read what the session left, name the verdict.

This is the seam. The canned run reads result.json alone. The Claude Code provider
at step 6 feeds it the real receipts, classify-failure, and the review package, and
nothing above this module changes.
"""

from pathlib import Path

from ..common import read_json
from ..providers.coding_agent import CheckResult
from .risk import level_for

# Each failure class and what it does. Only a defect spends a retry.
RETRY = "retry"
REDISPATCH = "redispatch"
BLOCK = "blocked"
POLICY = {"defect": RETRY, "transient": REDISPATCH, "environment": REDISPATCH, "context": REDISPATCH,
          "question": REDISPATCH, "blocked": BLOCK,
          # A gate request the harness refused for its shape. The work may be sound, and
          # the refusal names the fix, so it costs no retry. Three in a row ask a person.
          "request": REDISPATCH}
ADDENDA = {
    "question": "Do not stop to ask. Take the reversible default, log it, and continue.",
    "context": "The last session ran out of context. Stay inside the declared paths and read less.",
}


def normalize_findings(raw):
    """Findings as a tuple of records. A review brief asks for a list of {severity, file,
    detail}, and a session that writes counts by severity or bare strings instead still
    gets its findings through, rather than a gate that shows the severity names alone."""
    if isinstance(raw, dict):
        return tuple({"severity": str(severity), "detail": f"{count} finding(s), listed in the code-review artifact"}
                     for severity, count in raw.items() if isinstance(count, int) and count > 0)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(f if isinstance(f, dict) else {"detail": str(f)} for f in raw)


def read_result(session_dir):
    data = read_json(Path(session_dir) / "result.json")
    if data is None:
        return CheckResult(status="fail", failure_class="defect", detail="the session left no result.json")
    return CheckResult(status=data.get("status", "fail"), outcome=data.get("outcome", "artifact"), pr=data.get("pr"),
                       touched_paths=tuple(data.get("touched_paths", ())), failure_class=data.get("failure_class"),
                       detail=data.get("detail", ""), raised_level=data.get("raised_level"),
                       findings=normalize_findings(data.get("findings")), verdict=data.get("verdict"),
                       code_review=data.get("code_review"))


def risk_for(result, baseline, reason=None, rules=None):
    """Baseline from the spec, raised by the path rules and by reviewers. The plan's L2
    counts only with its reason (see risk.baseline_for). rules is the project's own."""
    return level_for(result.touched_paths, baseline, result.raised_level, reason, rules)
