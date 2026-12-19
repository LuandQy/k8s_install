#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [ "$#" -ne 3 ]; then
    echo '用法：./deploy-native.sh precheck|install INVENTORY CONFIG' >&2
    exit 2
fi
case "$1" in
    precheck) playbook=precheck.yaml ;;
    install) playbook=create_cluster.yaml ;;
    *) echo '支持 precheck 和 install' >&2; exit 2 ;;
esac
case "$(uname -m)" in
    x86_64) arch=amd64 ;;
    aarch64) arch=arm64 ;;
    *) echo '控制端架构不受支持' >&2; exit 1 ;;
esac
test -r "$2" && test -r "$3"
umask 077
assets_dir="${RISE_ASSETS_DIR:-$root/assets}"
kk_bin="$assets_dir/tools/$arch/kk"
[ -x "$kk_bin" ] || kk_bin="$root/tools/$arch/kk"
art_dir="$assets_dir/artifact"
[ -d "$art_dir" ] || art_dir="$root/artifact"
workdir="${KK_WORKDIR:-$root/run}"
if [ -d "$art_dir/kubekey" ]; then
    mkdir -p "$workdir"
    if [ -d "$workdir/kubekey" ] && [ ! -L "$workdir/kubekey" ]; then
        rm -rf "$workdir/kubekey"
    fi
    ln -sfn "$(cd "$art_dir/kubekey" && pwd -P)" "$workdir/kubekey"
    exec "$kk_bin" run "playbooks/$playbook" \
        --project-addr "$root/kk-project" -i "$2" -c "$3" \
        --set download.fetch=false \
        --workdir "$workdir"
fi
exec "$kk_bin" run "playbooks/$playbook" \
    --project-addr "$root/kk-project" -i "$2" -c "$3" \
    -a "$art_dir/kubekey-artifact.tgz" \
    --workdir "$workdir"
