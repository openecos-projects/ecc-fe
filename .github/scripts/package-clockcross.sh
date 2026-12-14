#!/usr/bin/env bash
# Build the pinned Linux Resource Manager package with ECC-FE's packaging group.
set -euo pipefail
umask 022
[[ "$(uname -sm)" == "Linux x86_64" ]] || exit 2
dist="$(realpath -m "${1:-dist}")"
mkdir -p "$dist"
work="$(mktemp -d "${TMPDIR:-/tmp}/clockcross.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
cd "$work"

version=0.1.0
name="clockcross-v$version-linux-x86_64"
source_url="https://files.pythonhosted.org/packages/fe/f6/1b09dc943d3138b428368b8542a487c6bba2797b5d2e5a7d69cc8b7f577f/clockcross-$version.tar.gz"
curl --fail --silent --show-error --location --retry 3 "$source_url" -o source.tar.gz
echo '80795ecb57015f4206792301d3b8adf5307d9d9507485282cfbf331ac6ac54d3  source.tar.gz' | sha256sum -c -
tar -xzf source.tar.gz

# ECC-FE supplies a flattened JSON netlist. No second Yosys distribution is needed.
cat > launcher.py <<'PY'
from clockcross.cli import main

raise SystemExit(main())
PY
export PYTHONHASHSEED=0
python -m PyInstaller --onedir --name clockcross --paths "clockcross-$version/src" \
  --exclude-module yowasp_yosys --exclude-module setuptools --log-level WARN launcher.py
mkdir "$name"
mv dist/clockcross "$name/bin"
cp "clockcross-$version/LICENSE" "$name/"
stdlib="$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')"
cp "$stdlib/LICENSE.txt" "$name/PYTHON-LICENSE.txt"
test "$("$name/bin/clockcross" --version)" = "clockcross $version"
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -cf - "$name" \
  | gzip -n > "$dist/$name.tar.gz"
cd "$dist"
sha256sum "$name.tar.gz" > "$name.tar.gz.sha256"
stat -c '%n %s bytes' "$name.tar.gz"
