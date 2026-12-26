#!/usr/bin/env bash
# mode: bundle, online (uses node's existing YUM/DNF/APT repos, including internal mirrors), preinstalled (iso removed)
set -euo pipefail
export PATH="/usr/local/bin:$PATH"
mode="$1"; iso="${2:--}"; nfs_server="${3:-0}"
. "${OS_RELEASE_FILE:-/etc/os-release}"
rpm_pkg_mgr() {
    if command -v dnf >/dev/null 2>&1; then
        printf 'dnf\n'
    elif command -v yum >/dev/null 2>&1; then
        printf 'yum\n'
    else
        echo '缺少 dnf 或 yum 包管理器' >&2
        return 1
    fi
}
arch="$(uname -m)"
case "$arch" in
    x86_64|amd64) arch=amd64;;
    aarch64|arm64) arch=aarch64;;
esac
test "$(id -u)" -eq 0
required=(socat conntrack ipset ipvsadm tar mount.nfs chronyd chronyc busybox)
if [ "$nfs_server" = 1 ]; then required+=(exportfs); fi
check_missing_deps() {
    missing=()
    local c
    for c in "${required[@]}"; do command -v "$c" >/dev/null || missing+=("$c"); done
    if ! command -v iptables >/dev/null && ! command -v nft >/dev/null; then
        missing+=(iptables/nft)
    fi
    if ! command -v nft >/dev/null && ! command -v ebtables >/dev/null; then
        missing+=(ebtables)
    fi
}
check_missing_deps
if [ "${#missing[@]}" -eq 0 ]; then echo '[OK] 依赖已预装'; exit 0; fi
if [ "$mode" = preinstalled ]; then echo "缺少依赖: ${missing[*]}" >&2; exit 1; fi
is_deb_family() {
    case "${ID:-}" in ubuntu|debian) return 0;; esac
    command -v dpkg >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1
}
if [ "$mode" = bundle ]; then
    test -f "$iso" || { echo "bundle 离线包不存在: $iso" >&2; exit 1; }
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/rise-bundle.XXXXXX")"
    trap 'rm -rf -- "$tmp"' EXIT
    tar -xzf "$iso" -C "$tmp"
    shopt -s nullglob
    bundle_pkgs=("$tmp"/*.deb "$tmp"/*/*.deb "$tmp"/*.rpm "$tmp"/*/*.rpm)
    shopt -u nullglob
    [ "${#bundle_pkgs[@]}" -gt 0 ] || { echo "bundle 包内未找到 .deb 或 .rpm: $iso" >&2; exit 1; }
    pkg_dir="$(dirname "${bundle_pkgs[0]}")"
    if [ -f "$pkg_dir/manifest.txt" ]; then
        if command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1; then
            tmp_sums="$tmp/.sums.txt"
            : > "$tmp_sums"
            for f in "$pkg_dir"/*.deb "$pkg_dir"/*.rpm; do
                [ -f "$f" ] || continue
                if command -v sha256sum >/dev/null 2>&1; then sha256sum "$f" >> "$tmp_sums"
                else shasum -a 256 "$f" >> "$tmp_sums"; fi
            done
            while IFS=$'\t' read -r m_name m_ver m_arch m_sha _; do
                [[ -n "$m_name" && "$m_name" != \#* ]] || continue
                [ -n "${m_sha:-}" ] || continue
                grep -qiE "^${m_sha}[[:space:]]+" "$tmp_sums" || {
                    echo "manifest 校验失败: 缺少或损坏 ${m_name} (${m_sha})" >&2
                    exit 1
                }
            done < "$pkg_dir/manifest.txt"
        elif command -v python3 >/dev/null 2>&1; then
            python3 - "$pkg_dir" "$pkg_dir/manifest.txt" <<'PY'
import hashlib, pathlib, sys
base = pathlib.Path(sys.argv[1])
actual = {hashlib.sha256(p.read_bytes()).hexdigest() for p in base.iterdir() if p.is_file() and p.suffix in ('.deb', '.rpm')}
for line in pathlib.Path(sys.argv[2]).read_text(encoding='utf-8').splitlines():
    line = line.strip()
    if not line or line.startswith('#'):
        continue
    parts = line.split('\t')
    if len(parts) < 4:
        continue
    if parts[3].lower() not in actual:
        raise SystemExit(f'manifest 校验失败: 缺少或损坏 {parts[0]} ({parts[3]})')
PY
        fi
    fi
    if is_deb_family; then
        mkdir -p "$tmp/empty-parts"
        if command -v dpkg-deb >/dev/null 2>&1; then
            : > "$pkg_dir/Packages"
            for f in "$pkg_dir"/*.deb; do
                [ -f "$f" ] || continue
                dpkg-deb -f "$f" >> "$pkg_dir/Packages"
                pkg_sha="$(sha256sum "$f" 2>/dev/null || shasum -a 256 "$f")"
                pkg_sha="${pkg_sha%% *}"
                printf 'Filename: ./%s\nSize: %s\nSHA256: %s\n\n' "$(basename "$f")" "$(wc -c < "$f" | tr -d ' ')" "$pkg_sha" >> "$pkg_dir/Packages"
            done
            chmod 755 "$tmp" "$pkg_dir"
            echo "deb [trusted=yes] file:$pkg_dir /" > "$tmp/sources.list"
            opts=(-o "Dir::Etc::sourcelist=$tmp/sources.list" -o "Dir::Etc::sourceparts=$tmp/empty-parts" -o APT::Get::List-Cleanup=0 -o Acquire::http::Proxy=false -o Acquire::https::Proxy=false)
            apt-get "${opts[@]}" update
            deb_wants=()
            for p in socat conntrack ipset ebtables ipvsadm iptables nfs-common chrony; do
                if grep -qx "Package: $p" "$pkg_dir/Packages"; then
                    deb_wants+=("$p")
                fi
            done
            if [ "$nfs_server" = 1 ] && grep -qx 'Package: nfs-kernel-server' "$pkg_dir/Packages"; then
                deb_wants+=(nfs-kernel-server)
            fi
            [ "${#deb_wants[@]}" -gt 0 ] || deb_wants=("$pkg_dir"/*.deb)
            DEBIAN_FRONTEND=noninteractive apt-get "${opts[@]}" install -y "${deb_wants[@]}"
        else
            debs=()
            for f in "$pkg_dir"/*.deb; do
                [ -f "$f" ] || continue
                if [ "$nfs_server" != 1 ] && [[ "$(basename "$f")" == nfs-kernel-server_* ]]; then
                    continue
                fi
                debs+=("$f")
            done
            [ "${#debs[@]}" -gt 0 ] || { echo "bundle 目录缺少 .deb 包: $pkg_dir" >&2; exit 1; }
            chmod 755 "$tmp" "$pkg_dir"
            DEBIAN_FRONTEND=noninteractive apt-get install -y --no-download \
                -o "Dir::Etc::sourceparts=$tmp/empty-parts" \
                -o Acquire::http::Proxy=false -o Acquire::https::Proxy=false \
                "${debs[@]}"
        fi
    else
        rpms=()
        for f in "$pkg_dir"/*.rpm; do
            [ -f "$f" ] || continue
            rpms+=("$f")
        done
        [ "${#rpms[@]}" -gt 0 ] || { echo "bundle 目录缺少 .rpm 包: $pkg_dir" >&2; exit 1; }
        mgr="$(rpm_pkg_mgr)"
        rpm_install_cmd() {
            if [ "$mgr" = yum ] && grep -qE 'release 7\b' /etc/redhat-release 2>/dev/null; then
                "$mgr" --disablerepo='*' localinstall -y --nogpgcheck "$@"
            else
                "$mgr" --disablerepo='*' install -y --nogpgcheck "$@"
            fi
        }
        # 过滤系统已安装的同包名 RPM，避免强升 rpm / selinux-policy / audit 等基础包引发跨小版本依赖冲突
        uninstalled_rpms=()
        if command -v rpm >/dev/null 2>&1; then
            for f in "${rpms[@]}"; do
                pkg_name="$(rpm -qp --qf '%{NAME}' "$f" 2>/dev/null || true)"
                if [ -n "$pkg_name" ] && rpm -q "$pkg_name" >/dev/null 2>&1; then
                    continue
                fi
                uninstalled_rpms+=("$f")
            done
        else
            uninstalled_rpms=("${rpms[@]}")
        fi
        [ "${#uninstalled_rpms[@]}" -gt 0 ] || uninstalled_rpms=("${rpms[@]}")

        rpm_done=0
        if command -v createrepo_c >/dev/null 2>&1 || command -v createrepo >/dev/null 2>&1; then
            cr_cmd="$(command -v createrepo_c 2>/dev/null || command -v createrepo)"
            if "$cr_cmd" -q "$pkg_dir" >/dev/null 2>&1; then
                mkdir -p "$tmp/repos.d"
                cat > "$tmp/repos.d/rise-local.repo" <<EOF
[rise-local]
name=RISE Local Bundle
baseurl=file://$pkg_dir
enabled=1
gpgcheck=0
EOF
                rpm_wants=()
                if command -v rpm >/dev/null 2>&1; then
                    for p in socat conntrack-tools ipset ebtables ipvsadm iptables nfs-utils chrony tar busybox; do
                        for f in "${rpms[@]}"; do
                            if [ "$(rpm -qp --qf '%{NAME}' "$f" 2>/dev/null || true)" = "$p" ]; then
                                rpm_wants+=("$p")
                                break
                            fi
                        done
                    done
                fi
                if [ "${#rpm_wants[@]}" -gt 0 ]; then
                    if "$mgr" --setopt="reposdir=$tmp/repos.d" --disablerepo='*' --enablerepo=rise-local install -y --nogpgcheck "${rpm_wants[@]}" \
                        || "$mgr" --setopt="reposdir=$tmp/repos.d" --disablerepo='*' --enablerepo=rise-local install -y --nogpgcheck --nobest --skip-broken "${rpm_wants[@]}"; then
                        check_missing_deps
                        [ "${#missing[@]}" -gt 0 ] || rpm_done=1
                    fi
                fi
            fi
        fi

        if [ "$rpm_done" != 1 ]; then
            if ! rpm_install_cmd "${uninstalled_rpms[@]}"; then
                if [ "$mgr" = dnf ]; then
                    "$mgr" --disablerepo='*' install -y --nogpgcheck --nobest --skip-broken "${uninstalled_rpms[@]}" || true
                else
                    rpm_install_cmd --skip-broken "${uninstalled_rpms[@]}" || true
                fi
            fi
            check_missing_deps
            if [ "${#missing[@]}" -gt 0 ] && [ "${#uninstalled_rpms[@]}" -lt "${#rpms[@]}" ]; then
                if [ "$mgr" = dnf ]; then
                    "$mgr" --disablerepo='*' install -y --nogpgcheck --nobest --skip-broken "${rpms[@]}" || true
                else
                    rpm_install_cmd --skip-broken "${rpms[@]}" || true
                fi
            fi
        fi
    fi
    check_missing_deps
    [ "${#missing[@]}" -eq 0 ] || { echo "缺少依赖: ${missing[*]}" >&2; exit 1; }
    echo '[OK] bundle 离线依赖安装完成'
    exit 0
fi
if is_deb_family; then
    packages=(socat conntrack ipset ipvsadm tar iptables nfs-common chrony)
    if ! command -v nft >/dev/null && ! command -v ebtables >/dev/null; then packages+=(ebtables); fi
    if ! command -v busybox >/dev/null; then packages+=(busybox-static); fi
    [ "$nfs_server" != 1 ] || packages+=(nfs-kernel-server)
else
    packages=(socat conntrack-tools ipset ipvsadm tar iptables nfs-utils chrony)
    if ! command -v nft >/dev/null && ! command -v ebtables >/dev/null; then packages+=(ebtables); fi
    if ! command -v busybox >/dev/null; then packages+=(busybox); fi
fi
tmp="$(mktemp -d /tmp/rise-deps.XXXXXX)"
cleanup() {
    local original_rc=$? cleanup_rc
    trap - EXIT
    if rm -rf -- "$tmp"; then :; else
        cleanup_rc=$?
        printf '[ERROR] 离线依赖临时目录清理失败（退出码 %s）：%s\n' "$cleanup_rc" "$tmp" >&2
        [ "$original_rc" -ne 0 ] || original_rc="$cleanup_rc"
    fi
    exit "$original_rc"
}
trap cleanup EXIT
if [ "$mode" = iso ]; then
    echo 'DEPS_MODE=iso 已移除，请改用 bundle 或 preinstalled' >&2; exit 1
elif [ "$mode" = online ]; then
    if is_deb_family; then
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
    else
        mgr="$(rpm_pkg_mgr)"
        "$mgr" install -y "${packages[@]}"
    fi
else
    echo '依赖模式无效' >&2; exit 1
fi
check_missing_deps
[ "${#missing[@]}" -eq 0 ] || { echo "缺少依赖: ${missing[*]}" >&2; exit 1; }
