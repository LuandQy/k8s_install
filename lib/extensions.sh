#!/usr/bin/env bash
# Pluggable extension discovery, validation, and lifecycle runner.
# Sourced by lib/common.sh; does not execute side effects on load.

extensions_discover_json() {
    PYTHONDONTWRITEBYTECODE=1 python3 - "$ROOT" <<'PY'
import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
ext_root = root / "extensions"
items = []
seen = set()
id_re = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
if ext_root.is_dir():
    for plugin_dir in sorted(ext_root.iterdir(), key=lambda p: p.name):
        if not plugin_dir.is_dir() or plugin_dir.is_symlink():
            continue
        meta_path = plugin_dir / "plugin.json"
        if not meta_path.is_file() or meta_path.is_symlink():
            continue
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        pid = str(data.get("id") or "").strip()
        if not id_re.fullmatch(pid) or pid != plugin_dir.name or pid in seen:
            raise SystemExit(f"扩展插件 ID 无效或冲突: {meta_path}")
        entry = str(data.get("entry") or "").strip()
        if not entry or "/" in entry or ".." in entry or "\\" in entry:
            raise SystemExit(f"扩展插件入口路径无效: {meta_path}")
        entry_path = plugin_dir / entry
        if not entry_path.is_file() or entry_path.is_symlink():
            raise SystemExit(f"扩展插件缺少入口脚本: {entry_path}")
        phase = str(data.get("phase") or "pre-deploy").strip()
        if phase not in ("pre-deploy", "post-deploy"):
            raise SystemExit(f"扩展插件 phase 无效: {phase} ({meta_path})")
        seen.add(pid)
        items.append({
            "id": pid,
            "name": str(data.get("name") or pid),
            "version": str(data.get("version") or "1.0.0"),
            "phase": phase,
            "stage_after": str(data.get("stage_after") or "deps"),
            "default_enabled": bool(data.get("default_enabled", False)),
            "read_only": bool(data.get("read_only", False)),
            "entry": entry,
            "tags": [str(t) for t in (data.get("tags") or [])],
            "description": str(data.get("description") or ""),
        })
print(json.dumps(items, ensure_ascii=False))
PY
}

extensions_validate_csv() {
    local csv="${1:-}"
    [ -n "$csv" ] || return 0
    local catalog item
    catalog="$(extensions_discover_json)" || die '扩展插件目录解析失败'
    local -a items=()
    local seen=','
    IFS=, read -r -a items <<< "$csv"
    for item in "${items[@]}"; do
        [[ "$item" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || die "PRE_DEPLOY_EXTENSIONS 包含非法插件名: $item"
        [[ "$seen" != *",$item,"* ]] || die "PRE_DEPLOY_EXTENSIONS 包含重复插件: $item"
        seen="$seen$item,"
        printf '%s' "$catalog" | jq -e --arg id "$item" 'any(.[]; .id == $id)' >/dev/null ||
            die "PRE_DEPLOY_EXTENSIONS 引用了不存在的扩展插件: $item"
    done
}

extensions_run_phase() {
    local target_phase="${1:-pre-deploy}"
    local csv="${PRE_DEPLOY_EXTENSIONS:-}"
    [ -n "$csv" ] || return 0
    local catalog
    catalog="$(extensions_discover_json)" || die '扩展插件目录解析失败'
    local -a items=()
    IFS=, read -r -a items <<< "$csv"
    local item entry phase name run_out ext_run_dir ext_base eff_env
    for item in "${items[@]}"; do
        [ -n "$item" ] || continue
        phase="$(printf '%s' "$catalog" | jq -r --arg id "$item" '.[] | select(.id == $id) | .phase')"
        [ "$phase" = "$target_phase" ] || continue
        entry="$(printf '%s' "$catalog" | jq -r --arg id "$item" '.[] | select(.id == $id) | .entry')"
        name="$(printf '%s' "$catalog" | jq -r --arg id "$item" '.[] | select(.id == $id) | .name')"
        if [ -n "${RUN_DIR:-}" ]; then
            ext_base="$RUN_DIR"
        else
            ext_base="$ROOT/runtime/cli/extensions"
            (umask 077; mkdir -p "$ext_base")
        fi
        run_out="$ext_base/ext-${item}.log"
        ext_run_dir="$ext_base/ext-${item}"
        eff_env="${ENV_FILE:-}"
        if [ -n "${WF_DIR:-}" ] && [ -f "$WF_DIR/effective.env" ]; then
            eff_env="$WF_DIR/effective.env"
        fi
        log "运行前置可插拔扩展 [${item}]（${name}）"
        ROOT="$ROOT" ENV_FILE="$eff_env" RUN_DIR="$ext_run_dir" \
            bash "$ROOT/extensions/$item/$entry" apply 2>&1 | tee "$run_out" ||
            die "扩展插件 ${item} 执行失败，详见 $run_out"
    done
}
