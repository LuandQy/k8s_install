#!/usr/bin/env bash
# Configure only the selected role; existing means observe, never rewrite.
# Offline-LAN design: short poll bounds (minpoll 4 maxpoll 6), active burst/step,
# and outcome-based verification via `chronyc -n -c tracking` (ref IP + offset + leap).
set -euo pipefail
action="$1"; kind="$2"; sources="$3"; clients="$4"; allow_local="$5"; correction="$6"; cluster="$7"
export LC_ALL=C
test "$(id -u)" = 0
command -v chronyc >/dev/null
command -v chronyd >/dev/null
config=/etc/chrony.conf; unit=chronyd
if [ -d /etc/chrony ]; then config=/etc/chrony/chrony.conf; unit=chrony; fi

# Validate actual synchronization outcome from 14-field `chronyc -n -c tracking` CSV.
# Mode: local | client | upstream
tracking_ready() {
    local csv="$1" mode="$2" expected="$3"
    printf '%s\n' "$csv" | awk -F, -v mode="$mode" -v expected="$expected" -v limit="$correction" '
        function finite_number(value, formatted) {
            if (value !~ /^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$/) return 0
            formatted = sprintf("%.17g", value + 0)
            return formatted ~ /^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$/
        }
        function fail(reason) { print reason; exit 1 }
        END {
            if (!finite_number(limit) || limit + 0 <= 0) fail("correction limit must be finite and positive")
            if (NR != 1 || NF != 14) fail("tracking must contain exactly one 14-field CSV record")
            if ($14 != "Normal") fail("leap status is " $14 " (expected Normal)")
            if (!finite_number($5)) fail("system time offset is not a finite number")
            offset = $5 + 0; if (offset < 0) offset = -offset
            if (mode == "local") {
                if ($1 != "7F7F0101") fail("reference ID is not local reference 7F7F0101")
                if ($2 != "") fail("local reference name must be empty")
                if ($3 != "10") fail("local stratum must be 10")
            } else {
                if ($1 == "00000000" || $3 == "0" || $3 + 0 >= 16) fail("not synchronized to any valid source (ref=" $1 " stratum=" $3 ")")
                if (mode == "client" && $2 != expected) fail("synced to " ($2 == "" ? "none" : $2) ", expected " expected)
                if (mode == "upstream" && $1 == "7F7F0101") fail("fell back to local reference instead of upstream source")
            }
            if (offset > limit + 0) fail("clock offset " offset "s exceeds limit " limit "s")
        }
    '
}

verify_mode=upstream
if [ "$kind" = server ] && [ -z "$sources" ] && [ "$allow_local" = true ]; then
    verify_mode=local
elif [ "$kind" = client ]; then
    verify_mode=client
fi

if [ "$kind" != existing ]; then
    test ! -L "$config"
    tmp=$(mktemp "${config}.rise.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    {
        printf '# rise-managed:%s\n' "$cluster"
        printf 'driftfile /var/lib/chrony/drift\nrtcsync\nmakestep 1.0 3\n'
        # Offline LAN: bound poll interval to 16s-64s so chronyd never backs off to 256s-1024s.
        servers=()
        IFS=, read -r -a servers <<< "$sources"
        for server in "${servers[@]}"; do
            [ -z "$server" ] || printf 'server %s iburst minpoll 4 maxpoll 6\n' "$server"
        done
        if [ "$kind" = server ]; then
            for client in $clients; do printf 'allow %s/32\n' "$client"; done
            if [ -z "$sources" ]; then
                [ "$allow_local" = true ] || { echo '本地时间源未获显式配置' >&2; exit 1; }
                printf 'local stratum 10\n'
            fi
        fi
    } > "$tmp"
    # Parse before changing a working configuration (chrony >= 4.0 supports -p; 3.x e.g. Kylin V10 chrony 3.5 lacks -p).
    if ! _chrony_parse_out="$(chronyd -p -f "$tmp" 2>&1)"; then
        case "$_chrony_parse_out" in
            *"invalid option"*|*"unrecognized option"*)
                printf '[INFO] 当前 chronyd 不支持 -p 配置预检（常见于 chrony 3.x），跳过预解析\n' >&2
                ;;
            *)
                printf '%s\n' "$_chrony_parse_out" >&2
                exit 1
                ;;
        esac
    fi
    if [ "$action" = apply ]; then
        if [ -f "$config" ] && grep -q '^# rise-managed:' "$config"; then
            if ! grep -qxF "# rise-managed:$cluster" "$config"; then
                printf '[INFO] 检测到旧集群的 chrony 受管配置，将覆盖更新为当前集群: %s\n' "$cluster" >&2
            fi
        elif [ -f "$config" ]; then
            backup="${config}.before-rise-${cluster}"
            [ -e "$backup" ] || cp -p "$config" "$backup"
            cur_unmanaged_track=$(chronyc -n -c tracking 2>/dev/null || true)
            cur_unmanaged_ref=$(printf '%s\n' "$cur_unmanaged_track" | awk -F, 'NR==1 && NF==14 && $14=="Normal" && $1!="00000000" && $1!="7F7F0101" && ($3+0)>0 && ($3+0)<16 {print ($2 != "" ? $2 : $1) " (stratum=" $3 ")"}')
            if [ -n "$cur_unmanaged_ref" ]; then
                printf '[WARN] 检测到节点已有非受管 chrony 配置且当前已同步至时间源 %s；原配置已备份至 %s，如需保留现场时间源请改用 NTP_MODE=existing\n' "$cur_unmanaged_ref" "$backup" >&2
            fi
        fi
        if ! cmp -s "$config" "$tmp"; then
            chmod 644 "$tmp"; mv "$tmp" "$config"
            systemctl enable "$unit" >&2
            systemctl restart "$unit" >&2
        else
            systemctl enable --now "$unit" >&2
            if [ "$verify_mode" != local ]; then
                cur_tracking=$(chronyc -n -c tracking 2>/dev/null || true)
                if ! tracking_ready "$cur_tracking" "$verify_mode" "$sources" >/dev/null; then
                    printf '[INFO] chrony 配置未变但尚未对齐目标时间源，重启以清除退避并触发 iburst\n' >&2
                    systemctl restart "$unit" >&2
                fi
            fi
        fi
    else
        cmp -s "$config" "$tmp" || { echo 'NTP 配置与计划不一致，请显式重跑 services-init' >&2; exit 1; }
    fi
fi
systemctl is-active --quiet "$unit"

# Trigger immediate polling on apply instead of waiting passively for chrony poll intervals.
if [ "$action" = apply ] && [ "$kind" != existing ] && [ "$verify_mode" != local ]; then
    chronyc burst 4/4 >/dev/null 2>&1 || true
fi

command -v timeout >/dev/null || { echo '[ERROR] NTP 就绪检查缺少 timeout' >&2; exit 1; }
deadline=$((SECONDS + 40)); ready=false; tracking=''; reason='no tracking response'; stepped=false
for ((attempt=1; attempt<=20; attempt++)); do
    remaining=$((deadline - SECONDS))
    [ "$remaining" -gt 0 ] || break
    query_timeout=2; [ "$remaining" -ge 2 ] || query_timeout="$remaining"
    if tracking=$(timeout "$query_timeout" chronyc -n -c tracking 2>&1); then
        if reason=$(tracking_ready "$tracking" "$verify_mode" "$sources"); then
            ready=true
            break
        fi
        # If offset exceeds threshold on apply, step clock once instead of waiting for slew.
        if [ "$action" = apply ] && [ "$kind" != existing ] && [ "$verify_mode" != local ] && [ "$stepped" != true ] && [[ "$reason" == *"exceeds limit"* ]]; then
            chronyc makestep >/dev/null 2>&1 || true
            stepped=true
        fi
    else
        query_status=$?
        reason="chronyc tracking failed with exit code $query_status"
    fi
    printf '[等待 NTP 对齐 %s/20] %s; tracking=%s\n' "$attempt" "$reason" "$tracking" >&2
    remaining=$((deadline - SECONDS))
    if [ "$attempt" -lt 20 ] && [ "$remaining" -gt 0 ]; then
        pause=2; [ "$remaining" -ge 2 ] || pause="$remaining"
        sleep "$pause"
    fi
done

printf 'tracking=%s\n' "$tracking"
chronyc -n sources || true
if [ "$ready" != true ]; then
    printf '[ERROR] NTP 未完成同步（kind=%s mode=%s sources=%s）：%s\n' "$kind" "$verify_mode" "$sources" "$reason" >&2
    exit 1
fi
if [ "$kind" = server ] && [ -z "$sources" ]; then printf 'time_basis=local_unreferenced\n'
elif [ "$kind" = existing ]; then printf 'time_basis=site_configuration\n'
else printf 'time_basis=observed_source\n'; fi
