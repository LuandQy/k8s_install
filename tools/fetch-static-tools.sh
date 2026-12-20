#!/usr/bin/env bash
# Fetch and verify static Linux busybox (with httpd/nslookup/wget applets) for amd64 and arm64.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
DEBIAN_POOL="${DEBIAN_POOL:-https://mirrors.tuna.tsinghua.edu.cn/debian/pool/main/b/busybox}"

check_static_elf() {
    python3 - "$1" "$2" <<'PY'
import pathlib, struct, sys
path, expect = sys.argv[1], int(sys.argv[2])
data = pathlib.Path(path).read_bytes()
assert data[:4] == b'\x7fELF' and data[4] == 2, f'Not 64-bit ELF: {path}'
em = struct.unpack('<H', data[18:20])[0]
assert em == expect, f'ELF arch mismatch for {path}: {em} != {expect}'
e_phoff = struct.unpack('<Q', data[32:40])[0]
e_phentsize, e_phnum = struct.unpack('<HH', data[54:58])
for i in range(e_phnum):
    p_type = struct.unpack('<I', data[e_phoff + i * e_phentsize : e_phoff + i * e_phentsize + 4])[0]
    assert p_type != 3, f'Binary is dynamically linked (PT_INTERP): {path}'
for applet in (b'httpd', b'nslookup', b'wget'):
    assert applet in data, f'BusyBox missing required applet {applet.decode()}: {path}'
PY
}

extract_deb_busybox() {
    local deb="$1" out="$2" dir
    dir="$(dirname "$deb")/extract-$(basename "$deb" .deb)"
    mkdir -p "$dir"
    if command -v dpkg-deb >/dev/null 2>&1; then
        dpkg-deb -x "$deb" "$dir"
    else
        (cd "$dir" && ar -x "$deb" && for dtar in data.tar.*; do tar -xf "$dtar"; done)
    fi
    if [ -x "$dir/bin/busybox" ]; then
        install -m 0755 "$dir/bin/busybox" "$out"
    elif [ -x "$dir/usr/bin/busybox" ]; then
        install -m 0755 "$dir/usr/bin/busybox" "$out"
    else
        printf '[ERROR] busybox binary not found in %s\n' "$deb" >&2
        return 1
    fi
}

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
INDEX_HTML="$TMP/index.html"
curl -fsSL --connect-timeout 10 --max-time 30 "$DEBIAN_POOL/" -o "$INDEX_HTML"

for pair in "amd64:62" "arm64:183"; do
    IFS=: read -r rarch expect_em <<< "$pair"
    deb_name="$(grep -oE "busybox-static_1\\.3[567]\\.[0-9]+-[^\"]+_${rarch}\\.deb" "$INDEX_HTML" | sort -u | tail -n 1)"
    deb_name="${deb_name//%2B/+}"
    [ -n "$deb_name" ] || { printf '[ERROR] 未在 %s 找到 %s busybox-static .deb\n' "$DEBIAN_POOL" "$rarch" >&2; exit 1; }
    curl -fsSL --connect-timeout 10 --max-time 60 "$DEBIAN_POOL/$deb_name" -o "$TMP/$rarch.deb"
    if [ -n "${RISE_ASSETS_DIR:-}" ]; then
        tools_base="${RISE_ASSETS_DIR%/}/tools"
    elif [ -d "$ROOT/assets" ]; then
        tools_base="$ROOT/assets/tools"
    elif [ -d "$(dirname -- "$ROOT")/assets" ]; then
        tools_base="$(dirname -- "$ROOT")/assets/tools"
    else
        tools_base="$ROOT/assets/tools"
    fi
    mkdir -p "$tools_base/$rarch"
    extract_deb_busybox "$TMP/$rarch.deb" "$tools_base/$rarch/busybox"
    check_static_elf "$tools_base/$rarch/busybox" "$expect_em"
    printf '[OK] %s/busybox -> %s (%s)\n' "$rarch" "$tools_base/$rarch/busybox" "$(shasum -a 256 "$tools_base/$rarch/busybox" 2>/dev/null || sha256sum "$tools_base/$rarch/busybox")"
done
