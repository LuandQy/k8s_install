#!/usr/bin/env bash
# Split/full release packager: app (~1 MB code only), assets (~9.2 GB cold blobs), or full.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="app"
OUT_DIR="$(dirname -- "$ROOT")"
NAME_PREFIX="$(basename -- "$ROOT")"
DRY_RUN=false

usage() {
    cat <<'USAGE'
用法: bash tools/pack-release.sh [--mode app|assets|full] [--output 输出目录] [--name 前缀] [--dry-run]
  --mode app     仅打包精简热代码（排除 assets/、runtime/、测试缓存；默认，约 1-2 MB）
  --mode assets  仅打包冷资产目录 assets/（含 artifact/、deps/、tools/<arch>/；约 9.2 GB）
  --mode full    打包完整离线交付包（代码 + assets/）
  --output 目录  归档输出目录，默认当前发布包的父目录
  --name 前缀    归档文件名前缀，默认当前目录名（如 delivery-v4.0.10）
  --dry-run      仅打印打包命令与排除项，不实际写 tar.gz
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --mode) MODE="${2:-}"; shift 2;;
        --output) OUT_DIR="${2:-}"; shift 2;;
        --name) NAME_PREFIX="${2:-}"; shift 2;;
        --dry-run) DRY_RUN=true; shift;;
        -h|--help) usage; exit 0;;
        *) printf '[ERROR] 不支持的参数: %s\n' "$1" >&2; exit 2;;
    esac
done

case "$MODE" in app|assets|full) ;; *) printf '[ERROR] --mode 必须为 app/assets/full\n' >&2; exit 2;; esac
[[ "$NAME_PREFIX" =~ ^[A-Za-z0-9._-]+$ ]] || { printf '[ERROR] --name 仅允许字母、数字与 ._-: %s\n' "$NAME_PREFIX" >&2; exit 2; }

PARENT_DIR="$(cd -- "$(dirname -- "$ROOT")" && pwd)"
BASE_NAME="$(basename -- "$ROOT")"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd -- "$OUT_DIR" && pwd)"

resolve_pack_assets_dir() {
    if [ -n "${RISE_ASSETS_DIR:-}" ] && [ -d "${RISE_ASSETS_DIR%/}" ]; then
        printf '%s\n' "${RISE_ASSETS_DIR%/}"
    elif [ -d "$ROOT/assets" ]; then
        printf '%s\n' "$ROOT/assets"
    elif [ -d "$PARENT_DIR/assets" ] && { [ -d "$PARENT_DIR/assets/artifact" ] || [ -d "$PARENT_DIR/assets/deps" ] || [ -d "$PARENT_DIR/assets/tools" ]; }; then
        printf '%s\n' "$PARENT_DIR/assets"
    else
        return 1
    fi
}

EXCLUDES=(
    --exclude=.git
    --exclude=.gitignore
    --exclude=.DS_Store
    --exclude='._*'
    --exclude=.npp-md-preview.html
    --exclude=__pycache__
    --exclude='*.pyc'
    --exclude=.test-tmp
    --exclude="${BASE_NAME}/runtime"
    --exclude="${BASE_NAME}/logs"
    --exclude="${BASE_NAME}/runs"
    --exclude="${BASE_NAME}/state"
    --exclude="${BASE_NAME}/state.*"
    --exclude="${BASE_NAME}/cluster-vars.env"
    --exclude="${BASE_NAME}/AGENTS.md"
)

TAR_FLAGS=()
TAR_RENAME_FLAGS=()
TAR_VER="$(tar --version 2>&1 || true)"
case "$TAR_VER" in
    *bsdtar*)
        TAR_FLAGS=(--no-xattrs --no-mac-metadata --uid 0 --gid 0 --uname root --gname root)
        if [ "$NAME_PREFIX" != "$BASE_NAME" ]; then
            TAR_RENAME_FLAGS=(-s "|^${BASE_NAME}|${NAME_PREFIX}|S")
        fi
        ;;
    *GNU*)
        TAR_FLAGS=(--no-xattrs --owner=0 --group=0)
        if [ "$NAME_PREFIX" != "$BASE_NAME" ]; then
            TAR_RENAME_FLAGS=(--transform="flags=r;s|^${BASE_NAME}|${NAME_PREFIX}|")
        fi
        ;;
esac

case "$MODE" in
    app)
        TARGET="${OUT_DIR}/${NAME_PREFIX}-app.tar.gz"
        CMD=(tar ${TAR_FLAGS[@]+"${TAR_FLAGS[@]}"} ${TAR_RENAME_FLAGS[@]+"${TAR_RENAME_FLAGS[@]}"} "${EXCLUDES[@]}" --exclude="${BASE_NAME}/assets" -czf "$TARGET" -C "$PARENT_DIR" "$BASE_NAME")
        ;;
    assets)
        ASSETS_SRC="$(resolve_pack_assets_dir)" || { printf '[ERROR] 缺少 assets 目录（已查找 %s/assets、%s/assets 与 RISE_ASSETS_DIR）\n' "$ROOT" "$PARENT_DIR" >&2; exit 1; }
        ASSETS_PARENT="$(cd -- "$(dirname -- "$ASSETS_SRC")" && pwd)"
        ASSETS_BASE="$(basename -- "$ASSETS_SRC")"
        ASSETS_RENAME_FLAGS=()
        if [ "$ASSETS_BASE" != "assets" ]; then
            case "$TAR_VER" in
                *bsdtar*) ASSETS_RENAME_FLAGS=(-s "|^${ASSETS_BASE}|assets|S") ;;
                *GNU*) ASSETS_RENAME_FLAGS=(--transform="flags=r;s|^${ASSETS_BASE}|assets|") ;;
            esac
        fi
        TARGET="${OUT_DIR}/${NAME_PREFIX}-assets.tar.gz"
        CMD=(tar ${TAR_FLAGS[@]+"${TAR_FLAGS[@]}"} ${ASSETS_RENAME_FLAGS[@]+"${ASSETS_RENAME_FLAGS[@]}"} "${EXCLUDES[@]}" -czf "$TARGET" -C "$ASSETS_PARENT" "$ASSETS_BASE")
        ;;
    full)
        [ -d "$ROOT/assets" ] || { printf '[ERROR] --mode full 需要包内存在 assets 目录: %s/assets（分离交付请分别使用 --mode app 与 --mode assets）\n' "$ROOT" >&2; exit 1; }
        TARGET="${OUT_DIR}/${NAME_PREFIX}.tar.gz"
        CMD=(tar ${TAR_FLAGS[@]+"${TAR_FLAGS[@]}"} ${TAR_RENAME_FLAGS[@]+"${TAR_RENAME_FLAGS[@]}"} "${EXCLUDES[@]}" -czf "$TARGET" -C "$PARENT_DIR" "$BASE_NAME")
        ;;
esac

if [ "$DRY_RUN" = true ]; then
    printf 'MODE=%s TARGET=%s\nCMD: COPYFILE_DISABLE=1' "$MODE" "$TARGET"
    printf ' %q' "${CMD[@]}"
    printf '\n'
    exit 0
fi

COPYFILE_DISABLE=1 "${CMD[@]}"
printf '[OK] 已生成归档 (%s): %s (%s)\n' "$MODE" "$TARGET" "$(ls -lh "$TARGET" | awk '{print $5}')"

# 自动刷新同目录 SHA256SUMS，避免热包重打后校验清单漂移
SUMS_FILE="${OUT_DIR}/SHA256SUMS"
TARGET_BASE="$(basename -- "$TARGET")"
if command -v sha256sum >/dev/null 2>&1; then
    TARGET_SHA="$(sha256sum "$TARGET" | awk '{print $1}')"
else
    TARGET_SHA="$(shasum -a 256 "$TARGET" | awk '{print $1}')"
fi
TMP_SUMS="$(mktemp "${OUT_DIR}/.SHA256SUMS.XXXXXX")"
if [ -f "$SUMS_FILE" ]; then
    awk -v name="$TARGET_BASE" '$2 != name' "$SUMS_FILE" > "$TMP_SUMS"
fi
printf '%s  %s\n' "$TARGET_SHA" "$TARGET_BASE" >> "$TMP_SUMS"
chmod 0644 "$TMP_SUMS"
mv -f "$TMP_SUMS" "$SUMS_FILE"
printf '[OK] 已同步校验清单: %s (%s)\n' "$SUMS_FILE" "$TARGET_SHA"
