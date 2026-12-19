#!/usr/bin/env bash
# Standalone export; relative paths are anchored to this script directory.
set -euo pipefail

if [ "$#" -gt 0 ]; then
    case "$1" in
        -h|--help)
            printf '%s\n' '用法: bash package.sh' \
                '在脚本同目录准备 package-config.yaml 以及本机架构对应的 assets/tools/<arch>/kk（或设置 RISE_ASSETS_DIR）。' \
                '默认输出至 assets/artifact/（或 PACKAGE_WORK_DIR/artifact）。'
            exit 0
            ;;
        *) printf '不支持的参数: %s，请使用 --help\n' "$1" >&2; exit 1 ;;
    esac
fi

fail() { printf '错误: %s\n' "$*" >&2; exit 1; }
[ "$(uname -s)" = Linux ] || fail 'KubeKey 打包需要在 Linux 上执行'
case "$(uname -m)" in
    x86_64|amd64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) fail "不支持的本机架构: $(uname -m)" ;;
esac

work_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
assets_root="${RISE_ASSETS_DIR:-$work_dir/assets}"
kk="$assets_root/tools/$arch/kk"
[ -e "$kk" ] || kk="$work_dir/tools/$arch/kk"
config="$work_dir/package-config.yaml"
[ -f "$kk" ] && [ -x "$kk" ] || fail "缺少可执行文件 ${kk}，请准备 assets/tools/$arch/kk 并执行 chmod +x"
[ -f "$config" ] && [ -r "$config" ] || fail "缺少可读配置 $config"
printf '使用二进制: %s\n打包配置: %s\n' "$kk" "$config"
package_work_dir="${PACKAGE_WORK_DIR:-}"
if [ -z "$package_work_dir" ]; then
    package_work_dir=$(awk '$1=="work_dir:" {sub(/^[[:space:]]*work_dir:[[:space:]]*/,"");sub(/[[:space:]]+#.*/,"");gsub(/["\047]/,"");sub(/[[:space:]]*$/,"");print;exit}' "$config")
fi
package_work_dir="${package_work_dir:-$assets_root}"
case "$package_work_dir" in /*) ;; *) package_work_dir="$work_dir/$package_work_dir";; esac
mkdir -p "$package_work_dir"
package_work_dir="$(cd -- "$package_work_dir" && pwd -P)"
case "$package_work_dir" in /|/etc|/usr|/var|/var/lib) fail '拒绝将系统目录作为打包工作目录';; esac
printf '打包工作目录: %s\n' "$package_work_dir"
cd "$work_dir"
"$kk" artifact export --workdir "$package_work_dir" -c "$config"
artifact_dir="$package_work_dir/artifact"
[ -s "$artifact_dir/kubekey-artifact.tgz" ] || fail "缺少导出归档: $artifact_dir/kubekey-artifact.tgz"
if [ "${KEEP_ARTIFACT_TGZ:-false}" != true ]; then
    kubekey_dir="$artifact_dir/kubekey"
    rm -rf "$kubekey_dir"
    mkdir -p "$kubekey_dir"
    if command -v pigz >/dev/null 2>&1; then
        pigz -dc "$artifact_dir/kubekey-artifact.tgz" | tar -x -C "$kubekey_dir"
    else
        tar -xzf "$artifact_dir/kubekey-artifact.tgz" -C "$kubekey_dir"
    fi
    if [ "${KEEP_ARTIFACT_ISO:-false}" != true ]; then
        rm -rf "$kubekey_dir/repository"
        if [ -f "$kubekey_dir/manifests.yaml" ]; then
            chmod u+w "$kubekey_dir/manifests.yaml" 2>/dev/null || true
            python3 - "$kubekey_dir/manifests.yaml" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
txt = p.read_text(encoding='utf-8')
p.write_text(re.sub(r'^(\s*iso:\s*)\[[^\]]*\]\s*$', r'\1[]', txt, flags=re.MULTILINE), encoding='utf-8')
PY
        fi
    fi
    rm -f "$artifact_dir/kubekey-artifact.tgz" "$artifact_dir/manifests.yaml"
fi
bash "$work_dir/tools/artifact-refresh.sh" --artifact-dir "$artifact_dir"
printf '制作完成: %s\n已生成目录化离线制品与 SHA256SUMS；请保留 artifact/ 下的全部文件。\n' "$artifact_dir"
