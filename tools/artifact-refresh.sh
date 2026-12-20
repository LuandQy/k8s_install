#!/usr/bin/env bash
# Refresh artifact checksums and perform incremental directory maintenance (merge/prune/verify-full).
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "${RISE_ASSETS_DIR:-}" ]; then
    assets_root="${RISE_ASSETS_DIR%/}"
elif [ -d "$root/assets" ]; then
    assets_root="$root/assets"
elif [ -d "$(dirname -- "$root")/assets" ]; then
    assets_root="$(dirname -- "$root")/assets"
else
    assets_root="$root/assets"
fi
artifact="$assets_root/artifact"
if [ ! -d "$artifact" ] && [ -z "${RISE_ASSETS_DIR:-}" ] && [ -d "$root/artifact" ]; then
    artifact="$root/artifact"
fi
mode="refresh"
merge_src=""
include_iso=false
dry_run=false
gc_blobs=false
remove_versions=()

usage() {
    cat <<'USAGE'
用法:
  tools/artifact-refresh.sh [--artifact-dir 目录]
      刷新 assets/artifact/kubekey/SHA256SUMS 与 assets/artifact/SHA256SUMS（目录不存在时回退兼容 kubekey-artifact.tgz）。

  tools/artifact-refresh.sh --verify-full [--artifact-dir 目录]
      全量核对 assets/artifact/SHA256SUMS 与 assets/artifact/kubekey/ 内全部文件摘要。

  tools/artifact-refresh.sh --merge <增量目录或.tgz> [--include-iso] [--dry-run] [--artifact-dir 目录]
      将增量导出的 K8s 二进制/镜像/Chart 合并进 assets/artifact/kubekey/，保留已有版本并自动刷新摘要。

  tools/artifact-refresh.sh --prune [--remove-kube-version vX.Y.Z]... [--gc-blobs] [--dry-run] [--artifact-dir 目录]
      删除指定旧 Kubernetes 版本并通过 CAS 可达性 GC 清理孤儿镜像 blob，自动刷新摘要。
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --artifact-dir) artifact="${2:-}"; shift 2;;
        --verify-full) mode="verify-full"; shift;;
        --merge) mode="merge"; merge_src="${2:-}"; shift 2;;
        --prune) mode="prune"; shift;;
        --remove-kube-version) remove_versions+=("${2:-}"); shift 2;;
        --gc-blobs) gc_blobs=true; shift;;
        --include-iso) include_iso=true; shift;;
        --dry-run) dry_run=true; shift;;
        -h|--help) usage; exit 0;;
        *) printf '不支持的参数: %s\n' "$1" >&2; exit 2;;
    esac
done

[ -d "$artifact" ] || { echo "artifact 目录不存在: $artifact" >&2; exit 1; }
kubekey_dir="$artifact/kubekey"
export PYTHONDONTWRITEBYTECODE=1

case "$mode" in
    refresh)
        if [ -d "$kubekey_dir" ]; then
            python3 "$root/lib/artifact-store.py" refresh "$kubekey_dir" --artifact-root "$artifact"
            printf '[OK] 已刷新 %s/SHA256SUMS 与 %s/SHA256SUMS\n' "$kubekey_dir" "$artifact"
            printf '下一步: 运行 lib/offline-audit.py（按需）检查版本与架构完整性。\n'
        else
            [ -s "$artifact/kubekey-artifact.tgz" ] || { echo "缺少 $artifact/kubekey/ 或 $artifact/kubekey-artifact.tgz" >&2; exit 1; }
            [ -s "$artifact/manifests.yaml" ] || { echo "缺少 $artifact/manifests.yaml" >&2; exit 1; }
            cd "$artifact"
            find . -type f ! -name SHA256SUMS ! -name .SHA256SUMS.tmp ! -name '.DS_Store' ! -name '._*' -print | LC_ALL=C sort | while IFS= read -r file; do
                if command -v sha256sum >/dev/null 2>&1; then sha256sum "$file"; else shasum -a 256 "$file"; fi
            done > .SHA256SUMS.tmp
            mv .SHA256SUMS.tmp SHA256SUMS
            printf '[OK] 已刷新 %s/SHA256SUMS（%s 项）\n' "$artifact" "$(wc -l < SHA256SUMS | tr -d ' ')"
            printf '下一步: 运行 lib/offline-audit.py 校验版本/架构。\n'
        fi
        ;;
    verify-full)
        [ -d "$kubekey_dir" ] || { echo "全量目录校验需要 $kubekey_dir" >&2; exit 1; }
        [ -f "$artifact/SHA256SUMS" ] || { echo "缺少 $artifact/SHA256SUMS" >&2; exit 1; }
        expected_sha="$(awk '{name=$2;sub(/^\.\//,"",name);if(name=="kubekey/SHA256SUMS"){print $1;exit}}' "$artifact/SHA256SUMS")"
        [ -n "$expected_sha" ] || { echo "$artifact/SHA256SUMS 缺少 kubekey/SHA256SUMS 条目" >&2; exit 1; }
        python3 "$root/lib/artifact-store.py" verify-dir "$kubekey_dir" --expected-sha "$expected_sha" --full
        (cd "$artifact" && if command -v sha256sum >/dev/null 2>&1; then sha256sum -c SHA256SUMS; else shasum -a 256 -c SHA256SUMS; fi)
        printf '[OK] 全量离线制品目录校验通过\n'
        ;;
    merge)
        [ -n "$merge_src" ] || { echo '--merge 需要指定源目录或 .tgz 文件' >&2; exit 2; }
        cmd=(python3 "$root/lib/artifact-store.py" merge "$merge_src" "$kubekey_dir")
        [ "$include_iso" != true ] || cmd+=(--include-iso)
        [ "$dry_run" != true ] || cmd+=(--dry-run)
        "${cmd[@]}"
        ;;
    prune)
        [ -d "$kubekey_dir" ] || { echo "裁剪需要目录: $kubekey_dir" >&2; exit 1; }
        cmd=(python3 "$root/lib/artifact-store.py" prune "$kubekey_dir")
        if [ "${#remove_versions[@]}" -gt 0 ]; then
            for v in "${remove_versions[@]}"; do
                cmd+=(--remove-kube-version "$v")
            done
        fi
        [ "$gc_blobs" != true ] || cmd+=(--gc-blobs)
        [ "$dry_run" != true ] || cmd+=(--dry-run)
        "${cmd[@]}"
        ;;
esac
