#!/usr/bin/env bash
# Atomically add the cluster-owned /etc/hosts block. Parameters: newline block.
set -euo pipefail
block="$1"
hosts_file="${HOSTS_FILE:-/etc/hosts}"
marker='# rise-deploy cluster'
[ -n "$block" ] || { echo '[ERROR] hosts block is empty' >&2; exit 1; }
tmp="$(mktemp "${hosts_file}.rise.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT
# Preserve unrelated entries and reject unmarked conflicting names.
awk -v marker="$marker" '
  index($0, marker) {next}
  {print}
' "$hosts_file" > "$tmp"
while IFS= read -r line; do
    clean="${line%%#*}"
    read -r -a fields <<< "$clean" || true
    [ "${#fields[@]}" -gt 0 ] || continue
    [ "${#fields[@]}" -ge 2 ] || { echo "[ERROR] invalid hosts entry: $line" >&2; exit 1; }
    ip="${fields[0]}"
    for name in "${fields[@]:1}"; do
        if awk -v name="$name" -v ip="$ip" -v marker="$marker" '
          index($0, marker) {next}
          {
            sub(/#.*/, "")
            if (NF < 2 || $1 == "127.0.1.1") next
            for (i=2;i<=NF;i++) if ($i==name && $1!=ip) bad=1
          }
          END {exit !bad}
        ' "$hosts_file"; then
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
