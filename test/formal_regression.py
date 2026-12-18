"""Check protocol results and strict handoff using the installed ECC-FE CLI."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from stimulus_regression import cli

FIXTURES = Path(__file__).with_name("cdc_protocols").resolve()


def project(root, top):
    path = root / top
    clock = ["--clock", "src_clk"] if top == "bridge" else []
    cli("init", str(path), "--kind", "rtl", "--top", top, "--rtl", str(FIXTURES / f"{top}.sv"), *clock)
    suite = json.loads((FIXTURES / f"{top}.json").read_text())
    for job in suite["formal"]:
        job["config"] = str(FIXTURES / job["config"])
    names = [job["name"] for job in suite["formal"]]
    with (path / "ecc-fe.toml").open("a") as stream:
        stream.write(f"\n[handoff]\nrequire_strict = true\nrequired_cases = {json.dumps(names)}\n")
    return path, suite


def check(path, suite, task, expected, *, fault=0, rejected=False):
    suite["formal"][0]["task"] = task
    suite["formal"][1]["task"] = f"{task}_reach" if fault else "reach"
    manifest = path / f"{task}.json"
    manifest.write_text(json.dumps(suite))
    options = ["--project", str(path), "--run-id", task]
    flags = ["testbench.strict=true", f"testbench.suite={manifest}"]
    if path.name == "bridge":
        flags.append(f"review.sdc={FIXTURES / 'bridge.sdc'}")
    if fault:
        flags.append(f'design.parameters=["FAULT={fault}"]')
    fail = "verification" if rejected or fault else ""
    rows = cli("run", *options, *(arg for flag in flags for arg in ("--set", flag)), fail=fail)
    step = next(row for row in rows if row.get("step") == "sim" and row["kind"] == "step")
    report = path / "runs" / task / "sim_verilator/report"
    case, reach = json.loads((report / "cases.json").read_text())["cases"]
    assert step["formal_results"] == {case["name"]: expected, reach["name"]: "reached"}, step
    assert reach["ok"] and not reach["formal_evidence"]["gaps"], reach
    assert case["ok"] == (not fail), case
    if fault:
        assert case["returncode"] == 0 and case["formal_status"] == "FAIL", case
        assert case["waves"] and not case["formal_evidence"]["gaps"], case
    if rejected:
        assert case["formal_status"] == "PASS" and case["status"] == "unverified", case
    result = cli("handoff", *options, fail=fail)
    handoff = path / "handoff" / task / "handoff.json"
    if fail:
        assert not handoff.exists(), result
    else:
        data = json.loads(handoff.read_text())
        assert data["flow"]["status"] == "complete" and data["standalone_check"]["status"] == "pass"
        assert len(data["rtl"]["files"]) == 1 and not data["rtl"]["headers"]
    print(task, step["formal_results"], "handoff blocked" if fail else "handoff complete", flush=True)
    return case["formal_evidence"]


def main():
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-formal-"))
    print(root, flush=True)
    path, suite = project(root, "arbiter")
    check(path, suite, "safety", "proven")
    bad = check(path, suite, "double", "counterexample", fault=1)
    assert bad["observations"][0]["name"] == "arbiter_top.exclusive"
    path, suite = project(root, "bridge")
    good = check(path, suite, "good", "bounded_pass")
    context = good["crossings"]
    assert context["clock_groups"] == [["DST"], ["SRC"]] and len(context["links"]) == 5
    assert all(link["matches"] for link in context["links"])
    assert good["depth"] == 64 and good["counts"]["assert"] == 9
    bad = check(path, suite, "duplicate", "counterexample", fault=2)
    assert bad["observations"][0]["name"] == "formal_top.single_delivery"
    short = check(path, suite, "short", "inconclusive", rejected=True)
    assert short["depth"] == 8 and "required 64 steps from the initial state" in short["gaps"]


if __name__ == "__main__":
    main()
