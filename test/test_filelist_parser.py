from __future__ import annotations

from pathlib import Path

import pytest

from fecompiler.catalog import cpu_filelist_supports_difftest
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace
from fecompiler.tools.common.filelist import (
    filelist_tokens,
    is_rtl_path_token,
    parse_filelist,
    read_complete_filelist,
)
from fecompiler.tools.common.rtl_inputs import workspace_input_fingerprint
from fecompiler.tools.prepare.runner import PrepareStep


def _write(path: Path, text: str = "module m; endmodule\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_managed_resources(monkeypatch, tmp_path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)


def test_entries_options_and_comments(tmp_path) -> None:
    top = _write(tmp_path / "rtl" / "top.sv")
    core = _write(tmp_path / "rtl" / "core.v")
    header = _write(tmp_path / "rtl" / "defs.svh", "`define X 1\n")
    spaced = _write(tmp_path / "rtl" / "with space.sv")
    filelist = _write(
        tmp_path / "rtl" / "design.f",
        "\n".join(
            [
                "# a comment",
                "// another comment",
                "`ifdef IGNORED",
                "+incdir+include+../shared",
                "+define+SYNTHESIS+WIDTH=32",
                "top.sv core.v   # two entries on one line",
                "defs.svh",
                '"with space.sv"',
                "-y libdir -v lib.v +libext+.v",
                "notes.txt",
                "$ENV_PATH/skipped.sv",
                "",
            ]
        ),
    )

    parsed = parse_filelist(filelist)

    assert parsed.path == filelist
    assert parsed.filelists == (filelist,)
    assert parsed.files == (top, core, header, spaced)
    assert parsed.sources == (top, core, spaced)
    # A library file that is absent and a path with an undefined variable
    # are both reported, not skipped.
    assert parsed.missing == (
        tmp_path / "rtl" / "lib.v",
        Path("$ENV_PATH/skipped.sv"),
    )
    assert parsed.unsupported == ("notes.txt",)
    assert parsed.libdirs == (tmp_path / "rtl" / "libdir",)
    assert parsed.libexts == (".v",)
    assert parsed.incdirs == (tmp_path / "rtl" / "include", tmp_path / "shared")
    assert parsed.defines == ("SYNTHESIS", "WIDTH=32")


@pytest.mark.parametrize("option", ["-f nested/inner.f", "-F nested/inner.f", "-fnested/inner.f", "-Fnested/inner.f"])
def test_nested_filelists_resolve_relative_to_their_own_directory(tmp_path, option) -> None:
    inner_source = _write(tmp_path / "nested" / "inner.sv")
    inner = _write(tmp_path / "nested" / "inner.f", "+define+INNER\ninner.sv\n")
    outer_source = _write(tmp_path / "outer.sv")
    outer = _write(tmp_path / "outer.f", f"{option}\nouter.sv\n")

    parsed = parse_filelist(outer)

    assert parsed.filelists == (outer, inner)
    assert parsed.files == (inner_source, outer_source)
    assert parsed.defines == ("INNER",)
    assert parsed.missing == ()


def test_cycles_and_missing_entries_are_reported_not_raised(tmp_path) -> None:
    a = tmp_path / "a.f"
    b = tmp_path / "b.f"
    _write(a, "-f b.f\nabsent.sv\n-f gone.f\n")
    _write(b, "-f a.f\n")

    parsed = parse_filelist(a)

    assert parsed.filelists == (a, b)
    assert parsed.files == ()
    assert parsed.missing == (tmp_path / "absent.sv", tmp_path / "gone.f")
    assert parse_filelist(tmp_path / "nowhere.f").missing == (tmp_path / "nowhere.f",)


def test_token_helpers() -> None:
    assert filelist_tokens("  a.sv 'b c.v'  # trailing") == ["a.sv", "b c.v"]
    assert filelist_tokens("`include \"x.svh\"") == []
    assert filelist_tokens("a.sv 'unbalanced") == ["a.sv", "'unbalanced"]
    assert is_rtl_path_token("core.SV")
    assert is_rtl_path_token("defs.vh")
    assert not is_rtl_path_token("+incdir+x.v")
    assert not is_rtl_path_token("-fnested.v")
    assert not is_rtl_path_token("$ROOT/a.v")
    assert not is_rtl_path_token("readme.md")


def test_difftest_capability_reads_defines_through_nested_filelists(tmp_path) -> None:
    _write(
        tmp_path / "adapter.sv",
        'module adapter;\n  import "DPI-C" function int difftest_step();\nendmodule\n',
    )
    _write(tmp_path / "inner.f", "+define+ECOS_DIFFTEST\nadapter.sv\n")
    outer = _write(tmp_path / "outer.f", "-F inner.f\n")
    plain = _write(tmp_path / "plain.f", "adapter.sv\n")

    assert parse_filelist(outer).defines == ("ECOS_DIFFTEST",)
    assert cpu_filelist_supports_difftest(outer) is True
    assert cpu_filelist_supports_difftest(plain) is False


def _design(tmp_path: Path) -> Path:
    _write(tmp_path / "rtl" / "a.sv")
    _write(tmp_path / "rtl" / "b.v")
    _write(tmp_path / "rtl" / "pkg.svh", "`define P 1\n")
    _write(tmp_path / "sub" / "c.sv")
    _write(tmp_path / "sub" / "sub.f", "+incdir+inc\n+define+SUB=2\nc.sv\n")
    return _write(
        tmp_path / "rtl" / "top.f",
        "+incdir+include\n+define+TOP\na.sv b.v\npkg.svh\n-f../sub/sub.f\n",
    )


def test_prepare_reads_what_validation_reads(tmp_path) -> None:
    """Two entries on one line and an attached -f used to be dropped by prepare."""
    filelist = _design(tmp_path)

    shared = parse_filelist(filelist)
    prepared = PrepareStep._parse_sv_filelist(str(filelist))

    assert prepared["rtl_files"] == [
        tmp_path / "rtl" / "a.sv",
        tmp_path / "rtl" / "b.v",
        tmp_path / "sub" / "c.sv",
    ]
    assert prepared["rtl_files"] == list(shared.sources)
    assert prepared["incdirs"] == [tmp_path / "rtl" / "include", tmp_path / "sub" / "inc"]
    assert prepared["defines"] == ["TOP", "SUB=2"]
    assert tmp_path / "rtl" / "pkg.svh" in shared.files


def test_prepare_refuses_a_filelist_with_missing_entries(tmp_path) -> None:
    filelist = _design(tmp_path)
    (tmp_path / "sub" / "c.sv").unlink()

    with pytest.raises(FileNotFoundError, match="were not found: .*c.sv"):
        PrepareStep._parse_sv_filelist(str(filelist))
    with pytest.raises(FileNotFoundError, match="filelist not found"):
        read_complete_filelist(tmp_path / "absent.f")


def test_fingerprint_covers_nested_filelists_headers_and_every_entry(tmp_path) -> None:
    filelist = _design(tmp_path)
    workspace = {"cpu_filelist": str(filelist)}

    def fingerprint() -> str:
        return workspace_input_fingerprint(workspace)["cpu_filelist_content_sha256"]

    baseline = fingerprint()
    assert fingerprint() == baseline

    seen = {baseline}
    for changed in ("rtl/b.v", "rtl/pkg.svh", "sub/c.sv", "sub/sub.f"):
        path = tmp_path / changed
        path.write_text(path.read_text(encoding="utf-8") + "// edit\n", encoding="utf-8")
        current = fingerprint()
        assert current not in seen, changed
        seen.add(current)


@pytest.mark.parametrize("field", ["input_filelist", "cpu_filelist", "soc_filelist", "filelist"])
def test_fingerprint_follows_unlisted_headers_and_library_files(tmp_path, field):
    filelist = _write(tmp_path / "top.f", "+incdir+inc\n-y lib\n+libext+.rtl\ntop.sv\n")
    _write(tmp_path / "top.sv", '`include "outer.svh"\n// `include "unused.svh"\n')
    _write(tmp_path / "inc/outer.svh", '`include "sub/inner.svh"\n')
    nested = _write(tmp_path / "inc/sub/inner.svh", "`define OFFSET 1\n")
    library = _write(tmp_path / "lib/helper.rtl", '`include "width.svh"\n')
    width = _write(tmp_path / "inc/width.svh", "`define WIDTH 2\n")
    workspace = {"frontend_design_kind": "generic_rtl", field: str(filelist)}

    def fingerprint():
        return workspace_input_fingerprint(workspace)[f"{field}_content_sha256"]

    baseline = fingerprint()
    _write(tmp_path / "inc/unused.svh")
    _write(tmp_path / "lib/README.md")
    assert fingerprint() == baseline
    for path in (nested, library, width):
        original = path.read_text()
        path.write_text(original + "// edit\n")
        assert fingerprint() != baseline, path
        path.unlink()
        assert fingerprint() != baseline, path
        path.write_text(original)
        assert fingerprint() == baseline


@pytest.mark.parametrize("field", ["input_filelist", "cpu_filelist", "soc_filelist"])
def test_fingerprint_tracks_both_include_lookups_but_not_later_matches(tmp_path, field):
    filelist = _write(tmp_path / "top.f", "+incdir+first+last\nrtl/top.sv\n")
    _write(tmp_path / "rtl/top.sv", '`include "width.svh"\n')
    local = _write(tmp_path / "rtl/width.svh", "`define W 8\n")
    _write(tmp_path / "first/width.svh", '`include "config.svh"\n')
    nested = _write(tmp_path / "first/config.svh", "`define W 3\n")
    last = _write(tmp_path / "last/width.svh", "`define W 16\n")
    workspace = {"frontend_design_kind": "generic_rtl", field: str(filelist)}
    baseline = workspace_input_fingerprint(workspace)
    last.write_text("`define W 32\n")
    assert workspace_input_fingerprint(workspace) == baseline
    for path in (nested, local):
        original = path.read_text()
        path.write_text("`define W 6\n")
        assert workspace_input_fingerprint(workspace) != baseline, path
        path.write_text(original)
    nested.unlink()
    assert workspace_input_fingerprint(workspace) != baseline


def test_macro_include_tracks_candidates_only_in_search_directories(tmp_path):
    filelist = _write(tmp_path / "top.f", "+incdir+inc\nrtl/top.sv\n")
    _write(tmp_path / "rtl/top.sv", '`include "pick.svh"\n')
    _write(tmp_path / "inc/pick.svh", '`define HEADER "sub/config.svh"\n`include `HEADER\n')
    header = _write(tmp_path / "inc/sub/config.svh", "`define W 3\n")
    workspace = {"frontend_design_kind": "generic_rtl", "input_filelist": str(filelist)}
    baseline = workspace_input_fingerprint(workspace)
    _write(tmp_path / "other/config.svh")
    _write(tmp_path / "inc/README.md")
    assert workspace_input_fingerprint(workspace) == baseline
    header.write_text("`define W 4\n")
    assert workspace_input_fingerprint(workspace) != baseline


def test_include_text_in_a_string_is_not_a_dynamic_dependency(tmp_path):
    source = _write(tmp_path / "top.sv", 'module top; initial $display("say \\"`include\\""); endmodule\n')
    workspace = {"origin_verilog": str(source)}
    before = workspace_input_fingerprint(workspace)
    _write(tmp_path / "unrelated.svh")
    assert workspace_input_fingerprint(workspace) == before


def test_origin_verilog_fingerprint_tracks_local_include(tmp_path):
    source = _write(tmp_path / "top.sv", '`include "defs.svh"\n')
    workspace = {"origin_verilog": str(source)}
    missing = workspace_input_fingerprint(workspace)
    _write(tmp_path / "defs.svh", "`define OFFSET 1\n")
    assert workspace_input_fingerprint(workspace) != missing


@pytest.mark.parametrize("option", ["+incdir+", "-y "])
def test_fingerprint_tracks_resolved_directory_changes_in_nested_lists(tmp_path, monkeypatch, option):
    filelist = _write(tmp_path / "top.f", "-f sub.f\ntop.sv\n")
    _write(tmp_path / "sub.f", f"{option}$HDL_SEARCH\n")
    _write(tmp_path / "top.sv")
    workspace = {"frontend_design_kind": "generic_rtl", "input_filelist": str(filelist)}
    monkeypatch.setenv("HDL_SEARCH", "first")
    missing = workspace_input_fingerprint(workspace)
    (tmp_path / "first").mkdir()
    before = workspace_input_fingerprint(workspace)
    assert before != missing
    _write(tmp_path / "first/README.md")
    monkeypatch.setenv("HDL_SEARCH", "./first")
    assert workspace_input_fingerprint(workspace) == before
    (tmp_path / "next").mkdir()
    monkeypatch.setenv("HDL_SEARCH", "next")
    assert workspace_input_fingerprint(workspace) != before


@pytest.mark.parametrize("source,other", [("cpu", "soc"), ("soc", "cpu")])
def test_fingerprint_follows_includes_across_merged_filelists(tmp_path, source, other):
    workspace = {
        f"{source}_filelist": str(_write(tmp_path / "one.f", "src/top.sv\n")),
        f"{other}_filelist": str(_write(tmp_path / "two.f", "+incdir+inc\nrtl/helper.sv\n")),
    }
    _write(tmp_path / "src/top.sv", '`include "setup.svh"\n')
    _write(tmp_path / "inc/setup.svh", '`include "value.svh"\n')
    _write(tmp_path / "rtl/helper.sv")
    header = _write(tmp_path / "rtl/value.svh", "`define VALUE 1\n")
    before = workspace_input_fingerprint(workspace)
    _write(tmp_path / "inc/unrelated.svh")
    assert workspace_input_fingerprint(workspace) == before
    header.write_text("`define VALUE 2\n")
    assert workspace_input_fingerprint(workspace) != before


def test_library_extensions_apply_across_merged_filelists(tmp_path):
    workspace = {
        "cpu_filelist": str(_write(tmp_path / "one.f", "-y lib\ntop.sv\n")),
        "soc_filelist": str(_write(tmp_path / "two.f", "+libext+.rtl\nhelper.sv\n")),
    }
    _write(tmp_path / "top.sv")
    _write(tmp_path / "helper.sv")
    cell = _write(tmp_path / "lib/cell.rtl")
    before = workspace_input_fingerprint(workspace)
    cell.write_text("module cell; endmodule\n")
    assert workspace_input_fingerprint(workspace) != before


def test_single_input_filelist_is_tracked_without_explicit_design_kind(tmp_path):
    workspace = {"input_filelist": str(_write(tmp_path / "one.f", "top.sv\n"))}
    rtl = _write(tmp_path / "top.sv")
    before = workspace_input_fingerprint(workspace)
    rtl.write_text("module top; endmodule\n")
    assert workspace_input_fingerprint(workspace) != before


def test_workspace_creation_keeps_incdirs_defines_and_colliding_names(tmp_path) -> None:
    source = tmp_path / "src"
    _write(source / "a" / "core.sv", "module core_a; endmodule\n")
    _write(source / "b" / "core.sv", "module core_b; endmodule\n")
    _write(source / "a" / "defs.svh", "`define D 1\n")
    _write(source / "nested" / "leaf.sv")
    _write(source / "nested" / "leaf.f", "leaf.sv\n")
    filelist = _write(
        source / "design.f",
        "+incdir+a\n+define+SYNTH\na/core.sv b/core.sv\na/defs.svh\n-F nested/leaf.f\n",
    )

    workspace = create_workspace(
        CreateWorkspaceData(
            directory=str(tmp_path / "workspace"),
            parameters={"Design": "demo", "Top module": "core_a"},
            filelist=str(filelist),
        ),
    )
    assert workspace is not None
    origin = tmp_path / "workspace" / "origin"

    rewritten = parse_filelist(origin / "design.f")
    assert rewritten.missing == ()
    assert rewritten.defines == ("SYNTH",)
    assert rewritten.incdirs == (origin, source / "a")
    assert rewritten.sources == (
        origin / "core.sv",
        source / "b" / "core.sv",
        origin / "leaf.sv",
    )
    assert (origin / "core.sv").read_text(encoding="utf-8") == "module core_a; endmodule\n"
    assert (origin / "defs.svh").is_file()
