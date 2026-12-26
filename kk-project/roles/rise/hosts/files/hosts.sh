#!/usr/bin/env bash
# Atomically add the cluster-owned /etc/hosts block. Parameters: newline block.
set -euo pipefail
block="$1"
hosts_file="${HOSTS_FILE:-/etc/hosts}"
marker='# rise-deploy cluster'
[ -n "$block" ] || { echo '[ERROR] hosts block is empty' >&2; exit 1; }
tmp="$(mktemp "${hosts_file}.rise.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT
# Preserve unrelated entries and strip previous rise/kubekey managed blocks before conflict check.
awk -v marker="$marker" '
  /# kubekey hosts BEGIN/ { kk=1; next }
  /# kubekey hosts END/ { kk=0; next }
  kk { next }
  index($0, marker) { next }
  { print }
' "$hosts_file" > "$tmp"
while IFS= read -r line; do
    clean="${line%%#*}"
    read -r -a fields <<< "$clean" || true
    [ "${#fields[@]}" -gt 0 ] || continue
    [ "${#fields[@]}" -ge 2 ] || { echo "[ERROR] invalid hosts entry: $line" >&2; exit 1; }
    ip="${fields[0]}"
    for name in "${fields[@]:1}"; do
        if awk -v name="$name" -v ip="$ip" '
          {
            sub(/#.*/, "")
            if (NF < 2 || $1 == "127.0.1.1") next
            for (i=2;i<=NF;i++) if ($i==name && $1!=ip) bad=1
          }
          END {exit !bad}
        ' "$tmp"; then
            echo "[ERROR] /etc/hosts 已有冲突映射: $name -> $ip" >&2
            exit 1
        fi
        # Clean Debian/Ubuntu loopback alias 127.0.1.1 for managed node names so cluster IP takes precedence.
        awk -v name="$name" '
          /^127\.0\.1\.1([[:space:]]|$)/ {
            comment = ""
            pos = index($0, "#")
            raw = pos ? substr($0, 1, pos - 1) : $0
            if (pos) comment = " " substr($0, pos)
            n = split(raw, f, /[[:space:]]+/)
            out = f[1]
            kept = 0
            for (i = 2; i <= n; i++) {
              if (f[i] != "" && f[i] != name) { out = out " " f[i]; kept++ }
            }
            if (kept > 0) print out comment
            next
          }
          {print}
        ' "$tmp" > "${tmp}.clean"
        mv "${tmp}.clean" "$tmp"
    done
done <<< "$block"
while IFS= read -r line; do
    clean="${line%%#*}"
    read -r -a fields <<< "$clean" || true
    [ "${#fields[@]}" -ge 2 ] || continue
    printf '%s %s\n' "${fields[*]}" "$marker" >> "$tmp"
done <<< "$block"
chmod 644 "$tmp"
if ! mv -f "$tmp" "$hosts_file" 2>/dev/null; then
    cat "$tmp" > "$hosts_file"
fi
echo '[OK] /etc/hosts cluster block updated'
# Ensure /etc/resolv.conf has at least one nameserver so CoreDNS / NodeLocalDNS never crash on empty resolv.conf.
resolv_file="${RISE_RESOLV_FILE:-/etc/resolv.conf}"
if [ "$hosts_file" = /etc/hosts ] || [ -n "${RISE_RESOLV_FILE:-}" ]; then
    if [ ! -L "$resolv_file" ]; then
        if [ ! -f "$resolv_file" ] || ! grep -qE '^[[:space:]]*nameserver[[:space:]]+[^[:space:]#]+' "$resolv_file"; then
            fallback_dns=''
            if command -v ip >/dev/null 2>&1; then
                fallback_dns="$(ip -4 route show default 2>/dev/null | awk '$3 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ {print $3; exit}')"
            fi
            [ -n "$fallback_dns" ] || fallback_dns='114.114.114.114'
            printf '# rise-deploy fallback dns\nnameserver %s\n' "$fallback_dns" >> "$resolv_file"
            chmod 644 "$resolv_file" 2>/dev/null || true
            printf '[OK] %s 缺少 nameserver，已自动补写兜底 DNS: %s\n' "$resolv_file" "$fallback_dns"
        fi
    fi
fi
