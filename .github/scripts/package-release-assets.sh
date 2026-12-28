#!/usr/bin/env bash
set -euo pipefail
umask 022
export LC_ALL=C
export TZ=UTC

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DIST_DIR="${1:-dist}"
shift || true

if (( $# == 0 )); then
  echo "Usage: $0 <dist-dir> <runtime|soc|cpu-rtl|difftest-ref|examples> [...]" >&2
  exit 2
fi

cd "${REPO_ROOT}"
mkdir -p "${DIST_DIR}"
DIST_DIR="$(cd "${DIST_DIR}" && pwd)"
WORK_DIR="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/ecc-fe-release.XXXXXX")"
trap 'rm -rf "${WORK_DIR}"' EXIT

SOURCE_COMMIT="${SOURCE_COMMIT:-${GITHUB_SHA:-$(git rev-parse HEAD)}}"
SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git show -s --format=%ct "${SOURCE_COMMIT}")}"
RELEASE_LABEL="${RELEASE_LABEL:-latest}"
if [[ ! "${RELEASE_LABEL}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "Invalid RELEASE_LABEL: ${RELEASE_LABEL}" >&2
  exit 2
fi
if [[ ! "${SOURCE_DATE_EPOCH}" =~ ^[0-9]+$ ]]; then
  echo "SOURCE_DATE_EPOCH must be a non-negative integer" >&2
  exit 2
fi
BUILT_AT="$(date -u -d "@${SOURCE_DATE_EPOCH}" '+%Y-%m-%dT%H:%M:%SZ')"

cleanup_package_root() {
  local root="$1"
  find "${root}" \
    \( -name '.git' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.ruff_cache' -o -name '__pycache__' \) \
    -type d -prune -exec rm -rf {} +
  find "${root}" -name '.git' -type f -delete
  find "${root}" \( -name '*.pyc' -o -name 'trace_hart_00.dasm' \) -type f -delete
  find "${root}" \
    \( -name '*.vcd' -o -name '*.vcd.gz' -o -name '*.fst' -o -name '*.fsdb' -o -name '*.vpd' -o -name '*.ghw' -o -name '*.wlf' -o -name '*.lxt' -o -name '*.lxt2' \) \
    -type f -delete
}

write_metadata() {
  local metadata_path="$1"
  local package_name="$2"
  local archive="$3"
  local sha256="$4"
  local size="$5"
  local strip_prefix="$6"
  python3 - "${metadata_path}" "${package_name}" "${archive}" "${sha256}" "${size}" "${strip_prefix}" "${SOURCE_COMMIT}" "${BUILT_AT}" "${RELEASE_LABEL}" <<'PY'
import json
import sys
from pathlib import Path

path, name, archive, sha256, size, strip_prefix, commit, built_at, version = sys.argv[1:]
metadata = {
    "name": name,
    "version": version,
    "commit": commit,
    "sha256": sha256,
    "size": int(size),
    "built_at": built_at,
    "archive": archive,
    "strip_prefix": strip_prefix,
}
Path(path).write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
PY
}

archive_package() {
  local package_name="$1"
  local root_name="$2"
  local root_path="${WORK_DIR}/${root_name}"
  local archive="${root_name}.tar.gz"
  local archive_path="${DIST_DIR}/${archive}"
  local sha256
  local size

  cleanup_package_root "${root_path}"
  tar \
    --sort=name \
    --format=gnu \
    --mtime="@${SOURCE_DATE_EPOCH}" \
    --owner=0 \
    --group=0 \
    --numeric-owner \
    -C "${WORK_DIR}" \
    -cf - "${root_name}" \
    | gzip -n > "${archive_path}"

  sha256="$(sha256sum "${archive_path}" | awk '{print $1}')"
  size="$(stat -c '%s' "${archive_path}")"
  printf '%s  %s\n' "${sha256}" "${archive}" > "${archive_path}.sha256"
  write_metadata \
    "${DIST_DIR}/${root_name}.metadata.json" \
    "${package_name}" \
    "${archive}" \
    "${sha256}" \
    "${size}" \
    "${root_name}"
}

prepare_runtime() {
  local root_name="ecc-fe-${RELEASE_LABEL}"
  local root="${WORK_DIR}/${root_name}"

  uv run \
    --frozen \
    --group packaging \
    --python "${ECOS_PYTHON_VERSION:-3.11}" \
    pyinstaller ecc-fe.spec --clean --noconfirm
  if [[ ! -x dist/ecc-fe ]]; then
    echo "PyInstaller did not produce dist/ecc-fe" >&2
    exit 1
  fi

  mkdir -p "${root}"
  cp -a fecompiler README.md LICENSE pyproject.toml requirements-bazel.lock BUILD.bazel MODULE.bazel MODULE.bazel.lock "${root}/"
  mkdir -p "${root}/bin"
  install -m 0755 dist/ecc-fe "${root}/bin/ecc-fe"
  rm -rf "${root}/fecompiler/thirdparty"
  archive_package ecc-fe "${root_name}"
}

prepare_soc() {
  local root_name="ecc-fe-soc-ysyx-am-${RELEASE_LABEL}"
  local root="${WORK_DIR}/${root_name}"
  mkdir -p "${root}"
  cp -a fecompiler/thirdparty/SoC/. "${root}/"
  rm -f "${root}/tools/riscv32-spike-so"
  archive_package ecc-fe-soc-ysyx-am "${root_name}"
}

copy_cpu_rtl_path() {
  local root="$1"
  local source="$2"
  local relative="${source#fecompiler/thirdparty/}"
  local destination="${root}/thirdparty/${relative}"

  if [[ ! -e "${source}" ]]; then
    echo "CPU RTL package source is missing: ${source}" >&2
    exit 1
  fi
  mkdir -p "$(dirname "${destination}")"
  cp -a "${source}" "${destination}"
}

prepare_cpu_rtl() {
  local root_name="ecc-fe-cpu-rtl-${RELEASE_LABEL}"
  local root="${WORK_DIR}/${root_name}"
  mkdir -p "${root}/thirdparty"
  local paths=(
    fecompiler/thirdparty/README
    fecompiler/thirdparty/cv32e40p/LICENSE
    fecompiler/thirdparty/cv32e40p/bhv/cv32e40p_sim_clock_gate.sv
    fecompiler/thirdparty/cv32e40p/rtl
    fecompiler/thirdparty/cva6
    fecompiler/thirdparty/darkriscv/LICENSE
    fecompiler/thirdparty/darkriscv/rtl
    fecompiler/thirdparty/ibex/LICENSE
    fecompiler/thirdparty/ibex/NOTICE
    fecompiler/thirdparty/ibex/rtl
    fecompiler/thirdparty/ibex/vendor/lowrisc_ip/dv/sv/dv_utils
    fecompiler/thirdparty/ibex/vendor/lowrisc_ip/ip/prim/rtl
    fecompiler/thirdparty/ibex/vendor/lowrisc_ip/ip/prim_generic/rtl
    fecompiler/thirdparty/learn-fpga/LICENSE
    fecompiler/thirdparty/learn-fpga/FemtoRV/LICENSE.md
    fecompiler/thirdparty/learn-fpga/FemtoRV/RTL/PROCESSOR
    fecompiler/thirdparty/picorv32/COPYING
    fecompiler/thirdparty/picorv32/picorv32.v
    fecompiler/thirdparty/scr1/LICENSE
    fecompiler/thirdparty/scr1/src/core
    fecompiler/thirdparty/scr1/src/includes
    fecompiler/thirdparty/serv/LICENSE
    fecompiler/thirdparty/serv/rtl
    fecompiler/thirdparty/vexriscv
  )
  local path
  for path in "${paths[@]}"; do
    copy_cpu_rtl_path "${root}" "${path}"
  done
  archive_package ecc-fe-cpu-rtl "${root_name}"
}

prepare_difftest_ref() {
  local root_name="ecc-fe-difftest-ref-${RELEASE_LABEL}"
  local root="${WORK_DIR}/${root_name}"
  mkdir -p "${root}/tools"
  cp -a fecompiler/thirdparty/SoC/tools/riscv32-spike-so "${root}/tools/"
  archive_package ecc-fe-difftest-ref "${root_name}"
}

prepare_examples() {
  local root_name="ecc-fe-examples-${RELEASE_LABEL}"
  local root="${WORK_DIR}/${root_name}"
  mkdir -p "${root}"
  cp -a examples "${root}/"
  archive_package ecc-fe-examples "${root_name}"
}

declare -A packaged=()
for package in "$@"; do
  if [[ "${packaged[${package}]:-false}" == "true" ]]; then
    echo "Duplicate package requested: ${package}" >&2
    exit 2
  fi
  packaged["${package}"]=true
  case "${package}" in
    runtime) prepare_runtime ;;
    soc) prepare_soc ;;
    cpu-rtl) prepare_cpu_rtl ;;
    difftest-ref) prepare_difftest_ref ;;
    examples) prepare_examples ;;
    *)
      echo "Unknown release package: ${package}" >&2
      exit 2
      ;;
  esac
done
