# KubeKey v4.0.10 离线交付与全生命周期管理

本交付包用于完全离线场景下的 Kubernetes 与 Harbor 全生命周期交付，以 **Web 工作台（`bash deploy.sh web`）** 作为唯一交互式主操作界面，同时保留 **非交互 CLI（`sudo ./deploy.sh cli --step <阶段> --env <配置文件>`）** 作为底层执行引擎，供无头环境、自动化脚本与应急恢复使用。二者共用同一套配置模型、[工作流状态机](lib/workflow.sh)、`STATE_DIR` 阶段回执与 [环境台账生成器](lib/ledger.py)。

先区分现场环境：没有既有集群、容器运行时数据与部署回执的新环境按首装流程执行；已有集群或数据的环境按第 7 节已有集群运维流程执行。容器停止、状态目录无权读取或界面暂无记录，均不能作为空环境证明。

---

## 1. 目录结构与交付内容

```text
delivery-v4.0.10/
├── deploy.sh                        # 统一入口：cli / web / preflight / redeploy / reset / add-workers
├── check.sh                         # 并发只读环境与冲突门禁（--extended 调用 env_check.sh）
├── env_check.sh                     # 单机智算硬件（GPU/NPU/RDMA/存储/内核）深度体检脚本
├── init.sh / reset.sh / redeploy.sh / scale-worker.sh / deploy-native.sh
├── cluster-vars.env.example         # 主配置文件模板
├── workers.env.example              # Worker 扩容节点清单模板
├── config-base.yaml / inventory-base.yaml
├── tools/
│   ├── fetch-static-tools.sh        # 下载与校验静态 BusyBox 脚本（需联网）
│   ├── kk-fetch.sh                  # 拉取官方 KubeKey 二进制脚本
│   ├── artifact-refresh.sh          # KubeKey 离线制品目录校验、增量合并（--merge）、版本裁剪 GC（--prune）与刷新脚本
│   ├── pack-release.sh              # 分层打包脚本（--mode app|assets|full，支持 1 MB 代码热更新与 9.2 GB 资产包分离）
│   └── cleanup-idle-runtime.sh      # 受控停止节点空闲 docker/containerd 运行时工具（拒绝触碰 K8s/etcd/Harbor）
├── assets/                          # 冷资产目录（9.2 GB，推荐与代码目录同级放置 ../assets，也支持包内 ./assets 或 RISE_ASSETS_DIR / --assets-dir）
│   ├── artifact/                    # KubeKey 目录化核心离线制品
│   │   ├── kubekey/                 # 免解压直读目录（按需使用 CAS 镜像层与版本目录）
│   │   │   ├── manifests.yaml
│   │   │   ├── SHA256SUMS           # 目录内部全文件摘要清单（其 SHA256 即 ARTIFACT_SHA256）
│   │   │   └── {kube,etcd,cri*,containerd,runc,cni,docker,helm,image-registry,storageclass,images}/
│   │   ├── SHA256SUMS               # 锚定 kubekey/SHA256SUMS 与 artifact/tools/*
│   │   └── tools/{amd64,arm64}/{nerdctl,oras}*.tar.gz
│   ├── deps/                        # 多发行版精简系统依赖包目录（DEPS_MODE=bundle，83 个 .tgz 覆盖 42 个 OS）
│   │   └── k8s-depends_<os>_<arch>.tgz
│   └── tools/                       # 控制端跨架构纯静态二进制（不随代码高频更新）
│       ├── amd64/{kk,jq,busybox,pigz}
│       └── arm64/{kk,jq,busybox,pigz}
├── configs/                         # 支持的 Kubernetes 版本参数（v1.33.13 / v1.34.11 / v1.35.8 / v1.36.4）
├── examples/                        # 典型拓扑配置样例（single-master / three-master / harbor-replica 等）
├── extensions/                      # 可插拔前置扩展目录（按 plugin.json 注册 GPU/硬件检查/运行时等独立扩展）
│   └── env-check/                   # 内置只读示例插件：在 deps 后调用 env_check.sh 执行硬件深度检查
├── kk-project/                      # KubeKey Playbooks 与 Rise 自定义 Roles
├── lib/                             # Shell/Python 核心编排、统一状态存储（state_store.py）、资产路径解析（assets_path.py）、离线目录仓库管理（artifact-store.py）、扩展加载（extensions.sh）、OCI 预加载（oci_preload.py）、OS 映射（os-deps.py）与无依赖密码 SSH（ssh-pass.py）
├── node_scripts/                    # 节点只读探查、密钥校验、验收与补全脚本
├── web/                             # 本地三步 Web 工作台（不依赖外部 npm/CDN）
├── licenses/                        # 第三方开源许可文本
├── tests/                           # 单元测试与契约回归套件
└── runtime/                         # 运行态统一目录（运行期自动生成，不入发布包）
    ├── cli/                         # CLI 运行产物（支持 RISE_RUNS_DIR / STATE_DIR 覆盖，兼容历史 logs/、state/）
    │   ├── <CLUSTER_NAME>/
    │   │   ├── state                # 集群状态目录（含同级 state.state.json / state.lock / state.workflow / state.deployment 等）
    │   │   ├── runs/                # 每次运行日志、渲染配置与验收证据
    │   │   └── ledger/              # 最新交付台账发布目录
    │   ├── extensions/              # 无 RUN_DIR 时的前置扩展默认日志目录
    │   └── env-check/               # env_check.sh 在包内直接运行时的默认报告目录
    ├── web-executor/                # Web 执行器任务、日志与受管集群目录（支持 RISE_WEB_EXECUTOR_DATA_DIR）
    └── work/                        # Web KubeKey 工作区与 PKI 目录（支持 RISE_WEB_WORK_ROOT）
```

### 关键工程架构说明

- **单一集群状态源与共享进程锁**：Web 与 CLI 共用 [lib/state_store.py](lib/state_store.py) 维护每个集群唯一的 `<state_dir>.state.json`（记录操作生命周期与阶段状态）和 `<state_dir>.lock`（进程级非阻塞 `flock` 互斥，父子进程通过 `RISE_CLUSTER_LOCK_HELD` 避免自锁，进程异常退出时由内核自动释放锁），彻底取消旧版 Web 静态 `claims/` 占位文件；`deploy.sh status` 与 Web 受管集群面板直接读取同一状态与锁真值。
- **冷资产统一隔离与同级自动发现**：全部大体积离线制品（`assets/artifact/`）、OS 精简包（`assets/deps/`）与静态工具（`assets/tools/<arch>/`）统一归口至 `assets/`。推荐在父目录下平级摆放 `assets/` 与各版本代码目录（如 `/opt/rise/assets/` 与 `/opt/rise/delivery-v4.0.11/`），[lib/assets_path.py](lib/assets_path.py) 与 [lib/common.sh](lib/common.sh) 按「`--assets-dir` / `RISE_ASSETS_DIR` -> 包内 `./assets` -> 同级 `../assets`」顺序自动发现，升级代码包无需建软链或附加参数；迭代版本仅需通过 `tools/pack-release.sh --mode app` 打包约 1 至 2 MB 热代码。
- **目录化零解压离线制品与按需校验**：`assets/artifact/kubekey/` 直接维护解压后的二进制、Chart 与 CAS OCI 镜像目录。[lib/artifact.sh](lib/artifact.sh) 与 [lib/artifact-store.py](lib/artifact-store.py) 保留 KubeKey 离线镜像制品摘要校验（「根 `SHA256SUMS` + 本次命中的二进制/Chart/OCI blobs」按需毫秒级校验，免整包哈希）并把 `WORK_DIR/kubekey` 软链接到只读制品目录；同时精简去掉代码与 OS 依赖层的冗余 SHA256 清单维护开销。
- **Harbor 与 Kubernetes 并行编排 + 本地 OCI 预加载**：在节点、组件角色、SSH 密钥认证和基础服务满足条件时，[lib/workflow.sh](lib/workflow.sh) 通过 [rise_pki.yaml](kk-project/playbooks/rise_pki.yaml) 一次性预生成共享 Root CA/TLS 证书链，随后并行执行「Harbor 安装 + 建库 + 推包」与「基于 [lib/oci_preload.py](lib/oci_preload.py) 生成无压缩 OCI 镜像 tar 并直接在节点 `containerd`（`k8s.io` 命名空间）热导入拉起 Kubernetes」，汇合屏障后执行 Harbor CA 同步、[rise_verify.yaml](kk-project/playbooks/rise_verify.yaml) 实时拉取校验与跨节点集群功能验收。
- **跨发行版最小化依赖 + 静态工具替代**：默认 `DEPS_MODE=bundle` 使用 `assets/deps/` 覆盖 42 个 OS，不依赖 `loop` 挂载 ISO；`busybox` 使用离线资产内置纯静态 `assets/tools/<arch>/busybox`（含 `httpd`/`nslookup`/`wget`）在 `deps` 阶段统一复制至目标节点 `/usr/local/bin/busybox`；密码模式 SSH 在未安装 `sshpass` 时自动回退内置 [lib/ssh-pass.py](lib/ssh-pass.py)（基于 `SSH_ASKPASS`）。

---

## 2. 接收、分离部署与离线镜像校验

推荐采用「离线资产包（`*-assets.tar.gz`，9.2 GB，一次解压）+ 代码包（`*-app.tar.gz`，约 1 MB，按版本直接解压）」的分离交付布局：将两者解压至同一父目录（路径仅含 ASCII 字母、数字、`/._-`，例如 `/opt/rise`），程序会自动发现同级 `../assets`，无需建软链或传额外参数。**重要提示**：`assets/artifact/kubekey/images/` 下的 CAS 目录与清单文件名包含冒号（如 `sha256:<digest>`），请在 Linux（ext4/xfs）或 macOS（APFS）接收端解包，不要在 Windows NTFS 文件系统直接解开 `assets/artifact/kubekey/`。

```bash
mkdir -p /opt/rise && cd /opt/rise
sha256sum -c SHA256SUMS

# 1) 首次解压离线资产包（生成 /opt/rise/assets/，后续升级代码无需重复解压）
tar -xzf delivery-v4.0.11-assets.tar.gz

# 2) 解压代码包（自带版本目录名，直接启动即可自动识别同级 ../assets）
tar -xzf delivery-v4.0.11-app.tar.gz
cd /opt/rise/delivery-v4.0.11
bash deploy.sh web --port 8765

# 可选：若 assets/ 存放在非同级路径（如 /data/rise-assets），可通过 --assets-dir 或 RISE_ASSETS_DIR 显式指定
RISE_ASSETS_DIR=/data/rise-assets bash deploy.sh web --port 8765

# 可选：校验 KubeKey 离线镜像制品完整性
bash tools/artifact-refresh.sh --verify-full
```

---

## 3. 前置条件与环境体检

| 角色 | 必备条件与离线资产保障 |
| --- | --- |
| **控制端** | Linux x86_64/aarch64，Bash 4.4+，Python 3.8+，OpenSSH 客户端，`flock`，`tar`，`gzip`，`curl`，`openssl`，`sha256sum`。自动将离线资产中的 `tools/<arch>`（按 `--assets-dir`/`RISE_ASSETS_DIR` -> `./assets` -> `../assets` 发现，内置静态 `kk`、`jq`、`busybox`、`pigz`）加入 `PATH`；密码登录未装 `sshpass` 时自动通过 [lib/ssh-pass.py](lib/ssh-pass.py) 处理；生成 Excel 台账需安装 `python3-openpyxl`（可选，否则产出 HTML/JSON/CSV）。 |
| **被管节点** | Linux（支持 42 个 OS 版本的 DEB/RPM 家族），预装 `python3`（仅验收/控制面执行节点必需）、OpenSSH 服务、`systemd`、`ip`、`lsblk`、`findmnt`、`blkid`、`wipefs`、`systemctl`。`format`/`auto` 磁盘初始化额外需要 `parted`、`partprobe`、`udevadm`、`mkfs.ext4`。普通 SSH 用户须具备免密 `sudo -n` 权限。 |
| **离线制品** | `ARTIFACT_FILE` 默认自动指向发现到的 `assets/artifact/kubekey`（支持包内 `./assets`、同级 `../assets` 或 `RISE_ASSETS_DIR/artifact/kubekey`）及任意可读只读目录（含软链接），保留同级 `artifact/tools/<arch>/nerdctl-*.tar.gz` 与 `artifact/SHA256SUMS`（向后兼容历史 `.tgz` 归档）。目录模式的 `ARTIFACT_SHA256` 为 `<目录>/SHA256SUMS` 的 64 位 SHA256；留空时 Web 与 CLI 均会自动匹配或计算。 |
| **存储与文件系统** | `native` 使用现有目录，控制端根盘默认保留至少 `20 GiB`；`existing` 要求 `/data` 已独立挂载且写入 `/etc/fstab`；`auto`/`format` 用于空盘初始化（`ext4` 或已验证 `ftype=1` 的 XFS）。容器数据盘不可使用 exFAT/NTFS。 |
| **网络、时间与 Harbor** | 节点 IP、Pod CIDR（默认 `10.233.64.0/18`）、Service CIDR（默认 `10.233.0.0/18`）与现场路由互不冲突；代理变量需绕过集群网段与 Harbor 域名。含 Kubernetes 的完整部署强制启用 HTTPS Harbor（`HARBOR_HTTP=false`）；3 控制面高可用须配置 `ENDPOINT_TYPE=kube-vip`、`haproxy` 或 `external`。节点沿用系统默认 iptables 后端（不强切 legacy）；复用曾部署过 K8s 的节点须保证 iptables/ip6tables 后端一致且无另一套表残留。 |

### 控制端只读预检与硬件体检

```bash
# 1. 控制端本机只读体检与离线校验（写出到指定新目录，不改系统状态）
bash deploy.sh preflight --output /tmp/rise-preflight

# 2. 基于已核对的配置文件对全部节点并发执行只读冲突与智算硬件体检
bash check.sh --env /srv/rise-config/site.env --extended

# 3. 仅单机裸金属/GPU 节点直接执行硬件诊断（调用 env_check.sh）
sudo bash env_check.sh --data-path /data
```

---

## 4. 方式一：Web 工作台部署（推荐）

在控制端运行以下任一命令启动三步向导（基于 Python 标准库，无前端外部构建依赖）：

```bash
# 默认监听 0.0.0.0:8765 并自动提权支持完整安装（执行状态默认写入 ./runtime/web-executor，工作目录默认 ./runtime/work）
bash deploy.sh web --port 8765

# 后台常驻运行（-d）并在重启前安全清理旧 web/server.py 进程避免端口冲突（-f）
bash deploy.sh web -f -d --port 8765

# 如需将 Web 执行器状态或工作目录改存其他位置，可传 --executor-data-dir / --work-root
bash deploy.sh web --port 8765 --executor-data-dir /data/rise-web-executor --work-root /data/rise-web

# 仅限本机回环访问
bash deploy.sh web --host 127.0.0.1 --port 8765

# 仅编排配置与导出 .env（不提权、不连接节点）
bash deploy.sh web --config-only --port 8765
```

1. **配置与探测（STEP 01 拆分为 1A + 1B + 1C 三段清晰子阶段）**：
   - **1A 全局配置与集群参数**：选定场景预设（一体化全套 / 单机或 HA Harbor / 仅部署 K8s 对接外部仓库 `external-registry`），配置集群名、K8s 版本、离线制品路径、API 入口与仓库模式（选择 `external-registry` 时收敛为极简 3 输入：外部仓库地址、可选账号与仅内存密码，并实时预览传输后镜像路径示例）；
   - **1B 节点矩阵、在线探测、数据盘策略与前置准备**：配置节点矩阵、执行 `/api/execution/probe-nodes` 并发探活与容量评估（支持 OS 自动校准、一键采纳推荐存储及仅对无 K8s/etcd/Harbor 阻断节点的受控空闲运行时清理）、选择收敛后的 2 类存储数据策略，并按需勾选可插拔扩展模块（通过 `PRE_DEPLOY_EXTENSIONS` 挂载，如 [extensions/env-check/plugin.json](extensions/env-check/plugin.json)）与调整 NTP/NFS；
   - **1C KubeKey 高级与安全参数**：默认折叠，收纳网段、`DEPS_MODE`、仓库端口、TLS 证书与只读基线版本标签。
2. **校验与只读计划**：调用共享后端 `deploy.sh config-check/plan` 检查跨节点规则（Control Plane 与 Etcd 强制同机且为奇数）与阶段计划。
3. **执行与断点从指定阶段重跑**：提交全量/分阶段任务，查看经 `[REDACTED]` 凭据脱敏的实时日志、下载 `environment-ledger.xlsx`。任务失败或停止后，在 STEP 03 恢复栏可选择**重跑起始阶段（`--from-step`）**并勾选「使用当前表单配置续跑」直接修正配置（如调整或关闭 NFS）后原地续跑；同时支持 `clear-claim`、Worker 扩容、`reset`（`/api/execution/reset-cluster`）与 `redeploy`（`/api/execution/redeploy-cluster`）。

### 4.1 数据策略收敛模型与落盘示意图

Web 与后端将存储初始化收敛为 **2 种明确策略**（底层配置同时向下兼容 `native`、`existing`、`provision`、`reuse`、`auto`、`format`），并用显式「创建组件数据软链接」开关消除复用根盘与复用独立挂载盘的混淆：

```mermaid
flowchart LR
    Start["节点数据策略选择"] --> P1["策略 1: 复用已有挂载/根盘"]
    Start --> P2["策略 2: 检测并新建挂载数据盘 (provision)"]
    P1 -->|"不勾选 创建组件数据软链接 (native)"| N1["跳过格式化与挂载; 校验根盘可用空间"]
    N1 --> N2["落盘: 系统盘原生 /var/lib/containerd, kubelet, docker"]
    P1 -->|"勾选 创建组件数据软链接 (existing)"| E1["强制校验独立非根盘 + ext4/xfs ftype=1 + /etc/fstab + 空间"]
    E1 --> E2["建立软链接 /var/lib/* -> 数据目录/* 并写 systemd 挂载依赖"]
    P2 --> F1["自动检测唯一空盘或指定设备 -> 集群名二次确认"]
    F1 --> F2["GPT + ext4 格式化 -> UUID 原子写入 /etc/fstab (findmnt --verify) -> 失败自动回滚"]
    F2 --> E2
```

> **防误解红线**：`etcd` 数据始终保留在系统盘 `/var/lib/etcd`（不创建软链接迁移）；启用 `LOCAL_STORAGE=true` 或 `NFS_MODE=new` 时，仍会按 `LOCAL_PATH` / `NFS_PATH` 创建存储目录。`provision` 支持断点幂等重入：若目标目录已按预期分区挂载且 `/etc/fstab` UUID 匹配，则跳过格式化并直接继续建立软链接。安全边界：`provision` 空盘门禁会拒绝整盘仍可见分区表或文件系统签名的磁盘以防误抹业务盘；确认旧盘可清空时须由管理员先手工执行 `wipefs -a /dev/<盘符>`，再交由 `provision` 初始化。

### 4.2 可插拔前置扩展规范（`extensions/`）

后续新增 GPU 驱动安装、容器运行时插件或安全基线等前置能力时，只需在 `extensions/<插件名>/` 下新增 `plugin.json` 与入口脚本（如 `run.sh`），即可自动被 Web `/api/schema` 与 CLI [lib/extensions.sh](lib/extensions.sh) 发现并在 `deps` 阶段之后执行，无需修改 `kk-project/` 主流程或核心部署代码。

---

## 5. 方式二：非交互 CLI 部署与分步操作

无参数运行 `bash deploy.sh` 只打印帮助。所有 CLI 运维通过受控配置文件（建议权限 `0600`）驱动，从 [cluster-vars.env.example](cluster-vars.env.example) 或 [examples/](examples) 中对应模板复制修改。

### 5.1 节点依赖模式（`DEPS_MODE`）选择

| `DEPS_MODE` | 适用场景与行为说明 | 节点 OS（`NODES` 第 7 列）填写示例 |
| --- | --- | --- |
| `bundle`（默认） | 读取 `DEPS_DIR`（留空自动发现 `./assets/deps/`、同级 `../assets/deps/` 或 `RISE_ASSETS_DIR/deps`）下精简包 `k8s-depends_<os>_<arch>.tgz`，经 [lib/os-deps.py](lib/os-deps.py) 匹配并校对包内 `manifest.txt` 后原生离线安装，同时下发静态 `/usr/local/bin/busybox`；不依赖内层 OS ISO。 | 支持全部 42 个 OS 标识（如 `ubuntu2404`、`ubuntu2204`、`rocky9`、`debian12`、`openeuler24.03sp1`、`anolis23`、`almalinux90`、`uos20-1070a`、`kylinv10sp3-2403`），并兼容旧名 `ubuntu-24.04-debs`、`ubuntu-22.04-debs`、`kylin-v10SP3-2403-rpms` |
| `online` | 目标机可访问内网 YUM/APT 镜像源时直接在线安装系统依赖，同时下发静态 `busybox`；适合无对应离线依赖包但有内部源的环境。 | 同 `bundle` |
| `preinstalled` | 目标机已人工预装所需命令；`deps.sh` 执行只读检查并在下发静态 `busybox` 后通过，缺包即停。 | 同 `bundle` |

> 说明：完整离线交付默认推荐 `bundle`，同时保留 `online`（内网源）与 `preinstalled`（预装检查），已移除 `iso` 模式；`deps` 阶段由 `kk` 并发调用 `kk-project/roles/rise/deps/files/deps.sh` 执行。对未预置 legacy `ebtables` 但已安装 `nft` 的现代发行版（如 Rocky 9、AlmaLinux 9、Anolis 23、openEuler 24），`deps.sh` 自动通过 `nftables` 门禁放行。对老基线信创系统（如 Kylin V10 SP3，glibc 2.28 / cgroup v1），若冷资产包含多架构 `containerd-static-*`，`lib/render.sh` 会自动启用静态 `containerd` 二进制。

### 5.2 校验、计划与一键首装

```bash
CONFIG=/srv/rise-config/site.env

# 只读校验配置与静态计划
bash deploy.sh config-check --env "$CONFIG" --json
bash deploy.sh plan --env "$CONFIG"

# 非交互全量首装（全部节点均为 existing/native 策略时）
sudo ./deploy.sh cli --step all --env "$CONFIG"

# 配置中包含 provision/auto/format 新建挂载格式化时，必须显式双确认集群名
sudo ./deploy.sh cli --step all --env "$CONFIG" --allow-format --confirm-cluster "<集群名>"
```

### 5.3 两段安装与外部已有镜像仓库（Harbor / 通用 OCI）

- **同拓扑先建库后装集群**：配置文件写全全部节点角色后，先执行仓库范围，再复用同一配置和状态目录安装 Kubernetes：
  ```bash
  sudo ./deploy.sh cli --step all --components harbor --env "$CONFIG"
  sudo ./deploy.sh cli --step all --components k8s --env "$CONFIG"
  ```
- **接入外部已有镜像仓库（Harbor / 通用 OCI 仓库）**：参照 [examples/external-registry.env](examples/external-registry.env) 配置 `REGISTRY_MODE=external-registry`、`COMPONENTS=k8s` 与 `EXTERNAL_REGISTRY_URL`（如 `harbor.123.com/rise` 或 `http://192.168.10.200:5000/k8s`，省略协议默认 `https://`，自动拆解主机、端口并省略默认 `443`/`80` 端口及识别项目路径前缀）。若仓库需认证则同时提供 `REGISTRY_USERNAME` 与仅内存 `HARBOR_PASSWORD`（支持短密码与特殊字符，匿名读写时二者同时留空）；可选 `REGISTRY_UPLOAD=false` 仅校验不推送（如对接已预同步的独立 Harbor）、`REGISTRY_SKIP_TLS_VERIFY=true` 跳过自签 HTTPS 证书校验（不推荐，与 `HARBOR_CA` 互斥）、或填写公开 `HARBOR_CA` / 静态解析 `HARBOR_ADDRESS`（外部仓库主机禁止列入 `NODES`）。若包含项目前缀（如 `/rise`），请预先在目标仓库创建对应项目或命名空间（推送后镜像路径示例：`harbor.123.com/rise/kubesphere/kube-apiserver:v1.36.4`）；若接入外部 Harbor 且未配置项目前缀，请预先在目标 Harbor 创建 7 个公开项目（`calico`、`coredns`、`kubesphere`、`kubernetes`、`library`、`openebs`、`sig-storage`）。外部仓库由控制端按标准 OCI `/v2/` 接口（[lib/oci-registry.py](lib/oci-registry.py)）完成健康检查、镜像导入与 Manifest 校验。

### 5.4 全部分步阶段（`--step <阶段>`）与底层驱动

```text
access -> prepare -> deps -> services-init -> services-verify
       -> harbor-install -> harbor-projects -> images-import -> images-verify
       -> k8s-install -> node-images-verify -> cluster-verify -> ledger
```

| 阶段 | 执行位置与核心驱动 | 说明 |
| --- | --- | --- |
| `access` | 控制端并发探针 | 验证节点 SSH（支持 `bootstrap`/`key`/`password`）、`sudo -n` 与主机身份唯一性，并分发控制端公钥。 |
| `prepare` / `init` | [rise_prepare.yaml](kk-project/playbooks/rise_prepare.yaml) | 渲染配置后并发写入 `/etc/hosts`、初始化存储（[storage.sh](kk-project/roles/rise/storage/files/storage.sh)）、锁定运行内核与内核包并预装 `nerdctl` 2.2.1。 |
| `deps` | [rise_deps.yaml](kk-project/playbooks/rise_deps.yaml) | 下发静态 `busybox`、安装对应 `DEPS_MODE` 离线 OS 依赖包并校验全部核心命令就绪。 |
| `services-init` / `services-verify` | [rise_services.yaml](kk-project/playbooks/rise_services.yaml) | 配置并验收 `chrony` 时间同步及可选 `NFS`（默认导出 `no_root_squash`）与临时挂载读写，产出 `services-evidence.json`。旧受管配置自动接管，满足条件的现场 NFS 导出跳过覆写，非受管 `chrony`/`nerdctl` 覆盖前自动保留 `.before-rise*` 备份。 |
| `harbor-install` | `create_harbor.yaml` + [rise_registry_ca.yaml](kk-project/playbooks/rise_registry_ca.yaml) | 部署受管 Harbor（单机或 `ha-harbor` 占位复制拓扑）并同步 Harbor CA 至相关节点。 |
| `harbor-projects` / `images-import` / `images-verify` | 控制端 + `import_images.yaml` | 受管/外部 Harbor 创建公开项目，通用 OCI 仓库（`external-registry`）走标准 `/v2/` 检查；当启用上传时推送所选版本与架构镜像，并校验 Manifest Digest 与目标平台架构一致。 |
| `k8s-install` | `create_k8s.yaml` + [rise_pki.yaml](kk-project/playbooks/rise_pki.yaml) + [rise_verify.yaml](kk-project/playbooks/rise_verify.yaml) | 在 `lib/kk-ops.sh` 渲染并核验后并发安装 `etcd`、`containerd`、Kubernetes 控制面与工作节点、Calico 与 OpenEBS LocalPV。 |
| `node-images-verify` | 控制端并发 + `/etc/crictl.yaml` | 在每个 Kubernetes 节点通过 CRI 校验全部目标镜像拉取与 `repoDigests` 一致并保留缓存。 |
| `cluster-verify` | 控制端 + 目标执行节点 | 创建并按 UID 自动清理临时 Pod/Service/PVC，验证 DNS、CoreDNS、HTTPS Harbor TLS、Service 连通性与本地持久化。 |
| `ledger` | [lib/ledger.py](lib/ledger.py) | 生成只读 9 工作表环境台账 `environment-ledger.xlsx` / JSON / HTML / CSV。 |

排障或与上游 KubeKey 原生能力对照时，可使用最小直连透传入口 [deploy-native.sh](deploy-native.sh)：

```bash
sudo ./deploy-native.sh precheck <inventory.yaml> <config.yaml>
sudo ./deploy-native.sh install <inventory.yaml> <config.yaml>
```

---

## 6. 验收产物与能力边界

部署完成后，CLI 与 Web 的全部运行产物均统一归档在当前交付包 `runtime/` 目录下：`runtime/cli/<CLUSTER_NAME>/`（含 CLI 的 `state` 回执、`runs/` 运行日志与验收证据、`ledger/` 最新台账；可通过 `RISE_RUNS_DIR`、`STATE_DIR` 覆盖）、`runtime/web-executor/`（Web 执行器任务日志与受管集群状态；可通过 `--executor-data-dir` 或 `RISE_WEB_EXECUTOR_DATA_DIR` 覆盖）与 `runtime/work/`（Web KubeKey 解压与 PKI 工作区；可通过 `--work-root` 覆盖）。请勿在需要断点续跑或台账追溯时删除 `runtime/`：

- `services-evidence.json`：NTP 同步基准与可选 NFS 挂载读写证据。
- `images-evidence.json`：仓库侧全部目标镜像 Tag、Manifest Digest 与目标架构校验结果。
- `node-images-evidence.json`：集群各节点 CRI 实际拉取/检查 `passed` 清单。
- `cluster-verify-evidence.json`：包含 `status=="passed"`、`cleanup.status=="passed"` 与 `io_guard.status=="passed"`（`new_errors==0`）。
- `runtime/cli/<CLUSTER_NAME>/ledger/environment-ledger.xlsx`（Web 模式在 `runtime/web-executor/cluster/<CLUSTER_NAME>/ledger/`；含同名 `.json`/`.html`/`.csv` 与 `k8s_harbor_deployment_inventory.xlsx`）：汇总环境概览、主机清单、网络与服务规划、NTP 与 NFS 验收、磁盘与挂载、节点镜像验收、集群功能验收、执行记录与待核对事项。

**验收边界说明**：`CLUSTER_VERIFY_MODE=selected-node` 验证首控制面节点内 DNS/TLS/Service 与可选 LocalPV PVC 持久性（单节点拓扑自动回退至 `selected-node`，且单节点复用本地已装 Harbor 时自动豁免 `443(docker-proxy)` 端口冲突误报）；`cross-node` 额外覆盖声明同架构 Kubernetes 节点间的全对有向网络连通性（LocalPV PVC 仍只在首控制节点验收）。多控制面故障切换、`ha-harbor`、NFS PVC 及生产业务工作负载需在现场另行完成演练验收。

---

## 7. 已有集群运维与故障处理

日常运维建议优先在 Web 工作台「受管集群与运维」面板执行（已完整覆盖断点续跑、Worker 扩容、`reset` / `reset --all` 与 `redeploy`；其中 Web 执行 `reset --all` 成功后会自动释放该集群的节点占用记录）。以下 CLI 命令适用于无头环境、自动化脚本与应急恢复，均须基于原配置 `.env`、机器身份与 `runtime/`（含 `runs/` 证据及 `state` 回执；兼容历史 `logs/`、`state/`）执行，不可用全新目录直接覆盖续跑。

```bash
CONFIG=/srv/rise-config/site.env

# 1. 只读查看本地部署回执状态（不连接节点）
sudo bash deploy.sh status
sudo bash deploy.sh status --state-dir /srv/rise-state/site-a

# 2. 对在役集群执行基础组件健康检查
sudo bash deploy.sh verify --env "$CONFIG"

# 3. 中断或阶段失败后断点续跑；支持修改参数后刷新 effective.env 并从指定阶段重跑：
sudo bash deploy.sh cli --step resume --env "$CONFIG"
# 示例：将配置中 NFS_MODE 改为 none 后，从 services-init 阶段重新执行并同步最新快照：
sudo bash deploy.sh cli --step resume --from-step services-init --force-resume --env "$CONFIG"

# 4. 重置集群（由 rise_reset.yaml 执行）：
# 4a. 保留 Harbor/PV/制品/PKI，仅重置 Kubernetes 与 etcd（用于后续 redeploy）
sudo bash deploy.sh reset --env "$CONFIG" --preview
sudo bash deploy.sh reset --env "$CONFIG" --confirm-reset "RESET-AND-PURGE-ETCD:<集群名>"
# 4b. 彻底清理整个交付环境（连同 Harbor 与制品/状态一并清空；亦支持独立 Harbor 或已处于 reset 状态的集群）
sudo bash deploy.sh reset --all --env "$CONFIG" --preview
sudo bash deploy.sh reset --all --env "$CONFIG" --confirm-reset "RESET-ALL:<集群名>"

# 5. 在 reset 状态后基于新版本或新制品重建集群（需先完成 4a 的 reset）
sudo bash deploy.sh redeploy --env "$CONFIG" --preview
sudo bash deploy.sh redeploy --env "$CONFIG" --confirm-redeploy "<集群名>"

# 6. 新增 Worker 节点（参考 workers.env.example）
sudo bash deploy.sh add-workers --nodes workers.env --state-dir "runtime/cli/<集群名>/state"
```

- **reset 后重建边界**：`redeploy` 仅允许变更 Kubernetes 版本（`--kubernetes`）与离线制品（`--artifact` / `--sha256`），其余基础配置（集群名、节点与角色、网段、Harbor 与 PKI）强制复用原回执不可修改；如需变更拓扑或网段，请先清理节点再按新集群重新首装。
- **自带根 CA（BYO CA）**：可在首装前设置 `PKI_ROOT_CERT` 与无口令 `PKI_ROOT_KEY`（须为自签名且含 `CA:TRUE` 的成对 PEM）。已有集群不可中途更换根 CA。
- **查看支持版本**：运行 `bash deploy.sh --versions` 与 `bash deploy.sh --kk-versions`。

---

## 8. 离线目录增量维护、介质更新与自测回归

### 8.1 分离打包与代码版本升级

推荐默认将离线冷资产（`*-assets.tar.gz`，约 9.2 GB，含 `artifact/`、`deps/`、`tools/`）与热代码（`*-app.tar.gz`，约 1 MB）分开交付。`--name` 参数会同步设置归档内的顶层目录名，解压即落入独立版本目录，不覆盖旧版本；代码启动时自动发现同级 `../assets`，全程零软链、零额外参数。

**1. 制包端打包（生成代码包与资产包并自动刷新 SHA256SUMS）**

```bash
# 仅代码变更时（高频，约 1 MB，归档顶层目录自动命名为 delivery-v4.0.12/）
bash tools/pack-release.sh --mode app --name delivery-v4.0.12 --output ../release-v4.0.12

# 首次交付或离线镜像/依赖有变更时（约 9.2 GB，归档顶层目录为 assets/）
bash tools/pack-release.sh --mode assets --name delivery-v4.0.12 --output ../release-v4.0.12

# 复核自动生成的校验清单
(cd ../release-v4.0.12 && cat SHA256SUMS)
```

> 如个别现场仍需要单包合体介质，保留 `--mode full` 兼容（需包内存在 `./assets`）。

**2. 离线现场首次部署与后续升级（推荐同级布局）**

推荐目录结构：`/opt/rise/assets/`（冷资产底座）与 `/opt/rise/delivery-<版本>/`（各版本代码）平级存放，**严禁覆盖正在使用的旧代码目录**：

```bash
cd /opt/rise

# 1) 校验待解压包完整性
sha256sum -c SHA256SUMS

# 2) 直接解压新版代码包（自带版本目录，不覆盖旧目录，无需 --strip-components）
tar -xzf delivery-v4.0.12-app.tar.gz

# 3) 进入新目录直接运行（自动发现同级 /opt/rise/assets，无需 ln -s 或 --assets-dir）
cd /opt/rise/delivery-v4.0.12
bash deploy.sh web --port 8765
# CLI 同样免传资产参数：sudo ./deploy.sh cli --step all --env /srv/rise-config/site.env
```

- **若冷资产不在同级 `../assets`**（例如历史单包解压在 `/opt/rise/delivery-v4.0.10/assets` 或独立挂盘 `/data/rise-assets`）：直接通过 `RISE_ASSETS_DIR=/data/rise-assets bash deploy.sh web --port 8765` 或 `--assets-dir /data/rise-assets` 显式指定即可，或一次性 `mv /opt/rise/delivery-v4.0.10/assets /opt/rise/assets` 迁至同级目录。
- **已有集群续跑与运维**：如需用新版本代码对旧版本已部署集群执行 `status`/`verify`/`resume`/`reset`/`redeploy`/`add-workers`，通过 `--state-dir /opt/rise/delivery-v4.0.11/runtime/cli/<集群名>/state`（Web 模式通过 `--executor-data-dir` 与 `--work-root`）指向原运行态目录即可。
- **快速回滚**：旧版本目录与 `runtime/` 全程未被覆盖，如新版异常，停止新版进程并切回旧目录运行即可瞬时回滚。

### 8.2 离线制品目录增量维护与自测回归

目录化后的 `assets/artifact/kubekey/` 可直接按版本增删，无需每次全量拆包和重压数 GiB `.tgz`；核心逻辑由 [lib/artifact-store.py](lib/artifact-store.py)、[tools/artifact-refresh.sh](tools/artifact-refresh.sh) 与 [tools/pack-release.sh](tools/pack-release.sh) 提供：

```bash
# 1. 增量新增一个 Kubernetes 版本（从联网机单独导出的目录或 .tgz 合并进 assets/artifact/kubekey/）
bash tools/artifact-refresh.sh --merge /tmp/kubekey-delta-v1.37.0.tgz --dry-run
bash tools/artifact-refresh.sh --merge /tmp/kubekey-delta-v1.37.0.tgz
# 注：同步在 configs/ 放入对应 v1.37.0.yaml，并确认 kk-project/roles/defaults/vars/v1.37.yaml 版本参数。

# 2. 裁剪不再交付的旧 Kubernetes 版本并回收孤儿 CAS 镜像 blob（保留共享层）
bash tools/artifact-refresh.sh --prune --remove-kube-version v1.33.13 --gc-blobs --dry-run
bash tools/artifact-refresh.sh --prune --remove-kube-version v1.33.13 --gc-blobs

# 3. 增删 KubeKey 制品后刷新/校验镜像制品摘要，并分别打包轻代码包或冷资产包
bash tools/artifact-refresh.sh
bash tools/artifact-refresh.sh --verify-full
bash tools/pack-release.sh --mode app
```

| 脚本或命令 | 用途与运行环境要求 |
| --- | --- |
| `bash tools/pack-release.sh --mode app\|assets\|full` | 分层生成约 1 至 2 MB 热代码迭代包（`app`，不含 `assets/`）、9.2 GB 冷资产包（`assets`）或全量交付包（`full`），自动排除运行态与 macOS 杂项。 |
| `bash tools/artifact-refresh.sh` | 刷新或全量校验 `assets/artifact/kubekey/SHA256SUMS` 与 `assets/artifact/SHA256SUMS`，并支持 `--merge` 增量合并与 `--prune --gc-blobs` 裁剪回收。 |
| `bash tools/kk-fetch.sh --version v4.0.10 --apply` | 在联网机下载并安装官方 `kk` 二进制到 `assets/tools/<arch>/kk`。 |
| `bash tools/fetch-static-tools.sh` | 在联网机从 Debian 镜像提取并校验纯静态双架构 `busybox`（`amd64`/`arm64`）到 `assets/tools/<arch>/busybox`。 |
| `sudo bash package.sh` | 在联网 Linux 制包机根据 [package-config.yaml](package-config.yaml) 导出并生成新的目录化 `assets/artifact/kubekey/`（离线接收环境不要运行；传入 `KEEP_ARTIFACT_TGZ=true` 可保留兼容 `.tgz`）。 |
| `bash tools/verify-dev.sh` | 一键运行本地研发校验（含 Shell/Python 语法检查、静态卫生/Web-CLI 对齐守卫与全部 `tests/test_*.py` 回归测试）。 |

---

## 9. 离线资产第三方组件与许可

顶层编排与交付脚本不改变以下第三方组件的原有开源许可条款：

| 组件 | 资产位置与版本 | 上游项目 / 许可说明 |
| --- | --- | --- |
| KubeKey | `assets/tools/{amd64,arm64}/kk`（`v4.0.10`） | Apache-2.0（[kubesphere/kubekey](https://github.com/kubesphere/kubekey)） |
| jq | `assets/tools/{amd64,arm64}/jq`（`1.8.1` 静态二进制） | MIT（[jqlang/jq](https://github.com/jqlang/jq)） |
| BusyBox | `assets/tools/{amd64,arm64}/busybox`（`1.37.0` Debian 纯静态 ELF） | GPL-2.0（[busybox.net](https://busybox.net/)） |
| pigz | `assets/tools/{amd64,arm64}/pigz`（`2.8` + `zlib` 纯静态 ELF） | zlib license（[zlib.net/pigz](https://zlib.net/pigz/)） |
| ORAS | `assets/artifact/tools/{amd64,arm64}/oras_1.3.0_linux_*.tar.gz` | Apache-2.0（许可副本见 [licenses/ORAS-1.3.0-LICENSE](licenses/ORAS-1.3.0-LICENSE)） |
| nerdctl | `assets/artifact/tools/{amd64,arm64}/nerdctl-2.2.1-linux-*.tar.gz` | Apache-2.0（[containerd/nerdctl](https://github.com/containerd/nerdctl)） |
| Kubernetes / etcd / Harbor / CRI / CNI | `assets/artifact/kubekey/`（候选 Kubernetes `v1.36.4`、`v1.35.8`、`v1.34.11`、`v1.33.13`，Harbor `v2.16.0`） | 详列于 `assets/artifact/kubekey/manifests.yaml` 与 [kk-project/roles/defaults/vars/](kk-project/roles/defaults/vars/)，以各自上游发行许可为准 |
| 离线 OS 系统依赖包 | `assets/deps/k8s-depends_<os>_<arch>.tgz` | 各发行版原始 `.deb`/`.rpm` 二进制包，版权与许可随各软件包 `/usr/share/doc/` 或发行说明保留 |
