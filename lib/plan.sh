#!/usr/bin/env bash
# 静态计划：调用者已加载可信现场配置；本模块不探测节点、不创建目录。
deployment_plan() {
    local row
    printf '\n=== 部署计划（配置推导，未执行现场检查）===\n'
    printf '配置：%s\n集群：%s\n范围：%s\nKubernetes：%s\nKubeKey：%s\n' "$ENV_FILE" "$CLUSTER_NAME" "$COMPONENTS" "$KUBE_VERSION" "$KK_VERSION"
    printf '\n节点与角色（同一行多角色表示复用同一节点）\n'
    while IFS= read -r row; do
        parse_node "$row"
        printf '  %s | %s | %s | %s | 数据策略=%s\n' "$NODE_NAME" "$NODE_INTERNAL" "$NODE_CONNECTION" "$NODE_ROLES" "$NODE_DATA_MODE"
        case "$NODE_DATA_MODE" in
            native) printf '    复用根盘/原生路径（不创建组件软链接，不格式化/新建挂载）。\n';;
            existing) printf '    复用 %s 的独立挂载，执行时检查 fstab、可用空间并建立组件软链接。\n' "$NODE_DATA";;
            reuse) printf '    复用 %s 所在磁盘（根盘保留原生路径，独立已挂载盘建立软链接）。\n' "$NODE_DATA";;
            provision|auto|format) printf '    检测并新建挂载数据盘（需集群名二次确认后格式化并写入 /etc/fstab）。\n';;
        esac
    done < <(active_node_lines)
    printf '\n控制端依赖：离线静态工具 tools/<arch>（kk/jq/busybox/pigz）+ deps/ 离线依赖包（当前资产目录：%s）\n' "$(resolve_assets_dir)"
    printf '节点依赖模式：%s\n离线制品：%s\n工作目录：%s\n' "$DEPS_MODE" "${ARTIFACT_FILE:-未配置，KubeKey 可能联网获取制品}" "$WORK_DIR"
    if [ "$DEPS_MODE" = bundle ]; then
        printf '系统依赖目录：%s（按节点 OS/arch 自动匹配 k8s-depends_<os>_<arch>.tgz）\n' "${DEPS_DIR:-$(resolve_asset_subpath deps)}"
    fi
    if [ -n "$ARTIFACT_FILE" ]; then
        if [ -d "$ARTIFACT_FILE" ]; then printf '离线制品目录存在（零解压直读）；本计划未核对摘要或成员完整性。\n'
        elif [ -f "$ARTIFACT_FILE" ]; then printf '归档文件存在；本计划未核对摘要、内容或可用空间。\n'
        else printf '阻塞：配置的离线制品路径不存在。\n'; fi
    fi
    if [ -n "${PKI_ROOT_CERT:-}" ]; then
        printf '自带根 CA：%s（安装阶段由 root 校验并复制到 %s/pki）\n' "$PKI_ROOT_CERT" "$WORK_DIR"
    fi
    printf '\n常规首装：sudo bash deploy.sh → 安装；或 all --env 已核对的配置。程序自动编排阶段。\n'
    printf '\n高级分步入口（排障或专项验收；缺少前置成功记录即停止）\n'
    printf '%s\n' \
        '  access          验证全节点 SSH/sudo/身份；bootstrap 全部通过后分发公钥，也支持 key/password。' \
        '  prepare/init    一次性准备完整声明拓扑：存储、内核；要求 access 成功，共置节点提前准备全部目录。' \
        '  deps            安装准备范围内所有节点的离线 OS 依赖。' \
        '  services-init   配置指定 NTP 角色与可选 NFS；先 deps，后同步和挂载读写验收。' \
        '  services-verify 实时检查时间同步及 NFS 挂载读写；不改服务配置。' \
        '  harbor-install  仅安装 Harbor，不创建业务项目、不导入 K8s 镜像。' \
        '  harbor-projects 创建所选镜像需要的公开项目，拒绝修改已有私有项目属性。' \
        '  images-import   仅通过控制端 KubeKey 上传选定镜像，并校验标签、摘要与平台。' \
        '  images-verify   重新检查各实例/VIP 的项目、标签、摘要和所需架构，保存证据。' \
        '  k8s-install     只核验已有仓库；不隐式推镜像，不重复初始化存储或安装 OS 依赖。' \
        '  node-images-verify K8s 安装后逐节点通过 CRI 拉取镜像并检查摘要；不清理缓存。' \
        '  cluster-verify  在临时命名空间按 selected-node/cross-node 执行真实验收（① CoreDNS/API 解析 ② API TLS 与错误 CA 拒连 ③ 仓库 TLS/连通 ④ Service 转发 ⑤ LocalPV PVC 持久化 ⑥ 跨节点有向连通[cross-node] ⑦ 按 UID 自动清理临时资源与内核 I/O 守卫），无需 Harbor 密码。' \
        '  ledger          无凭据导出 XLSX/JSON/HTML/CSV；未完成验收时标为草稿。' \
        '  verify          基础组件健康检查；cluster-verify 是独立功能验收，跨节点须显式 cross-node，HA 仍需另验。'
    printf '\nSSH 模式：%s；NTP 模式：%s；NTP 节点：%s；NTP 来源：%s；NFS 模式：%s（目录：%s；子目录：%s；CSI：%s）\n' \
        "$SSH_AUTH_MODE" "$NTP_MODE" "${NTP_NODE:-无}" "${NTP_SERVERS:-现场已有或显式本地时间源}" "$NFS_MODE" "${NFS_PATH:-无}" "${NFS_SUBDIRS:-无}" "${NFS_CSI_ENABLED:-false}"
    if [ -n "${SSH_KNOWN_HOSTS:-}" ]; then
        printf '独立 SSH 公钥文件：%s；shell 接入严格核验，文件摘要绑定快照和阶段指纹。\n' "$SSH_KNOWN_HOSTS"
        printf '能力限制：KubeKey %s 内部 SSH 不校验主机公钥；只在每次 KK 前独立 strict SSH/身份核验，不能消除 KK 连接自身窗口。\n' "$KK_VERSION"
    fi
    printf 'cluster-verify 前置：所选控制节点需 python3、curl/运行库、静态 BusyBox(httpd)、openssl、journalctl；离线 linux-utils 镜像必须已通过仓库与节点验收。\n'
    printf '功能验收模式：%s；验收项=DNS解析 -> API TLS/错误CA拒连 -> 仓库TLS/连通 -> Service转发 -> LocalPV PVC持久化(若开启) -> 跨节点全对连通(仅cross-node) -> UID自动清理与I/O守卫。\n' "${CLUSTER_VERIFY_MODE:-selected-node}"
    if [ "$REGISTRY_MODE" = external-registry ]; then
        printf '外部通用 OCI 仓库：%s（引用前缀：%s；TLS=%s；自动上传：%s；账号：%s；解析 IP：%s）\n' \
            "$EXTERNAL_REGISTRY_URL" "${REGISTRY_REF:-$HARBOR_DOMAIN:$HARBOR_PORT}" "${REGISTRY_TLS_MODE:-system-ca}" \
            "${REGISTRY_UPLOAD:-true}" "${REGISTRY_USERNAME:-匿名}" "${HARBOR_ADDRESS:-按 DNS 解析或 IP 直连}"
    fi
    if [ "$COMPONENTS" != harbor ] && [ "$REGISTRY_MODE" != external-registry ] && [ "$HARBOR_HTTP" = true ]; then
        printf '阻塞：当前 cluster-verify 只验收 HTTPS Harbor；all/install/resume 会在安装前拒绝此 HTTP 配置。\n'
    fi
    printf '\n组合入口\n' 
    printf '%s\n' '  all/resume：根据 --components 选择阶段顺序，跳过已成功修改阶段，重新执行镜像验收。' \
        '  install：组合安装阶段，要求 prepare/deps/services-init 已完成；不自动初始化。' \
        '  使用同一完整配置和 STATE_DIR；--components harbor → k8s 不再切换准备快照。' \
        '  拓扑、存储或执行代码变更会阻止复用记录；prepare 中断禁止自动重做磁盘准备。'
    if [ "$REGISTRY_MODE" = ha-harbor ]; then
        printf '\nHarbor 模式：多个独立实例 + VIP %s + 镜像复制，需多机故障演练。\n' "$HARBOR_VIP"
        printf '这不证明 PostgreSQL、Redis、项目权限和存储已经具备共享一致的高可用。\n'
    fi
    printf '\n本地记录（不代表实时健康）\n'
    deployment_status "$ENV_FILE"
    printf '计划完成：没有连接节点、索取或输出安装密码、写入运行目录或启动安装。\n'
}
