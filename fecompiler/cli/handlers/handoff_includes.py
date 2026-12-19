"""Check the header dependencies that must survive an ECC import."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from fecompiler.tools.common.filelist import Filelist, library_files
from fecompiler.tools.common.sv_includes import included_files


def export_root(parsed: Filelist, headers: list[Path], incdirs: list[Path]) -> Path:
    # ECC retains include directories above actual inputs when choosing the root.
    files = [*parsed.sources, *headers]
    holding = [d for d in incdirs if any(d in file.parents for file in files)]
    return Path(os.path.commonpath([*(f.parent for f in files), *holding, *parsed.libdirs]))


def _dependencies(slang: str, work: Path, parsed: Filelist, *, incdir_first: bool = False) -> set[Path]:
    report = work / "includes.txt"
    report.unlink(missing_ok=True)
    command = [slang, "--parse-only", "--include-deps", str(report)]
    if incdir_first:
        command.append("--incdir-first")
    for option, values in (
        ("-D", parsed.defines), ("-I", parsed.incdirs), ("-y", parsed.libdirs), ("-Y", parsed.libexts),
    ):
        for value in values:
            command.extend([option, str(value)])
    command.extend(str(path) for path in parsed.sources)
    try:
        result = subprocess.run(command, cwd=work, capture_output=True, text=True, timeout=600, check=False)
        if result.returncode:
            raise ValueError(f"Slang could not resolve macro includes: {(result.stderr or result.stdout).strip()}")
        paths = report.read_text(encoding="utf-8").splitlines()
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"cannot read Slang include dependencies: {error}") from error
    return {(work / path).resolve() for path in paths if path}


def dynamic_headers(
    parsed: Filelist, headers: list[Path], incdirs: list[Path], slang: str | None,
    defines: tuple[str, ...], *, scope_only: bool = False,
) -> list[Path]:
    """Use Slang's preprocessor only when a file has a nonliteral include."""
    if not slang:
        raise ValueError("Slang is required to resolve macro includes. Install Slang or use literal include names.")
    design = replace(parsed, incdirs=tuple(incdirs), defines=(*defines, *parsed.defines))
    with TemporaryDirectory(prefix="ecc-fe-includes-") as directory:
        work = Path(directory)
        local = _dependencies(slang, work, design)
        search = _dependencies(slang, work, design, incdir_first=True)
        if scope_only:
            return sorted(local | search)
        if local != search:
            raise ValueError("ambiguous macro include, different search orders select different files: "
                             + ", ".join(map(str, sorted(local ^ search))))
        if not local:
            return []

        # A dynamic include can reach outside the directories or suffixes
        # tracked by prepare. Do not certify a file the run never fingerprinted.
        library = [p for d in parsed.libdirs if d.is_dir() for p in library_files(d, parsed.libexts)]
        roots = [*parsed.files, *library]
        tracked = included_files(roots, incdirs, local_first_only=False, track_dynamic=True)
        missing = local - {p.resolve() for p in [*roots, *tracked]}
        if missing:
            raise ValueError("macro include outside tracked inputs, list it explicitly or use a literal include: "
                             + ", ".join(map(str, sorted(missing))))

        # Slang reports canonical paths. Reparse a relocated copy to detect
        # absolute macro expansions and aliases that still need the original tree.
        base = export_root(parsed, [*headers, *local], incdirs)

        def placed(path: Path) -> Path:
            return work / "rtl" / path.relative_to(base)

        for path in set(roots + headers) | local:
            target = placed(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        projected = replace(
            design, files=tuple(placed(p) for p in parsed.sources),
            incdirs=tuple(placed(p) for p in incdirs if p.is_relative_to(base)),
            libdirs=tuple(placed(p) for p in parsed.libdirs),
        )
        relocated = _dependencies(slang, work, projected)
        expected = {placed(path) for path in local}
        if relocated != expected:
            raise ValueError("macro include does not resolve to the exported file after relocation: "
                             + ", ".join(map(str, sorted(relocated ^ expected))))
        return sorted(local - set(parsed.sources))
