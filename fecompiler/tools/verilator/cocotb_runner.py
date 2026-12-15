"""Run in the Python environment reported by cocotb-config, outside ECC-FE."""

import json
import os
import re
import shutil
import sys
from pathlib import Path


def main():
    job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    # OSS CAD Suite's Python launcher prepends its own tools to PATH.
    verilator = Path(job["verilator"])
    os.environ["PATH"] = str(verilator.parent) + os.pathsep + os.environ["PATH"]
    selected = shutil.which("verilator")
    if not selected or not verilator.samefile(selected):
        raise RuntimeError(f"cannot select the requested Verilator: {verilator}")

    from cocotb_tools.runner import get_runner

    runner = get_runner("verilator")
    common = dict(hdl_toplevel=job["top"], build_dir=job["build"], waves=job["waves"])
    if "sources" in job:
        runner.build(
            **common, sources=job["sources"], build_args=job["args"],
            timescale=("1ns", "1ps"),
        )
        return

    script = Path(job["file"])
    sys.path.insert(0, str(script.parent))
    runner.test(
        **common, hdl_toplevel_lang="verilog", test_module=script.stem,
        test_filter="^" + re.escape(f"{script.stem}.{job['test']}") + "$",
        seed=job["seed"], plusargs=job["plusargs"],
        test_dir=Path.cwd(), results_xml=str(Path.cwd() / "results.xml"),
    )


if __name__ == "__main__":
    main()
