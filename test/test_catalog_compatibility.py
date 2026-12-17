#!/usr/bin/env python
"""Catalog compatibility matrix tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fecompiler.application import sim_config
from fecompiler.catalog.registry import catalog_payload, validate_frontend_config
from fecompiler.cli.workspace import (
    WorkspaceCliError,
    _validate_workspace_test_suite_supported,
    _workspace_supported_test_suites,
)
from fecompiler.cpu.registry import get_cpu_wrapper
from fecompiler.tools.common.sv_module import module_port_contract
from fecompiler.tools.verilator.programs import _apply_cpu_program_build_env
from fecompiler.tools.verilator.sim_settings import _sim_difftest_supported, _sim_run_args, sim_cpp_sources


def _compatibility_by_pair() -> dict[tuple[str, str], dict]:
    payload = catalog_payload()
    return {
        (str(item["core_id"]), str(item["soc_harness_id"])): item
        for item in payload["compatibility"]
    }


def _custom_filelist_core() -> dict:
    return next(item for item in catalog_payload()["cores"] if item["id"] == "custom-filelist")


def _custom_top_source(
    ports: list[str] | None = None,
    module_name: str = "cpu_top",
) -> str:
    core = _custom_filelist_core()
    selected_ports = ports or list(core["required_cpu_top_ports"])
    contract = {str(port["name"]): port for port in core["required_cpu_top_port_contract"]}
    port_lines = []
    for name in selected_ports:
        port = contract.get(name, {"direction": "input", "width": 1})
        width = int(port["width"])
        packed = f" [{width - 1}:0]" if width > 1 else ""
        port_lines.append(f"  {port['direction']}{packed} {name}")
    return f"module {module_name}(\n" + ",\n".join(port_lines) + "\n);\nendmodule\n"


def test_catalog_payload_includes_full_cpu_soc_compatibility_matrix():
    payload = catalog_payload()
    assert len(payload["cores"]) == 10
    assert [item["id"] for item in payload["soc_harnesses"]] == ["ysyx-am-soc"]
    assert len(payload["compatibility"]) == len(payload["cores"]) * len(payload["soc_harnesses"])


def test_custom_cpu_entry_exposes_only_the_cpu_top_contract():
    cores = catalog_payload()["cores"]
    custom = next(item for item in cores if item["id"] == "custom-filelist")

    assert custom["name"] == "My CPU Top"
    assert custom["required_cpu_top_module"] == "cpu_top"
    assert "standard-cpu-filelist" not in {item["id"] for item in cores}


def test_stable_custom_filelist_combination_supports_declared_suites(tmp_path):
    item = _compatibility_by_pair()[("custom-filelist", "ysyx-am-soc")]
    assert item["can_create_workspace"] is True
    assert item["support_level"] == "supported"
    assert item["status"] == "requires_filelist"
    assert item["requires_cpu_filelist"] is True
    assert item["supported_test_suites"] == ["smoke", "cpu-tests", "coremark"]

    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_custom_top_source(), encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "coremark",
        "cpu_filelist": str(user_filelist),
    })
    assert result.ok is True
    assert result.normalized["core_sim_coremark_use_difftest"] is False
    assert result.normalized["cpu_supports_difftest"] is False
    assert result.normalized["required_cpu_top_module"] == "cpu_top"
    assert result.normalized["cpu_wrapper_top"] == "cpu_top"
    assert "cpu_wrapper_generation" not in result.normalized
    assert len(result.normalized["required_cpu_top_ports"]) == 61
    assert len(result.normalized["required_cpu_top_port_contract"]) == 61
    assert result.normalized["required_cpu_reset_vector"] == "0x20000000"
    assert result.normalized["soc_cpu_reset_vector"] == "0x20000000"
    assert result.normalized["core_sim_program_link_base"] == "0x20000000"
    assert result.normalized["core_sim_compile_march"] == "rv32i_zicsr"
    assert result.normalized["core_sim_compile_mabi"] == "ilp32"
    assert result.normalized["soc_bootloader_payload_link_base"] == "0x80000000"


def test_custom_filelist_requires_cpu_top(tmp_path):
    cpu_top = tmp_path / "wrong_cpu_top.sv"
    cpu_top.write_text("module wrong_cpu_top(); endmodule\n", encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("wrong_cpu_top.sv\n", encoding="utf-8")
    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
    })

    assert result.ok is False
    assert any(issue.code == "cpu_top_module_not_found" for issue in result.issues)


def test_custom_filelist_accepts_configured_cpu_top_module(tmp_path):
    module_name = "ysyx_00000000"
    cpu_top = tmp_path / f"{module_name}.sv"
    cpu_top.write_text(_custom_top_source(module_name=module_name), encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text(f"{cpu_top.name}\n", encoding="utf-8")

    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
        "cpu_top_module": module_name,
    })

    assert result.ok is True
    assert result.normalized["cpu_top_module"] == module_name
    assert result.normalized["required_cpu_top_module"] == module_name
    assert result.normalized["cpu_wrapper_top"] == module_name


@pytest.mark.parametrize(
    "module_name",
    ["bad-name", "1cpu", "cpu top", "module", "always_ff"],
)
def test_custom_filelist_rejects_invalid_cpu_top_identifier(tmp_path, module_name):
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_custom_top_source(), encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("cpu_top.sv\n", encoding="utf-8")

    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "cpu_filelist": str(user_filelist),
        "cpu_top_module": module_name,
    })

    assert result.ok is False
    assert any(issue.code == "invalid_cpu_top_module" for issue in result.issues)


def test_builtin_core_rejects_cpu_top_module_override():
    result = validate_frontend_config({
        "core_id": "picorv32",
        "cpu_top_module": "ysyx_00000000",
    })

    assert result.ok is False
    assert any(
        issue.code == "builtin_core_does_not_accept_cpu_top_module"
        for issue in result.issues
    )


def test_custom_filelist_requires_cpu_top_ports(tmp_path):
    required_ports = list(_custom_filelist_core()["required_cpu_top_ports"])
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_custom_top_source(required_ports[:-1] + ["unexpected_port"]), encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
    })

    assert result.ok is False
    assert any(issue.code == "cpu_top_ports_mismatch" for issue in result.issues)


def _validate_custom_top(tmp_path, source: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(source, encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    return validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
    })


def _with_ports(source: str, *lines: str) -> str:
    return source.replace("\n);\n", "".join(f",\n  {line}" for line in lines) + "\n);\n", 1)


def test_custom_filelist_accepts_outputs_beyond_the_interface_and_names_them(tmp_path):
    plain = _validate_custom_top(tmp_path / "plain", _custom_top_source())
    result = _validate_custom_top(
        tmp_path / "extra",
        _with_ports(_custom_top_source(), "output io_master_awlock", "output [3:0] io_master_awcache"),
    )

    assert result.ok is True
    # A note about the user's CPU, not a weaker kind of support.
    assert result.support_level == plain.support_level
    assert result.summary == plain.summary
    [issue] = [issue for issue in result.issues if issue.code == "cpu_top_outputs_unconnected"]
    assert issue.severity == "warning"
    assert "io_master_awlock, io_master_awcache" in issue.message
    assert "leaves them unconnected" in issue.message


def test_custom_filelist_rejects_inputs_beyond_the_interface(tmp_path):
    result = _validate_custom_top(
        tmp_path,
        _with_ports(_custom_top_source(), "output io_master_awlock", "input io_slave_awlock"),
    )

    assert result.ok is False
    [issue] = [issue for issue in result.issues if issue.code == "cpu_top_ports_mismatch"]
    assert "extra ports the SoC socket would leave undriven: io_slave_awlock" in issue.message
    # Only the inputs are what is wrong.
    assert "io_master_awlock" not in issue.message


def test_extra_outputs_do_not_hide_a_wrong_required_port(tmp_path):
    source = _custom_top_source().replace(
        "output [31:0] io_master_awaddr", "output [15:0] io_master_awaddr"
    )
    result = _validate_custom_top(tmp_path, _with_ports(source, "output io_master_awlock"))

    assert result.ok is False
    assert any(issue.code == "cpu_top_port_contract_mismatch" for issue in result.issues)


@pytest.mark.parametrize(
    "before,after",
    [
        ("output [31:0] io_master_awaddr", "input [31:0] io_master_awaddr"),
        ("output [31:0] io_master_awaddr", "output [15:0] io_master_awaddr"),
    ],
)
def test_custom_filelist_rejects_wrong_cpu_top_direction_or_width(tmp_path, before, after):
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_custom_top_source().replace(before, after), encoding="utf-8")
    user_filelist = tmp_path / "filelist.f"
    user_filelist.write_text("cpu_top.sv\n", encoding="utf-8")

    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
    })

    assert result.ok is False
    assert any(issue.code == "cpu_top_port_contract_mismatch" for issue in result.issues)


def test_shipped_ysyx_00000000_top_matches_structured_port_contract():
    filelist = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "ysyx_00000000"
        / "filelist.cpu.f"
    )

    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(filelist),
        "cpu_top_module": "ysyx_00000000",
    })

    assert result.ok is True
    assert result.normalized["cpu_supports_difftest"] is True
    assert result.normalized["difftest_supported"] is True
    assert result.normalized["soc_isa"] == ["rv32"]


@pytest.mark.parametrize("cpu", ["picorv32", "ibex"])
def test_optional_rvfi_monitor_on_ysyx_soc(cpu):
    filelist = Path(__file__).resolve().parents[1] / f"fecompiler/adapters/{cpu}/filelist.rvfi.f"
    result = validate_frontend_config({
        "cpu_filelist": str(filelist), "cpu_top_module": f"ecos_{cpu}_cpu_wrapper",
        "soc_harness_id": "ysyx-am-soc",
    })
    assert result.ok and result.normalized["difftest_supported"]
    assert _sim_difftest_supported(result.normalized)
    default = validate_frontend_config({"core_id": cpu})
    assert default.ok and not default.normalized["difftest_supported"]


def _install_adapter(root: Path, **overrides):
    root.mkdir()
    entry = {
        "id": "new-rv", "name": "New RV", "isa": ["rv32i"],
        "integration_level": "sim_ready", "status": "experimental",
        "cpu_wrapper_top": "cpu_top", "cpu_wrapper_contract": "ecos-cpu-wrapper-v1",
        "cpu_socket_contract": "ysyx-axi-cpu-socket-v1", "cpu_reset_vector": "0x20000000",
        "cpu_filelist": "cpu.f", "sim_program_entry_offset": "0x40",
        "supports_difftest": True, "supported_test_suites": ["smoke", "cpu-tests"],
        **overrides,
    }
    (root / "catalog.json").write_text(json.dumps(entry))
    (root / "cpu.f").write_text("+define+ECOS_DIFFTEST\ncpu.sv\n")
    (root / "cpu.sv").write_text(
        'module cpu_top; import "DPI-C" function int difftest_step(); endmodule\n'
    )


@pytest.mark.parametrize("core_id", ["new-rv", "picorv32"])
def test_adapter_drives_both_sim_layers_and_rechecks_rtl(tmp_path, monkeypatch, core_id):
    root = tmp_path / "adapter"
    _install_adapter(root, id=core_id)
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(root))
    result = validate_frontend_config({"core_id": core_id})
    assert result.ok and result.normalized["difftest_supported"]
    assert result.normalized["cpu_isa"] == ["rv32i"]
    ws = dict(result.normalized, sim_soc_root=str(tmp_path),
              sim_cpp_sources=["difftest_stub.cpp"], sim_run_args=["--diff", "--ref=model.so"])
    assert sim_config._adapt_sim_cpp_sources_for_cpu(ws, ws["sim_cpp_sources"]) == ["difftest.cpp"]
    assert sim_cpp_sources(ws) == ["difftest.cpp"]
    assert "--diff" in sim_config._default_cpu_tests_run_args(ws)
    assert _sim_run_args(ws) == ws["sim_run_args"]
    assert _workspace_supported_test_suites({"frontend_core_id": core_id}) == ["smoke", "cpu-tests"]
    env = {}
    _apply_cpu_program_build_env(ws, env, [])
    assert env == {"SOC_PROGRAM_ENTRY_OFFSET": "0x40"}
    # The workspace still has the original true flag after the RTL changes.
    (root / "cpu.sv").write_text("module cpu_top; endmodule\n")
    assert not validate_frontend_config({"core_id": core_id}).normalized["difftest_supported"]
    assert not sim_config._supports_difftest(ws)
    assert _sim_run_args(ws) == []
    assert sim_cpp_sources(ws) == ["difftest_stub.cpp"]


def test_switching_resource_roots_reloads_the_same_adapter_id(tmp_path, monkeypatch):
    for name, supported in (("first", True), ("second", False)):
        root = tmp_path / name
        _install_adapter(root, supports_difftest=supported)
        monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(root))
        ws = {"cpu_wrapper_id": "new-rv", "cpu_supports_difftest": True}
        assert _sim_difftest_supported(ws) is supported
        assert sim_config._supports_difftest(ws) is supported


@pytest.mark.parametrize("override,code", [
    ({"isa": ["rv64im"]}, "isa_not_compatible"),
    ({"cpu_socket_contract": "other"}, "socket_not_compatible"),
    ({"cpu_reset_vector": "0x0"}, "reset_vector_not_compatible"),
    ({"sim_program_entry_offset": "-1"}, "invalid_program_entry_offset"),
])
def test_invalid_adapter_cannot_claim_ysyx_difftest(tmp_path, monkeypatch, override, code):
    root = tmp_path / "adapter"
    _install_adapter(root, **override)
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(root))
    result = validate_frontend_config({"core_id": "new-rv"})
    assert not result.ok and code in {issue.code for issue in result.issues}
    assert not result.normalized["difftest_supported"]
    assert not _sim_difftest_supported(result.normalized)


@pytest.mark.parametrize("update", [
    {"cpu_wrapper_id": "unknown"}, {"cpu_wrapper_id": "ibex"},
    {"soc_supports_difftest": "false"}, {"soc_wrapper_id": "unknown"},
    {"cpu_supports_difftest": False}, {"frontend_design_kind": "generic_rtl"},
])
def test_workspace_flag_cannot_force_difftest_without_support(update):
    ws = {
        "frontend_core_id": "custom-filelist", "cpu_supports_difftest": True,
        "sim_run_args": ["--diff", "--ref", "ref.so", "--diff-image-offset=0x100",
                         "--diff-reset-vector", "0x80000000", "--max-cycles", "25"],
        "sim_cpp_sources": ["main.cpp", "difftest.cpp"], **update,
    }
    assert not sim_config._supports_difftest(ws)
    assert not _sim_difftest_supported(ws)
    assert _sim_run_args(ws) == ["--max-cycles", "25"]
    assert sim_cpp_sources(ws) == ["main.cpp", "difftest_stub.cpp"]


def test_soc_runtime_cannot_reenable_disabled_comparison(monkeypatch):
    ws = {"core_id": "custom-filelist", "cpu_supports_difftest": True, "soc_supports_difftest": False}
    monkeypatch.setattr(sim_config, "soc_runtime_options", lambda _: {
        "soc_supports_difftest": True, "sim_cpp_sources": ["difftest.cpp"],
    })
    ws["soc_harness_id"] = "ysyx-am-soc"
    sim_config._apply_default_soc_runtime_options(ws)
    assert ws["soc_supports_difftest"] is False
    assert ws["sim_cpp_sources"] == ["difftest_stub.cpp"]


def test_custom_filelist_difftest_define_requires_dpi_adapter(tmp_path):
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_custom_top_source(), encoding="utf-8")
    filelist = tmp_path / "filelist.cpu.f"
    filelist.write_text("+define+ECOS_DIFFTEST\ncpu_top.sv\n", encoding="utf-8")

    result = validate_frontend_config({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(filelist),
    })

    assert result.ok is True
    assert result.normalized["cpu_supports_difftest"] is False


def test_module_port_contract_supports_legacy_port_declarations():
    contract = module_port_contract(
        """
module cpu_top(clock, address);
  input clock;
  output [31:0] address;
endmodule
""",
        "cpu_top",
    )

    assert contract == [
        {"name": "clock", "direction": "input", "width": 1},
        {"name": "address", "direction": "output", "width": 32},
    ]


def test_experimental_open_cpu_combination_only_supports_cpu_smoke_tests():
    item = _compatibility_by_pair()[("picorv32", "ysyx-am-soc")]
    assert item["can_create_workspace"] is True
    assert item["support_level"] == "experimental"
    assert item["status"] == "experimental"
    assert item["supported_test_suites"] == ["smoke", "cpu-tests", "coremark"]

    result = validate_frontend_config({
        "core_id": "picorv32",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "smoke",
    })
    assert result.ok is True
    assert result.summary == (
        "PicoRV32 can run Smoke Tests on YSYX AM SoC Harness with experimental support."
    )


def test_builtin_catalog_cpu_rejects_user_filelist_override(tmp_path):
    user_filelist = tmp_path / "filelist.cpu.f"
    user_filelist.write_text("picorv32_user.v\n", encoding="utf-8")

    result = validate_frontend_config({
        "core_id": "picorv32",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(user_filelist),
    })

    assert result.ok is False
    assert any(issue.code == "builtin_core_does_not_accept_cpu_filelist" for issue in result.issues)
    assert result.normalized["core_cpu_filelist"].endswith("fecompiler/adapters/picorv32/filelist.cpu.f")
    assert result.normalized["cpu_filelist"].endswith("fecompiler/adapters/picorv32/filelist.cpu.f")


def test_selected_catalog_cpu_rejects_missing_user_filelist(tmp_path):
    missing = tmp_path / "missing.f"

    result = validate_frontend_config({
        "core_id": "picorv32",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(missing),
    })

    assert result.ok is False
    assert any(issue.code == "cpu_filelist_not_found" for issue in result.issues)


def test_darkriscv_adapter_is_not_marked_cpu_test_ready_until_sim_handshake_is_fixed():
    item = _compatibility_by_pair()[("darkriscv", "ysyx-am-soc")]
    assert item["can_create_workspace"] is False
    assert item["support_level"] == "unsupported"
    assert item["status"] == "needs_cpu_adapter"
    assert item["supported_test_suites"] == []

    result = validate_frontend_config({
        "core_id": "darkriscv",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
    })
    assert result.ok is False
    assert result.support_level == "unsupported"
    assert any(issue.code == "core_sim_adapter_not_implemented" for issue in result.issues)
    assert any(issue.code == "combination_test_suite_not_supported" for issue in result.issues)
    assert result.normalized["core_cpu_filelist"].endswith("fecompiler/adapters/darkriscv/filelist.cpu.f")
    assert result.normalized["core_sim_program_link_base"] == "0x0"
    assert get_cpu_wrapper("darkriscv").sim_ready is False


def test_darkriscv_legacy_workspace_does_not_inherit_soc_cpu_tests():
    workspace = {
        "cpu_wrapper_id": "darkriscv",
        "soc_wrapper_id": "ysyx-am-soc",
    }

    assert _workspace_supported_test_suites(workspace) == []
    with pytest.raises(WorkspaceCliError):
        _validate_workspace_test_suite_supported(workspace, "cpu-tests")


def test_cva6_adapter_can_create_basic_cpu_test_workspace():
    matrix = _compatibility_by_pair()
    item = matrix[("cva6", "ysyx-am-soc")]
    assert item["can_create_workspace"] is True
    assert item["support_level"] == "experimental"
    assert item["status"] == "experimental"
    assert item["supported_test_suites"] == ["smoke", "cpu-tests"]

    result = validate_frontend_config({
        "core_id": "cva6",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
    })
    assert result.ok is True
    assert result.support_level == "experimental"
    assert result.normalized["core_cpu_filelist"].endswith("fecompiler/adapters/cva6/filelist.cpu.f")
    assert result.normalized["cpu_wrapper_top"] == "cpu_top"

    coremark = validate_frontend_config({
        "core_id": "cva6",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "coremark",
    })
    assert coremark.ok is False
    assert any(issue.code == "combination_test_suite_not_supported" for issue in coremark.issues)


def test_vexriscv_adapter_can_create_basic_cpu_test_workspace():
    item = _compatibility_by_pair()[("vexriscv", "ysyx-am-soc")]
    assert item["can_create_workspace"] is True
    assert item["support_level"] == "experimental"
    assert item["status"] == "experimental"
    assert item["supported_test_suites"] == ["smoke", "cpu-tests", "coremark"]

    result = validate_frontend_config({
        "core_id": "vexriscv",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
    })
    assert result.ok is True
    assert result.support_level == "experimental"
    assert result.normalized["core_cpu_filelist"].endswith("fecompiler/adapters/vexriscv/filelist.cpu.f")
    assert result.normalized["cpu_wrapper_top"] == "cpu_top"
    assert result.normalized["core_sim_compile_march"] == "rv32i_zicsr"
    assert result.normalized["core_sim_coremark_has_float"] is False


def test_removed_placeholder_soc_profiles_are_not_exposed():
    payload = catalog_payload()
    removed_ids = {
        "ysyx-am-soc-alt",
        "ysyx-am-soc-extended",
        "minimal-riscv-soc",
        "corev-mini-soc",
        "femtorv-mini-soc",
        "darksocv",
        "ibex-demo-system",
        "litex-vexriscv-soc",
        "neorv32-soc",
        "opentitan-earlgrey",
        "swervolf",
    }
    exposed_ids = {str(item["id"]) for item in payload["soc_harnesses"]}

    assert exposed_ids == {"ysyx-am-soc"}
    assert not (removed_ids & exposed_ids)
