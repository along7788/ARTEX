#!/bin/sh
# Build-stage only. Install the reviewed panel or worker toolbox into DESTDIR.
# Binaries are staged at /out for Docker COPY; template/source trees at /opt.
set -eu

if [ "$#" -ne 3 ]; then
    echo "usage: $0 panel|worker amd64|arm64 DESTDIR" >&2
    exit 2
fi
profile=$1
arch=$2
case "$profile" in panel|worker) ;; *) echo "unsupported tool profile: $profile" >&2; exit 2 ;; esac
case "$arch" in amd64|arm64) ;; *) echo "unsupported architecture: $arch" >&2; exit 2 ;; esac
case "$3" in /*) dest=${3%/} ;; *) echo "DESTDIR must be an absolute path" >&2; exit 2 ;; esac

script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=scripts/tool-versions.env
. "$script_dir/tool-versions.env"

case "$arch" in
    amd64)
        dalfox_arch=x86_64
        nuclei_sum=$NUCLEI_SHA256_AMD64; httpx_sum=$HTTPX_SHA256_AMD64
        katana_sum=$KATANA_SHA256_AMD64; subfinder_sum=$SUBFINDER_SHA256_AMD64
        ffuf_sum=$FFUF_SHA256_AMD64; dalfox_sum=$DALFOX_SHA256_AMD64
        ;;
    arm64)
        dalfox_arch=aarch64
        nuclei_sum=$NUCLEI_SHA256_ARM64; httpx_sum=$HTTPX_SHA256_ARM64
        katana_sum=$KATANA_SHA256_ARM64; subfinder_sum=$SUBFINDER_SHA256_ARM64
        ffuf_sum=$FFUF_SHA256_ARM64; dalfox_sum=$DALFOX_SHA256_ARM64
        ;;
esac

check_digest() {
    case "$1" in ''|*[!0-9a-f]*) echo "invalid pinned digest for $3" >&2; exit 1 ;; esac
    [ "${#1}" -eq "$2" ] || { echo "invalid pinned digest length for $3" >&2; exit 1; }
}

check_version() {
    # Also makes values safe in release URLs and the generated JSON manifest.
    case "$1" in ''|*[!A-Za-z0-9.-]*) echo "invalid pinned version: $1" >&2; exit 1 ;; esac
    printf '%s\n' "$1" | LC_ALL=C grep -Eq '^v?[0-9]+(\.[0-9]+)+([.-][A-Za-z0-9]+)*$' || {
        echo "invalid pinned version: $1" >&2; exit 1;
    }
}

check_version "$NUCLEI_TEMPLATES_VERSION"
check_digest "$NUCLEI_TEMPLATES_COMMIT" 40 nuclei-templates
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM
entries=$work/manifest.entries
: > "$entries"
mkdir -p "$dest/out" "$dest/opt/artex"

fetch() (
    repo=$1; version=$2; asset=$3; want=$4; name=$5
    check_version "$version"
    check_digest "$want" 64 "$name"
    tmp=$work/$name
    mkdir -p "$tmp/x"
    curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 \
        "https://github.com/$repo/releases/download/$version/$asset" -o "$tmp/$asset"
    got=$(sha256sum "$tmp/$asset" | cut -d' ' -f1)
    if [ "$want" != "$got" ]; then
        echo "checksum mismatch for $asset: want $want got $got" >&2
        exit 1
    fi
    # No archive content is unpacked or executed until the source-pinned digest
    # matches. An updated checksums.txt beside a replaced asset cannot bypass it.
    case "$asset" in
        *.zip) unzip -q "$tmp/$asset" -d "$tmp/x" ;;
        *.tar.gz) tar -xzf "$tmp/$asset" -C "$tmp/x" --no-same-owner ;;
        *) echo "unsupported archive: $asset" >&2; exit 1 ;;
    esac
    count=$(find "$tmp/x" -type f -name "$name" | wc -l)
    [ "$count" -eq 1 ] || { echo "expected one $name binary in $asset, got $count" >&2; exit 1; }
    binary=$(find "$tmp/x" -type f -name "$name")
    install -m 0755 "$binary" "$dest/out/$name"
    binary_sum=$(sha256sum "$dest/out/$name" | cut -d' ' -f1)
    if [ -s "$entries" ]; then printf ',\n' >> "$entries"; fi
    printf '    "%s": {"version": "%s", "path": "/usr/local/bin/%s", "sha256": "%s", "archive_sha256": "%s"}' \
        "$name" "${version#v}" "$name" "$binary_sum" "$want" >> "$entries"
    rm -rf "$tmp"
)

fetch projectdiscovery/nuclei "$NUCLEI_VERSION" \
    "nuclei_${NUCLEI_VERSION#v}_linux_${arch}.zip" "$nuclei_sum" nuclei
fetch projectdiscovery/httpx "$HTTPX_VERSION" \
    "httpx_${HTTPX_VERSION#v}_linux_${arch}.zip" "$httpx_sum" httpx
fetch projectdiscovery/katana "$KATANA_VERSION" \
    "katana_${KATANA_VERSION#v}_linux_${arch}.zip" "$katana_sum" katana

if [ "$profile" = panel ]; then
    fetch projectdiscovery/subfinder "$SUBFINDER_VERSION" \
        "subfinder_${SUBFINDER_VERSION#v}_linux_${arch}.zip" "$subfinder_sum" subfinder
    fetch ffuf/ffuf "$FFUF_VERSION" \
        "ffuf_${FFUF_VERSION#v}_linux_${arch}.tar.gz" "$ffuf_sum" ffuf
    fetch hahwul/dalfox "$DALFOX_VERSION" \
        "dalfox-${DALFOX_VERSION}-linux-${dalfox_arch}-musl.tar.gz" "$dalfox_sum" dalfox
    check_version "$SQLMAP_VERSION"
    check_digest "$SQLMAP_COMMIT" 40 sqlmap
    git clone --quiet --depth 1 --branch "$SQLMAP_VERSION" \
        https://github.com/sqlmapproject/sqlmap "$dest/opt/sqlmap"
    commit=$(git -C "$dest/opt/sqlmap" rev-parse HEAD)
    if [ "$commit" != "$SQLMAP_COMMIT" ]; then
        echo "sqlmap commit mismatch: want $SQLMAP_COMMIT got $commit" >&2
        exit 1
    fi
    rm -rf "$dest/opt/sqlmap/.git"
fi

# Bake templates for an offline, non-root runtime. A moved tag fails the build;
# the commit marker lets the inventory compare the tree to its build manifest.
git clone --quiet --depth 1 --branch "$NUCLEI_TEMPLATES_VERSION" \
    https://github.com/projectdiscovery/nuclei-templates "$dest/opt/nuclei-templates"
commit=$(git -C "$dest/opt/nuclei-templates" rev-parse HEAD)
if [ "$commit" != "$NUCLEI_TEMPLATES_COMMIT" ]; then
    echo "nuclei-templates commit mismatch: want $NUCLEI_TEMPLATES_COMMIT got $commit" >&2
    exit 1
fi
rm -rf "$dest/opt/nuclei-templates/.git"
count=$(find "$dest/opt/nuclei-templates" -type f -name '*.yaml' | wc -l)
echo "baked nuclei templates: $count"
test "$count" -gt 10000
printf '%s\n' "$commit" > "$dest/opt/nuclei-templates/.artex-template-commit"
chmod -R a+rX "$dest/opt/nuclei-templates"

# This is a declaration of reviewed build inputs, not a successful runtime probe.
# Inventory checks the installed binary hashes and versions in the task Worker.
{
    printf '{\n  "schema_version": 1,\n  "profile": "%s",\n  "architecture": "%s",\n  "tools": {\n' "$profile" "$arch"
    cat "$entries"
    printf '\n  },\n  "nuclei_templates": {"path": "/opt/nuclei-templates", "version": "%s", "commit": "%s"}\n}\n' \
        "${NUCLEI_TEMPLATES_VERSION#v}" "$commit"
} > "$dest/opt/artex/tool-manifest.json"
chmod 0444 "$dest/opt/artex/tool-manifest.json" "$dest/opt/nuclei-templates/.artex-template-commit"
