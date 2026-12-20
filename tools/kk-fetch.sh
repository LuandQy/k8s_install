#!/usr/bin/env bash
# 获取并核对官方 KubeKey 二进制。供应商/开发工具，不属于部署流程。
# 交付默认随带 v4.0.10；切换版本必须同时核对摘要，并在需要时重新打包离线制品与重新验收。
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "${RISE_ASSETS_DIR:-}" ]; then
    ASSETS_ROOT="${RISE_ASSETS_DIR%/}"
elif [ -d "$ROOT/assets" ]; then
    ASSETS_ROOT="$ROOT/assets"
elif [ -d "$(dirname -- "$ROOT")/assets" ]; then
    ASSETS_ROOT="$(dirname -- "$ROOT")/assets"
else
    ASSETS_ROOT="$ROOT/assets"
fi
VERSION=''
ARCH_REQUEST=both
APPLY=false

usage() {
    cat <<'USAGE'
用法: ./tools/kk-fetch.sh --version v4.0.10 [--arch amd64|arm64|both] [--apply]
  --version   KubeKey 版本（如 v4.0.10），必须与官方 Release 标签一致
  --arch      默认 both，只处理指定架构
  --apply     下载并替换 assets/tools/<arch>/kk（保留 .bak）
说明: 该工具需要联网，仅用于供应商重制；离线部署现场不要执行。
USAGE
}
die() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
sha256_file() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version) VERSION="${2:-}"; shift 2;;
        --arch) ARCH_REQUEST="${2:-}"; shift 2;;
        --apply) APPLY=true; shift;;
        -h|--help) usage; exit 0;;
        *) die "不支持的参数: $1（使用 --help）";;
    esac
done
[ -n "$VERSION" ] || { usage; exit 2; }
case "$VERSION" in v4.0.*) ;; *) die '版本必须以 v4.0. 开头，避免把非 4.0 发布混入交付';; esac
case "$ARCH_REQUEST" in amd64|arm64|both) ;; *) die '--arch 只接受 amd64/arm64/both';; esac
case "$(uname -s)" in Linux|Darwin) ;; *) die '仅支持 Linux/macOS 下载端';; esac
command -v curl >/dev/null || die '需要 curl'
command -v tar >/dev/null || die '需要 tar'

arches=(amd64 arm64)
[ "$ARCH_REQUEST" = both ] || arches=("$ARCH_REQUEST")
tmp=$(mktemp -d "${TMPDIR:-/tmp}/kk-fetch.XXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
base="https://github.com/kubesphere/kubekey/releases/download/$VERSION"

for arch in "${arches[@]}"; do
    asset="kubekey-$VERSION-linux-$arch.tar.gz"
    printf '下载 %s\n' "$asset" >&2
    curl -fL --retry 3 --connect-timeout 20 --max-time 1800 -o "$tmp/$asset" "$base/$asset" ||
        die "下载失败: $base/$asset"
    mkdir -p "$tmp/$arch"
    tar -xzf "$tmp/$asset" -C "$tmp/$arch" ||
        die "解包失败: $asset"
    [ -f "$tmp/$arch/kk" ] || die "归档中没有 kk: $asset"
    printf '已下载 tools/%s/kk (%s) sha256=%s\n' "$arch" "$VERSION" "$(sha256_file "$tmp/$arch/kk")"
done

if [ "$APPLY" != true ]; then
    printf '\n未修改交付目录。使用 --apply 安装二进制到 %s/tools/<arch>/kk。\n' "$ASSETS_ROOT"
    exit 0
fi
stamp=$(date +%Y%m%dT%H%M%S)
for arch in "${arches[@]}"; do
    target="$ASSETS_ROOT/tools/$arch/kk"
    install -d -m 0755 "$ASSETS_ROOT/tools/$arch"
    [ ! -f "$target" ] || cp -p "$target" "${target}.bak.$stamp"
    install -m 0755 "$tmp/$arch/kk" "$target"
    printf '已安装 %s（%s）\n' "$target" "$VERSION"
done
printf '\n下一步: 更新配置中的 KK_VERSION=%s 并核对 configs/ 兼容性。\n' "$VERSION"
