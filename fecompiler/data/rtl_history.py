"""Manual RTL versions stored in a project-local bare Git repository.

Git runs with a temporary control directory. Only objects are shared with
the permanent repository, never its config, hooks, attributes, index or refs.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

from fecompiler.tools.common.filelist import RTL_SUFFIXES

_ORDER = "rtl-order.json"
_REF = "refs/heads/main"
_ID = re.compile(r"[0-9a-f]{40}")


def _validate(paths: list[str]) -> None:
    if not paths:
        raise ValueError("Select RTL files before committing.")
    seen: set[str] = set()
    for path in paths:
        if not isinstance(path, str) or not path.startswith(("rtl/", "include/")):
            raise ValueError("Expected a relative RTL or include path.")
        parts = path.split("/")
        if (not path.lower().endswith(RTL_SUFFIXES)
                or re.search(r'[\x00-\x1f\x7f\\:*?"<>|]', path)
                or any(not part or part.startswith(".") or part.endswith((" ", ".")) for part in parts)
                or path.casefold() in seen):
            raise ValueError(f"Unsafe or duplicate RTL path: {path!r}")
        seen.add(path.casefold())
    if any(parent.as_posix().casefold() in seen for path in paths for parent in Path(path).parents):
        raise ValueError("An RTL file cannot also be a directory.")


def _git(directory: Path, *args: str, data: bytes = b"", objects: Path | None = None) -> bytes:
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_DIR": str(directory), "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    if objects:
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
    proc = subprocess.run(["git", *args], input=data, capture_output=True, cwd=directory,
                          env=env, timeout=120)
    if proc.returncode:
        raise ValueError(f"RTL history {args[0]} failed: {proc.stderr[:500].decode(errors='replace')}")
    return proc.stdout


def _init(path: Path) -> None:
    _git(path, "init", "--bare", "--quiet", "--template=", "--initial-branch=main",
         "--object-format=sha1")


def _head(repo: Path) -> str:
    ref = repo / _REF
    packed = repo / "packed-refs"
    if ref.is_symlink() or packed.is_symlink():
        raise ValueError("Linked RTL history reference.")
    if ref.exists():
        value = ref.read_text().strip()
    elif packed.is_file():
        value = next((line.split()[0] for line in packed.read_text().splitlines()
                      if line.endswith(" " + _REF)), "")
    else:
        return ""
    if not _ID.fullmatch(value):
        raise ValueError("Invalid RTL history reference.")
    return value


@contextmanager
def _repository(project: Path, *, create: bool = False):
    project = project.absolute()
    repo = project / ".ecos/rtl.git"
    try:
        if project.resolve() != project or not project.is_dir():
            raise ValueError("Select a real project directory.")
        if repo.parent.is_symlink() or repo.is_symlink():
            raise ValueError("Linked RTL history directory.")
        if not repo.exists():
            if not create:
                yield None, None
                return
            repo.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=repo.parent) as staging:
                _init(Path(staging))
                os.rename(staging, repo)
        for name in ("refs", "refs/heads", "objects"):
            directory = repo / name
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("Missing or linked RTL history directory.")
        head = repo / "HEAD"
        if (head.is_symlink() or not head.is_file()
                or head.read_text().strip() != "ref: " + _REF):
            raise ValueError("Invalid RTL history HEAD.")
        objects = repo / "objects"
        for root, dirs, files in os.walk(objects):
            if any((Path(root) / d).is_symlink() for d in dirs):
                raise ValueError("Linked RTL object directory.")
            if any(not stat.S_ISREG((Path(root) / f).lstat().st_mode) for f in files):
                raise ValueError("Invalid RTL object file.")
        if (objects / "info/alternates").exists():
            raise ValueError("External RTL object stores are not supported.")
        with tempfile.TemporaryDirectory() as temp:
            control = Path(temp)
            _init(control)

            def git(*args, data=b""):
                return _git(control, *args, data=data, objects=objects)

            yield repo, git
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Cannot access local RTL history: {error}") from error


def list_revisions(project: Path) -> list[dict[str, str]]:
    """List newest first. Looking at an unversioned project never creates files."""
    with _repository(project) as (repo, git):
        if not repo or not (head := _head(repo)):
            return []
        raw = git("log", "--first-parent", "-z", "--format=%H%x00%an%x00%aI%x00%B", head)
        fields = raw.decode().removesuffix("\0").split("\0")
        if len(fields) % 4:
            raise ValueError("Invalid RTL history.")
        rows = []
        for offset in range(0, len(fields), 4):
            oid, author, date, message = fields[offset:offset + 4]
            rows.append(dict(id=oid, author=author, date=date, message=message.rstrip("\n")))
        return rows


def _read_files(git, revision: str) -> dict[str, bytes]:
    ids = {}
    for entry in git("ls-tree", "-rz", revision).removesuffix(b"\0").split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        if not re.fullmatch(rb"100644 blob [0-9a-f]{40}", meta) or path.decode() in ids:
            raise ValueError("Invalid RTL revision tree. Only regular files are allowed.")
        ids[path.decode()] = meta.split()[2]
    request = b"".join(oid + b"\n" for oid in ids.values())
    stream = BytesIO(git("cat-file", "--batch", data=request))
    blobs = {}
    for path, oid in ids.items():
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise ValueError("Missing RTL revision object.")
        blobs[path] = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise ValueError("Incomplete RTL revision object.")
    order = json.loads(blobs.pop(_ORDER, b"null"))
    if not isinstance(order, list):
        raise ValueError("Missing RTL compilation order.")
    _validate(order)
    if set(order) != blobs.keys():
        raise ValueError("Inconsistent RTL compilation order.")
    return {path: blobs[path] for path in order}


def read_revision(project: Path, revision: str) -> dict[str, bytes]:
    """Read regular files in compile order, never check out into the working tree."""
    if not isinstance(revision, str) or not _ID.fullmatch(revision):
        raise ValueError("Select a full RTL commit ID.")
    with _repository(project) as (repo, git):
        if not repo or not (head := _head(repo)) or revision.encode() not in git(
            "rev-list", "--first-parent", head
        ).splitlines():
            raise ValueError("Unknown RTL revision.")
        return _read_files(git, revision)


def _import(git, files: dict[str, bytes], message: str, parent: str) -> str:
    # Length-framed data ensures neither source text nor messages can become commands.
    username = re.sub(r"[^\w.-]", "_", getpass.getuser()) or "local"
    author = f"{username} <{username}@localhost>"
    script = BytesIO()

    def data(value: bytes):
        script.write(f"data {len(value)}\n".encode())
        script.write(value)
        script.write(b"\n")

    script.write(f"commit {_REF}\nmark :1\ncommitter {author} now\n".encode())
    data((message + "\n").encode())
    if parent:
        script.write(f"from {parent}\n".encode())
    script.write(b"deleteall\n")
    script.write(f"M 100644 inline {_ORDER}\n".encode())
    data(json.dumps(list(files), ensure_ascii=False).encode())
    for path, content in files.items():
        script.write(f"M 100644 inline {path}\n".encode())
        data(content)
    script.write(b"\nget-mark :1\ndone\n")
    result = git("fast-import", "--quiet", "--date-format=now", "--done", data=script.getvalue())
    oid = result.decode().strip()
    if not _ID.fullmatch(oid):
        raise ValueError("Failed to write RTL revision.")
    return oid


def commit_revision(project: Path, files: dict[str, bytes], message: str, expected_head: str) -> str:
    """Publish a single manual commit under the standard Git branch lock."""
    if not isinstance(message, str) or not message.strip() or "\0" in message:
        raise ValueError("A commit message is required.")
    if not isinstance(expected_head, str) or (expected_head and not _ID.fullmatch(expected_head)):
        raise ValueError("Invalid expected RTL commit ID.")
    if not isinstance(files, dict) or not all(isinstance(value, bytes) for value in files.values()):
        raise ValueError("Expected RTL file contents.")
    _validate(list(files))
    with _repository(project, create=True) as (repo, git):
        ref = repo / _REF
        lock = ref.with_suffix(".lock")
        try:
            handle = lock.open("xb")
        except FileExistsError as error:
            raise ValueError("RTL history is busy. Refresh and try again.") from error
        try:
            with handle:
                head = _head(repo)
                if head != expected_head:
                    raise ValueError("RTL history changed. Refresh before committing.")
                if head and list(_read_files(git, head).items()) == list(files.items()):
                    raise ValueError("No RTL changes to commit.")
                oid = _import(git, files, message.strip(), head)
                handle.write(f"{oid}\n".encode())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(lock, ref)
            return oid
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
