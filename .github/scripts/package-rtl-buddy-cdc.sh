#!/usr/bin/env bash
# Build the standalone checker using ECC-FE's Python 3.11 packaging environment.
set -euo pipefail
umask 022
[[ "$(uname -sm)" == "Linux x86_64" ]] || exit 2
dist="$(realpath -m "${1:-dist}")"
mkdir -p "$dist"
work="$(mktemp -d "${TMPDIR:-/tmp}/rtl-buddy-cdc.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
cd "$work"

version=0.8.2
revision=d6d204c852f063a53a1b12f76e30cbff835810c3
name="rtl-buddy-cdc-v$version-linux-x86_64"
fetch() {
  curl --fail --silent --show-error --location --retry 3 "$1" -o "$2"
  echo "$3  $2" | sha256sum -c -
}
fetch "https://codeload.github.com/rtl-buddy/rtl-buddy-cdc/tar.gz/$revision" source.tar.gz \
  40c6d2d48853975e1f1b6e1d0436c57c181a75b4ec8a7cdbc7be98f7ad7fffab
tar -xzf source.tar.gz "rtl-buddy-cdc-$revision/src" "rtl-buddy-cdc-$revision/LICENSE"

# The upstream SDC reader invokes sys.executable -m rtl_buddy_cdc.tcl_worker.
# In a frozen build sys.executable points back to this launcher.
cat > launcher.py <<'PY'
import sys

if sys.argv[1:] == ["-m", "rtl_buddy_cdc.tcl_worker"]:
    from rtl_buddy_cdc.tcl_worker import main
else:
    from rtl_buddy_cdc import main

raise SystemExit(main())
PY
export PYTHONHASHSEED=0
# uv's Python can load its private Tcl libraries even when ldd cannot.
lib="$(python -c 'import sys; print(sys.base_prefix + "/lib")')"
python -m PyInstaller --onedir --name rtl-buddy-cdc --paths "rtl-buddy-cdc-$revision/src" \
  --add-binary "$lib/libtcl9.0.so:." --add-binary "$lib/libtcl9tk9.0.so:." \
  --exclude-module setuptools --exclude-module pyslang --exclude-module yaml \
  --log-level WARN launcher.py
mkdir -p "$name/licenses"
mv dist/rtl-buddy-cdc "$name/bin"
cp "rtl-buddy-cdc-$revision/LICENSE" "$name/"
python - "$name/licenses" <<'PY'
from importlib.metadata import distribution
from pathlib import Path
import shutil
import sys
import sysconfig

dest = Path(sys.argv[1])
shutil.copyfile(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt", dest / "PYTHON-LICENSE.txt")
for package in ("typer", "annotated-doc", "shellingham", "rich", "markdown-it-py",
                "mdurl", "pygments", "click"):
    dist = distribution(package)
    licenses = [f for f in dist.files if f.name.startswith("LICENSE")]
    if not licenses:
        raise SystemExit(f"No license found for {package}")
    for path in licenses:
        shutil.copyfile(dist.locate_file(path), dest / f"{package}-{path.name}")
PY
fetch https://raw.githubusercontent.com/tcltk/tcl/core-9-0-3/license.terms "$name/licenses/tcl.txt" \
  c0a69a2bfd757361ec7e6143973b103c90409316b49e9c88db26ad6388e79f16
fetch https://raw.githubusercontent.com/tcltk/tk/core-9-0-3/license.terms "$name/licenses/tk.txt" \
  2cde822b93ca16ae535c954b7dfe658b4ad10df2a193628d1b358f1765e8b198

checker="$name/bin/rtl-buddy-cdc"
"$checker" version | grep -Fx "rtl-buddy-cdc $version"
"$checker" -m rtl_buddy_cdc.tcl_worker <<'JSON' > worker.json
{"text":"set p 5\ncreate_clock -period [expr {$p * 2}] clk","command_limit":10000,"time_limit_seconds":5}
JSON
python - <<'PY'
import json
from pathlib import Path
result = json.loads(Path("worker.json").read_text())
if not result.get("ok") or [c["words"] for c in result["commands"]] != [["create_clock", "-period", "10", "clk"]]:
    raise SystemExit(f"Tcl worker smoke test failed: {result}")
PY
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -cf - "$name" \
  | gzip -n > "$dist/$name.tar.gz"
cd "$dist"
sha256sum "$name.tar.gz" > "$name.tar.gz.sha256"
stat -c '%n %s bytes' "$name.tar.gz"
