"""Real ECC-FE CDC/RDC regression. Requires Yosys, clockcross and rtl-buddy-cdc."""

from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
import subprocess
import tempfile
from pathlib import Path

A = """create_clock -name A -period 4 [get_ports clk_a]
set_input_delay -clock A 1 [get_ports d]
"""
B = "create_clock -name B -period 12 [get_ports clk_b]\n"
AB = A + B + "set_clock_groups -asynchronous -group {A} -group {B}\n"
DIV = A + "create_generated_clock -name DIV -source [get_ports clk_a] -divide_by 2 [get_nets div]\n"
DIVIDER = """reg div;
always @(posedge clk_a) div <= ~div;
always @(posedge div) q <= d;"""
DIRECT = """reg src;
always @(posedge clk_a) src <= d;
always @(posedge clk_b) q <= src;"""
SYNC = """reg src, meta;
always @(posedge clk_a) src <= d;
always @(posedge clk_b) meta <= src;
always @(posedge clk_b) q <= meta;"""


def design(body: str, ports: str = "input clk_a, clk_b, d, output reg q") -> str:
    return f"module top({ports});\n{body}\nendmodule\n"


SINGLE = "input clk_a, d, output reg q"
RESET = "input clk_a, d, rst_n, output reg q"
RESETS = "input clk_a, d, rst_n, other_n, output reg q"
BUS = "input clk_a, clk_b, input [2:0] d, output reg [2:0] q"

# The two-stage level and handshake examples assume stable data until sampled.
# The Gray example isolates one FIFO pointer path, with a single-step counter.
CASES = {
    "comb": (design("assign q = ~d;", "input d, output q"), None),
    "single": (design("always @(posedge clk_a) q <= d;", SINGLE), A),
    "direct": (design(DIRECT), AB),
    "level": (design(SYNC), AB),
    "opposite_edge": (design(SYNC.replace("posedge clk_b) q", "negedge clk_b) q")), AB),
    "bus": (design(SYNC.replace("reg src", "reg [2:0] src"), BUS), AB),
    "pulse": (design("""reg prev, pulse, meta;
always @(posedge clk_a) begin
    prev <= d;
    pulse <= d & ~prev;
end
always @(posedge clk_b) begin
    meta <= pulse;
    q <= meta;
end"""), AB),
    "registered_pulse": (design("""reg sampled, prev, pulse, meta;
always @(posedge clk_a) begin
    sampled <= d;
    prev <= sampled;
    pulse <= sampled & ~prev;
end
always @(posedge clk_b) begin
    meta <= pulse;
    q <= meta;
end"""), AB),
    "handshake": (design("""reg req, meta, ack_meta, ack;
always @(posedge clk_a) begin
    ack_meta <= q;
    ack <= ack_meta;
    if (ack) req <= 0;
    else if (d) req <= 1;
end
always @(posedge clk_b) begin
    meta <= req;
    q <= meta;
end"""), AB),
    "fifo_gray": (design("""reg [2:0] ptr, gray, meta;
wire [2:0] next_ptr = ptr + d;
always @(posedge clk_a) begin
    ptr <= next_ptr;
    gray <= next_ptr ^ (next_ptr >> 1);
end
always @(posedge clk_b) begin
    meta <= gray;
    q <= meta;
end""", "input clk_a, clk_b, d, output reg [2:0] q"), AB),
    "reconvergence": (design("""reg src, m0, m1, s0, s1;
always @(posedge clk_a) src <= d;
always @(posedge clk_b) begin
    m0 <= src;
    m1 <= src;
    s0 <= m0;
    s1 <= m1;
    q <= s0 ^ s1;
end"""), AB),
    "raw_reset": (design("""always @(posedge clk_a or negedge rst_n)
    if (!rst_n) q <= 0;
    else q <= d;""", RESET), A),
    "reset_sync": (design("""reg meta, released;
always @(posedge clk_a or negedge rst_n)
    if (!rst_n) {released, meta} <= 0;
    else {released, meta} <= {meta, 1'b1};
always @(posedge clk_a or negedge released)
    if (!released) q <= 0;
    else q <= d;""", RESET), A),
    "reset_domains": (design("""reg src;
always @(posedge clk_a or negedge rst_n)
    if (!rst_n) src <= 0;
    else src <= d;
always @(posedge clk_a or negedge other_n)
    if (!other_n) q <= 0;
    else q <= src;""", RESETS), A),
    "reset_logic": (design("""wire combined_n = rst_n & other_n;
always @(posedge clk_a or negedge combined_n)
    if (!combined_n) q <= 0;
    else q <= d;""", RESETS), A),
    "gated": (design("""reg enable;
always @(posedge clk_a) enable <= d;
wire gated_clk = clk_b & enable;
always @(posedge gated_clk) q <= ~q;"""), AB),
    "generated": (design(DIVIDER, SINGLE), DIV),
    "div_async": (design(DIVIDER, SINGLE), DIV + "set_clock_groups -asynchronous -group {A} -group {DIV}\n"),
    "div_data": (design(DIVIDER.replace("div <= ~div", "div <= d"), SINGLE), DIV),
    "div_wrong": (design(DIVIDER.replace("posedge clk_a", "posedge clk_b")), DIV + B),
    "external": (design("always @(posedge clk_b) q <= d;"), A + B),
    "external_braced": (design("always @(posedge clk_b) q <= d;"),
                        A.replace("-clock A", "-clock [get_clocks {A}]") + B),
    "virtual": (design("always @(posedge clk_b) q <= d;", "input clk_b, d, output reg q"),
                A.replace(" [get_ports clk_a]", "") + B),
    "level_no_groups": (design(SYNC), A + B),
    "level_partial": (design(SYNC), A),
    "level_exclusive": (design(SYNC), AB.replace("-asynchronous", "-logically_exclusive")),
    "missing_sdc": (design(DIRECT), None),
    "wrong_clock": (design(DIRECT), AB.replace("clk_b", "typo")),
    "clock_alias": (design(DIRECT), A.replace(" A ", " clk_b ")),
    "no_groups": (design(DIRECT), A + B),
    "untyped_input": (design("always @(posedge clk_a) q <= d;", SINGLE), A.split("set_input_delay")[0]),
}
CASES["generated_related"] = CASES["generated"]
for name, outputs, extra in (
    ("reset_bypass", ", bypass", ""),
    ("two_bypasses", ", bypass, other", """always @(posedge clk_a or negedge rst_n)
    if (!rst_n) other <= 0;
    else other <= ~d;"""),
):
    synced, _ = CASES["reset_sync"]
    rtl = synced.replace("output reg q", "output reg q" + outputs)
    CASES[name] = (rtl.replace("endmodule", f"""always @(posedge clk_a or negedge rst_n)
    if (!rst_n) bypass <= 0;
    else bypass <= d;
{extra}
endmodule"""), A)

pulse, _ = CASES["pulse"]
CASES["falling"] = (pulse.replace("d & ~prev", "prev && !d"), AB)
CASES["pulse_slow"] = (pulse, AB.replace("period 4", "period 20"))
CASES["pulse_implicit"] = (pulse, A + B)
CASES["pulse_no_sdc"] = (pulse, None)
CASES["pulse_exclusive"] = (pulse, AB.replace("-asynchronous", "-logically_exclusive"))
CASES["pulse_unrelated"] = (
    pulse.replace("clk_a, clk_b, d", "clk_a, clk_b, d, en").replace("d & ~prev", "en & ~prev"),
    AB + "set_input_delay -clock A 1 [get_ports en]\n",
)

reset, _ = CASES["reset_bypass"]
CASES["reset_other_clk"] = (
    reset.replace("clk_a, d", "clk_a, clk_b, d").replace(
        "posedge clk_a or negedge rst_n)\n    if (!rst_n) bypass",
        "posedge clk_b or negedge rst_n)\n    if (!rst_n) bypass",
    ), AB,
)
CASES["reset_high"] = (
    reset.replace("negedge", "posedge").replace("!rst_n", "rst_n").replace("!released", "released")
    .replace("{released, meta} <= 0", "{released, meta} <= 3").replace("1'b1", "1'b0"), A,
)
CASES["release_high"] = (
    reset.replace("negedge released", "posedge released").replace("!released", "released")
    .replace("{released, meta} <= 0", "{released, meta} <= 3").replace("1'b1", "1'b0"), A,
)
CASES["release_low"] = (
    reset.replace("negedge rst_n", "posedge rst_n").replace("!rst_n", "rst_n"), A,
)
CASES["reset_vector"] = (
    reset.replace("reg meta, released;", "reg [1:0] chain;\nwire released = chain[1];")
    .replace("{released, meta}", "chain").replace("{meta, 1'b1}", "{chain[0], 1'b1}"), A,
)
CASES["reset_no_tail"] = (
    reset.replace("negedge released", "negedge rst_n").replace("!released", "!rst_n")
    .replace("q <= d", "q <= released"), A,
)
CASES["reset_three"] = (
    reset.replace("reg meta, released;", "reg meta, mid, released;")
    .replace("{released, meta}", "{released, mid, meta}").replace("{meta, 1'b1}", "{mid, meta, 1'b1}"), A,
)


CASES["scope_limits"] = (
    design("macro u0(.clk(clk_a), .d(d), .q(q));", "input clk_a, d, output wire q")
    + "(* blackbox *) module macro(input clk, d, output q); endmodule\n",
    A + "set_clock_uncertainty 0.5 [get_clocks A]\n",
)


def review(base: Path, name: str, rtl: str, sdc: str | None) -> tuple[int, dict]:
    source = base / f"{name}.sv"
    source.write_text(rtl, encoding="utf-8")
    subprocess.run(
        ["ecc-fe", "init", name, "--kind", "rtl", "--top", "top", "--rtl", str(source), "--plain"],
        cwd=base, check=True, stdout=subprocess.PIPE, text=True,
    )
    project = base / name
    command = ["ecc-fe", "run", "--to", "review", "--run-id", "check", "--plain"]
    if sdc is not None:
        (project / "design.sdc").write_text(sdc, encoding="utf-8")
        command.extend(["--set", "review.sdc=design.sdc"])
    if name == "generated_related":
        command.extend(["--set", 'review.sync_groups=["A,DIV"]'])
    result = subprocess.run(command, cwd=project, capture_output=True, text=True)
    report = project / "runs/check/review_fe/report/rtl_review.json"
    if not report.is_file():
        raise RuntimeError(f"{name}: {result.stdout}\n{result.stderr}")
    return result.returncode, json.loads(report.read_text(encoding="utf-8"))


# Baseline for clockcross 0.1.0 (including Review's structural warnings) and
# rtl-buddy-cdc 0.8.2. Report any change, including improvements to known gaps.
PRIMARY = {
    "direct": {"CDC-UNSYNC"},
    "reconvergence": {"CDC-BUS", "CDC-FANOUT"},
    "raw_reset": {"RST-UNSYNC"},
    "reset_domains": {"RDC-CROSS", "RST-UNSYNC"},
    "reset_logic": {"RDC-RESET-LOGIC", "RST-UNSYNC"},
    "gated": {"CLK-GATE"},
    "div_async": {"CDC-UNSYNC"},
    "div_data": {"CDC-UNSYNC"},
    "div_wrong": {"CDC-UNSYNC"},
    "external": {"CDC-UNSYNC"},
    "external_braced": {"CDC-UNSYNC"},
    "virtual": {"CDC-UNSYNC"},
    "missing_sdc": {"CDC-UNSYNC"},
    "wrong_clock": {"CDC-UNSYNC"},
    "no_groups": {"CDC-UNSYNC"},
    "pulse": {"CDC-PULSE-WIDTH"},
    "falling": {"CDC-PULSE-WIDTH"},
    "pulse_no_sdc": {"CDC-PULSE-WIDTH"},
    "pulse_implicit": {"CDC-PULSE-WIDTH"},
    "reset_bypass": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "two_bypasses": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "reset_high": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "release_high": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "release_low": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "reset_vector": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "reset_three": {"RST-UNSYNC", "RDC-RESET-BYPASS"},
    "reset_other_clk": {"CDC-UNSYNC", "RST-UNSYNC"},
    "reset_no_tail": {"RST-UNSYNC"},
}
ADVISORY = {
    "direct": {"CDC-001"},
    "opposite_edge": {"CDC-016"},
    "bus": {"CDC-004"},
    "registered_pulse": {"CDC-009"},
    "reconvergence": {"CDC-005"},
    "reset_logic": {"RDC-005"},
    "gated": {"CDC-010"},
    "wrong_clock": {"CDC-001", "CDC-021"},
    "clock_alias": {"CDC-021"},
    "level_partial": {"CDC-021"},
    "untyped_input": {"CDC-011"},
    "two_bypasses": {"RDC-008"},
    "release_high": {"RDC-007"},
    "release_low": {"RDC-007"},
    "reset_other_clk": {"CDC-001"},
}
BLOCKING = {
    "direct", "reconvergence", "reset_domains", "missing_sdc", "wrong_clock", "no_groups",
    "div_async", "div_data", "div_wrong", "external", "external_braced", "virtual", "reset_other_clk",
}
# A synchronized path can expose an omitted relationship without blocking Review.
CONSERVATIVE_PAIRS = {
    "pulse_implicit": [["A", "B"]],
    "level_no_groups": [["A", "B"]], "no_groups": [["A", "B"]],
    "external": [["A", "B"]], "virtual": [["A", "B"]],
    "external_braced": [["A", "B"]],
    "div_wrong": [["A", "DIV"]], "div_data": [["A", "DIV"]],
}
LIMITS = {
    "no_groups": "only the conservative Clockcross pass detects this crossing",
}


def main() -> None:
    failures = []
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Keep all reports in this new directory")
    args = parser.parse_args()
    if args.output:
        args.output.mkdir()
    with (nullcontext(args.output) if args.output else tempfile.TemporaryDirectory()) as directory:
        for name, (rtl, sdc) in CASES.items():
            code, report = review(Path(directory).resolve(), name, rtl, sdc)
            buddy = report["rtl_buddy_cdc"]
            primary = {
                item["evidence"]["rule"] for item in report["issues"]
                if item["origin"] in {"clockcross", "ecc_fe_cdc", "ecc_fe_rdc"}
            }
            advisory = {item["rule_id"] for item in buddy.get("violations", [])}
            expected = "violations" if name in ADVISORY else "completed"
            if sdc is None:
                expected = "skipped"
            elif name in {"wrong_clock", "level_partial", "clock_alias"}:
                expected = "partial"
            actual = (code, report["clockcross"]["status"], primary, buddy["status"], advisory)
            target = (
                int(name in BLOCKING), "violations" if name in BLOCKING else "completed",
                PRIMARY.get(name, set()), expected, ADVISORY.get(name, set()),
            )
            for rule, endpoint in (("CDC-PULSE-WIDTH", "meta"), ("RDC-RESET-BYPASS", "bypass")):
                if rule not in PRIMARY.get(name, set()):
                    continue
                warnings = [i for i in report["issues"] if i.get("evidence", {}).get("rule") == rule]
                endpoints = sorted(i["evidence"]["endpoint"] for i in warnings)
                wanted = [endpoint, "other"] if name == "two_bypasses" else [endpoint]
                if endpoints != wanted or report["summary"]["status"] != "needs_attention":
                    failures.append(f"{name}: expected alerts for {wanted}, got {endpoints}")
                for issue in warnings:
                    if issue["severity"] != "warning" or not issue["line"] or Path(issue["source"]).stem != name:
                        failures.append(f"{name}: missing source warning {issue}")
            coverage = report["clockcross"].get("constraints", {})
            if name == "clock_alias":
                target = (1, "failed", set(), expected, ADVISORY[name])
                if coverage.get("status") != "incomplete" or "collides" not in report["clockcross"].get("reason", ""):
                    failures.append(f"{name}: expected an ambiguous clock error, got {coverage}")
            pairs = CONSERVATIVE_PAIRS.get(name, [])
            if coverage.get("conservative_only_pairs") != pairs:
                failures.append(f"{name}: expected extra clock pairs {pairs}, got {coverage}")
            if pairs or name in {"level_partial", "wrong_clock"}:
                if coverage.get("status") != "needs_review" or report["summary"]["status"] != "needs_attention":
                    failures.append(f"{name}: missing clock constraint warning {coverage}")
            if name == "level_partial" and coverage.get("undeclared_domains") != ["clk_b"]:
                failures.append(f"{name}: missing undeclared clock {coverage}")
            if name == "generated" and not coverage.get("verified_dividers"):
                failures.append(f"{name}: missing divider evidence {coverage}")
            if name in {"generated", "level", "level_exclusive"} and coverage.get("status") != "checked":
                failures.append(f"{name}: unexpected coverage warning {coverage}")
            limits = report["clockcross"].get("analysis_limits", {})
            boxes = limits.get("blackbox_instances")
            if name == "scope_limits":
                if not boxes or [(box["instance"], box["module"], box["line"]) for box in boxes] != [
                    ("u0", "macro", 2),
                ]:
                    failures.append(f"{name}: missing opaque instance with source location: {boxes}")
                if not any("set_clock_uncertainty" in note for note in limits.get("ignored_constraint_notes", [])):
                    failures.append(f"{name}: missing skipped constraint note: {limits}")
                if report["summary"]["status"] != "needs_attention":
                    failures.append(f"{name}: report should flag incomplete coverage for review")
            elif boxes != []:
                failures.append(f"{name}: unexpected opaque instances: {boxes}")
            print(name, *actual, LIMITS.get(name, ""), flush=True)
            if actual != target:
                failures.append(f"{name}: expected {target}, got {actual}")
    if failures:
        raise SystemExit("\n".join(failures))
    print(f"{len(CASES)} cases matched the regression baseline")


if __name__ == "__main__":
    main()
