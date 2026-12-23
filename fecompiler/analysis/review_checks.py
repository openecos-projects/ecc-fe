"""Interpret the recorded Review summary without rerunning tools or applying policy."""

CORE_CHECKS = ("yosys_precheck", "clockcross", "rtl_buddy_cdc")
OPTIONAL_CHECKS = ("mapping", "equivalence", "timing", "power")

_SUCCESS = {
    "source": "completed",
    "yosys_precheck": "success",
    "clockcross": "completed",
    "rtl_buddy_cdc": "completed",
    "mapping": "complete",
    "equivalence": "proven",
    "timing": "met",
    "power": "estimated",
}
_OTHER = {
    "disabled": "not_requested",
    "not_requested": "not_requested",
    "not_run": "skipped",
    "skipped": "skipped",
    "unavailable": "unavailable",
    "timeout": "timeout",
    "tool_error": "failed",
    "failed": "failed",
    "tool_limited": "partial",
    "incomplete": "partial",
    "partial": "partial",
    "violations": "violations",
    "violated": "violations",
    "counterexample": "violations",
}


def review_outcome(name: str, check: dict) -> str:
    """A pass is scoped to one check. The native status and gate remain available."""
    status = check.get("status")
    if name not in _SUCCESS or not isinstance(status, str):
        return "unknown"
    if status == "tool_error" and check.get("missing_tool"):
        return "unavailable"
    if status != _SUCCESS[name]:
        return _OTHER.get(status, "unknown")
    if name == "yosys_precheck" and check.get("gate") == "failed":
        return "violations"
    if name == "clockcross":
        if check.get("unwaived_errors"):
            return "violations"
        constraints = check.get("constraint_status")
        # A skip note can describe unrelated SDC commands such as output delays.
        # Use Review's assessment of clock coverage instead of counting notes.
        if constraints in ("needs_review", "incomplete") or check.get("blackbox_instances"):
            return "partial"
        if constraints not in ("checked", "inferred", "no_clocks"):
            return "unknown"
    return "passed"


# These are diagnostic targets, never extra steps in the sign-off flow.
REVIEW_TARGETS = {
    f"review.{name}": "clockcross" if name in ("cdc", "rdc") else name
    for name in ("source", "yosys_precheck", "cdc", "rdc", "rtl_buddy_cdc", *OPTIONAL_CHECKS)
}
