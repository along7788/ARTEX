#!/usr/bin/env bash
# Build the standalone verifier distribution without the server or frontend.
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
  printf 'usage: %s <os> <arch> [output-dir]\n' "$0" >&2
  exit 2
fi
target_os=$1
target_arch=$2
output_dir=${3:-dist}
case "$target_os/$target_arch" in
  linux/amd64|linux/arm64|darwin/amd64|darwin/arm64|windows/amd64) ;;
  *) printf 'unsupported evidence verifier target: %s/%s\n' "$target_os" "$target_arch" >&2; exit 2 ;;
esac

script_dir=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd -- "$script_dir/.."
package_name="artex-evidence-verify-$target_os-$target_arch"
package_dir="$output_dir/$package_name"
binary=artex-evidence-verify
if [[ "$target_os" == windows ]]; then
  binary="$binary.exe"
fi
mkdir -p -- "$package_dir"
CGO_ENABLED=0 GOOS="$target_os" GOARCH="$target_arch" \
  go build -trimpath -ldflags '-s -w' -o "$package_dir/$binary" ./cmd/artex-evidence-verify
cp -- LICENSE "$package_dir/LICENSE"
cp -- docs/EVIDENCE_VERIFY.md "$package_dir/README.md"

# Write a fresh archive containing only the three intended distribution files.
# Explicit names avoid carrying unrelated/stale files from an existing directory.
python3 - "$package_dir" "$binary" <<'PY'
from pathlib import Path
import sys
import zipfile

package_dir = Path(sys.argv[1])
archive = package_dir.parent / (package_dir.name + ".zip")
with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
    for name in (sys.argv[2], "LICENSE", "README.md"):
        output.write(package_dir / name, arcname=package_dir.name + "/" + name)
print(archive)
PY
