"""Roundtrip user-controlled content through the isolated Git backing store."""
import subprocess
from datetime import datetime

import pytest

from fecompiler.data import rtl_history
from fecompiler.data.rtl_history import commit_revision, list_revisions, read_revision


FILES = {
    "rtl/模块 one/test.sv": b"module first; endmodule\n",
    "rtl/b/test.sv": b"module second; endmodule\n",
    "include/sub/definitions.svh": b"\x00\xff\nreset refs/heads/main\n",
}


def git(root, *args):
    return subprocess.check_output(["git", f"--git-dir={root}/.ecos/rtl.git", *args])


def test_manual_versions_are_real_git_commits(tmp_path):
    assert not list_revisions(tmp_path)
    assert not (tmp_path / ".ecos").exists()
    message = "添加模块\n\ncommit refs/heads/not-a-command"
    first = commit_revision(tmp_path, FILES, message, "")
    second = commit_revision(tmp_path, dict(reversed(FILES.items())), "Change order", first)
    last = commit_revision(tmp_path, {"rtl/empty.v": b""}, "Replace sources", second)
    history = list_revisions(tmp_path)
    assert [r["id"] for r in history] == [last, second, first]
    assert history[-1]["message"] == message
    assert all(r["author"] and datetime.fromisoformat(r["date"]) for r in history)
    assert list(read_revision(tmp_path, first).items()) == list(FILES.items())
    assert list(read_revision(tmp_path, second).items()) == list(reversed(FILES.items()))
    assert read_revision(tmp_path, last) == {"rtl/empty.v": b""}
    assert git(tmp_path, "rev-parse", "--is-bare-repository") == b"true\n"
    assert git(tmp_path, "show", first + ":rtl/模块 one/test.sv") == FILES["rtl/模块 one/test.sv"]
    assert git(tmp_path, "for-each-ref", "--format=%(refname)") == b"refs/heads/main\n"
    git(tmp_path, "fsck", "--strict")
    git(tmp_path, "gc", "--quiet")
    assert read_revision(tmp_path, first) == FILES
    assert list_revisions(tmp_path) == history
    assert commit_revision(tmp_path, FILES, "Restore", last) != last


@pytest.mark.parametrize("message", ["", "   \n", None, "invalid\x00message"])
def test_message_is_required(tmp_path, message):
    with pytest.raises(ValueError, match="message"):
        commit_revision(tmp_path, FILES, message, "")
    assert not (tmp_path / ".ecos").exists()


@pytest.mark.parametrize("path", [
    "", "/rtl/abs.sv", "rtl/../x.sv", "rtl//x.sv", "rtl/./x.sv", "include/.git/test.sv",
    "rtl/test.py", "rtl/x.sv\nM 100644 inline y.sv", "rtl/\\x.v", "out/rtl.sv",
])
def test_rejects_uncontrolled_paths(tmp_path, path):
    with pytest.raises(ValueError):
        commit_revision(tmp_path, {path: b""}, "unsafe", "")
    assert not (tmp_path / ".ecos").exists()


def test_rejects_stale_duplicate_busy_and_unreachable(tmp_path):
    first = commit_revision(tmp_path, FILES, "First", "")
    with pytest.raises(ValueError, match="changed"):
        commit_revision(tmp_path, {"rtl/a.v": b""}, "Stale", "")
    with pytest.raises(ValueError, match="No RTL changes"):
        commit_revision(tmp_path, FILES, "Repeat", first)
    for revision in [first[:8], "HEAD", first + "~0", "0" * 40, "--all"]:
        with pytest.raises(ValueError):
            read_revision(tmp_path, revision)
    lock = tmp_path / ".ecos/rtl.git/refs/heads/main.lock"
    lock.write_text("still writing")
    with pytest.raises(ValueError, match="busy"):
        commit_revision(tmp_path, FILES, "Busy", first)
    assert lock.read_text() == "still writing"
    assert [entry["id"] for entry in list_revisions(tmp_path)] == [first]


def test_failed_commit_does_not_publish_or_leave_lock(tmp_path, monkeypatch):
    first = commit_revision(tmp_path, FILES, "First", "")
    with monkeypatch.context() as context:
        def fail(*_):
            raise OSError("write interrupted")
        context.setattr(rtl_history.os, "replace", fail)
        with pytest.raises(ValueError, match="write interrupted"):
            commit_revision(tmp_path, {"rtl/test.sv": b"test"}, "Lost", first)
    git_ids = git(tmp_path, "fsck", "--no-reflogs").decode().splitlines()
    dangling, = [line.split()[-1] for line in git_ids if line.startswith("dangling commit ")]
    with pytest.raises(ValueError, match="Unknown"):
        read_revision(tmp_path, dangling)
    assert [entry["id"] for entry in list_revisions(tmp_path)] == [first]
    assert commit_revision(tmp_path, {"rtl/test.sv": b"edit"}, "Retry", first)


@pytest.mark.parametrize("component", [
    ".ecos", ".ecos/rtl.git", ".ecos/rtl.git/refs", ".ecos/rtl.git/refs/heads/main",
    ".ecos/rtl.git/objects", ".ecos/rtl.git/objects/pack", ".ecos/rtl.git/HEAD",
])
def test_linked_history_is_never_used(tmp_path, component):
    first = commit_revision(tmp_path, FILES, "First", "")
    target = tmp_path / component
    external = target.rename(tmp_path / "redirect")
    target.symlink_to(external)
    with pytest.raises(ValueError, match="[Ll]inked|Invalid"):
        commit_revision(tmp_path, {"rtl/other.v": b"new"}, "Rejected", first)
    with pytest.raises(ValueError):
        list_revisions(tmp_path)


def test_no_hooks_or_git_redirects(tmp_path, monkeypatch):
    path = tmp_path / "user"
    path.mkdir()
    hook = path / "reference-transaction"
    hook.write_text(f"#!/bin/sh\ntouch '{path}/ran'\nexit 1\n")
    hook.chmod(0o755)
    monkeypatch.setenv("GIT_DIR", str(path))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(path))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(path))
    first = commit_revision(tmp_path, FILES, "First", "")
    repo = tmp_path / ".ecos/rtl.git"
    (repo / "config").write_text(f"[core]\n hooksPath = {path}\n")
    commit_revision(tmp_path, {"rtl/changed.sv": b"x"}, "Second", first)
    assert list(path.iterdir()) == [hook]
    (repo / "objects/info").mkdir(exist_ok=True)
    (repo / "objects/info/alternates").write_text(str(path))
    with pytest.raises(ValueError, match="External"):
        read_revision(tmp_path, first)
