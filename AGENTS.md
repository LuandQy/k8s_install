# Delivery 协作与工程规范

适用于当前仓库（`https://github.com/LuandQy/k8s_install`）。本文件只定长期边界、工程原则与验证入口；具体防回退断言与上游 `kk-project/` 补丁清单见 `tests/test_static_hygiene.py`。

## 1. 防跑偏硬边界（Non-Negotiables）

- **信任模型**：面向可信内网的 `root`/`sudo` 管理员工具。只保留防误操作护栏（`ensure_root` 自动提权、破坏性操作二次确认、`flock` 互斥、日志 `[REDACTED]` 脱敏），**不加回**重防御（Web Token、`Origin`/`Host` 拦截、双进程提权、源码指纹锁）。
- **冷热分离与 Git 边界**：冷资产归口 `assets/` 并固化为只读底座，支持 `RISE_ASSETS_DIR` / `--assets-dir` 外置；Git 仅托管热代码，严禁提交 `assets/`、`runtime/`、`cluster-vars.env` 或大归档包。
- **核心架构主线**：保持 `assets/artifact/kubekey/` 目录化免解压 + 按需校验、Harbor 与 K8s 并行编排、`DEPS_MODE=bundle` 与静态工具优先；新增独立前置能力走 `extensions/` 插件，不耦合进 KubeKey 主流程。
- **运行态收口**：CLI 与 Web 运行产物统一写入 `runtime/`（支持环境变量/参数覆写），不把日志或续跑证据默认放到 `/tmp`。
- **客户单文档与安全门禁**：客户交付包保持单 `README.md`（不建 `docs/`，打包自动排除 `AGENTS.md`）；不硬编码测试机 IP，执行 `reset`/`redeploy`/清盘等不可逆动作前必须先确认。

## 2. 防屎山工程原则（Code & Architecture Discipline）

- **原生优先，拒绝重复造轮子**：凡上游 KubeKey 原生已提供的能力（如 `playbooks/delete_cluster.yaml`、`delete_registry.yaml`），优先直接委托调用并仅对上游真实缺陷做最小补丁，不另写平行脚本。外层封装只承担最小不可替代职责（安全门禁、状态/回执与占位管理、Web/CLI 统一适配）。
- **Web 优先，CLI/Web 同源对称**：现场绝大多数操作在 Web 端完成。新增或调整核心运维能力时，必须同步闭环 **Web 后端 + Web 前端**，并复用同一条 CLI/状态机链路（由 `tests/test_static_hygiene.py` 守卫顶层子命令对称性）。
- **生命周期闭环**：每次改动状态机或清理/重装逻辑，必须同步核对 **断点续跑（`resume`）**、**保留底座重装（`redeploy`）** 与 **彻底清零重来（`reset --all` 归档状态并自动释放集群状态与锁）** 三条路径，并守住 `/data` 挂载与宿主机基础服务不被破坏。
- **宿主机已有状态按“归属 + 终态是否满足”收敛**：涉及宿主机配置或基础服务变更时，不按“服务是否存在”盲目跳过，也不一刀切阻塞或无感知覆写。统一按三态决策：**自身历史受管状态**（自动接管刷新并清理旧件）、**已满足本次目标的现场配置**（保留原件、跳过覆写，且 `apply`/`verify` 对称放行）、**冲突或不满足的现场配置**（数据/共享边界硬阻塞，确需接管的系统配置先备份并显式告警）；参数或路径变更按精确作用域隔离，不干扰无关历史配置。
- **交付即防呆，坑点测试化**：离线包跨机拷贝、代理、跨架构（`amd64`/`arm64`）等现场高频问题在执行入口做幂等自愈（如 `normalize_delivery_permissions`、自动 SHA256、`--noproxy '*'`），并把踩过的真实缺陷固化到 `tests/` 回归测试。
- **先删后加，拒绝补丁叠补丁**：替换旧实现时直接删除死代码、冗余参数与无用分支，不保留两套并存实现，不做无依据的过度抽象。

## 3. 模块职责与搜索边界

- **搜索禁区**：严禁对仓库根目录做无范围全文搜索（`assets/` 约 9.2 GB 会导致超时）；所有 `grep`/检索限定在 `deploy.sh`、`lib/`、`web/`、`kk-project/`、`tools/`、`tests/`。
- **职责分层**：
  - `deploy.sh` / `reset.sh` / `redeploy.sh` / `scale-worker.sh`：CLI 路由与安全门禁。
  - `lib/state_store.py` / `lib/workflow.sh` / `lib/common.sh` / `lib/*.sh`：单一集群状态存储（`<state_dir>.state.json` + `<state_dir>.lock`）、阶段状态机、运行时权限自愈与共享基础函数。
  - `kk-project/`：KubeKey 编排与最小上游补丁（升级 KubeKey v4.x 时按 `tests/test_static_hygiene.py` 顶部清单重打）。
  - `web/server.py` / `web/execution.py` / `web/static/`：Web API、内置执行器与 Vercel Geist 浅色工作台（禁止 HTML/JS 内联 `style="..."`）。
  - `extensions/`：可插拔前置扩展；`tools/`：开发自检与发版打包工具。

## 4. 协作节奏与验证入口

- **改动节奏**：小范围明确改动直接落地；大范围重构或架构取舍先给简明方案再动手。
- **环境提示**：本机为 macOS（Homebrew Bash 5.3 在 `/opt/homebrew/bin/bash`，系统 `/bin/bash` 为 3.2 且无 `/etc/os-release`），Linux 专属用例失败属环境边界。
- **一键自检**：每次改动后运行 `bash tools/verify-dev.sh`（串联语法检查、全量 `unittest` 与缓存清理）；热代码发版使用 `bash tools/pack-release.sh --mode app`。
- **文档约束**：`README.md` 避免破折号（`—`/`–`/` -- `），由 `tests/test_docs_consistency.py` 守卫。

## 5. 实机验收与防“修不完”铁律

- **QA 期间冻结范围**：进入实机全流程验收后只修 P0/P1 阻断项，禁止夹带新功能或结构重构；先锁定已实机跑通的 OS 与同构架构基线，未实机覆盖的组合明确标注边界，不靠脑补追求一次全覆盖。
- **同类问题全仓横扫**：实机每暴露一个运行时缺陷（路径写死、代理、权限、静态工具、多架构），必须全仓 `grep` 同类写法一次清零并补回归断言，拒绝单点打补丁导致多轮返工。
- **跨发行版与多架构底线**：
  - 资产路径一律走 `resolve_asset_subpath` / `lib/assets_path.py`，严禁硬编码 `$ROOT/tools/` 或 `$ROOT/artifact/`。
  - 容器内 HTTP/TLS 探测禁止调用 Debian 静态 glibc 版 `busybox wget`（跨 glibc 会触发 NSS `dlopen` SIGSEGV 139），统一复用随包 `curl` 并带齐 `libc` 同目录 NSS 库（`libnss_files.so.2`、`libnss_dns.so.2`、`libresolv.so.2`）。
  - 异构多架构混部须在前置阶段降级或提示（如 `cross-node` 自动降级 `selected-node`），不能跑到最后一步才中断。
- **先做减法再打补丁**：若某个自研胶水层反复出边缘坑，优先评估删减或回归原生能力，不层层叠加兼容分支。
- **第一性原理优于症状补丁（Root-Cause Design Over Symptom Patching）**：遇到反复出现的时序、竞态或清理问题时，禁止条件反射式地叠加 `sleep`、重试循环、`if` 特判或人工清理补丁接口；动手前先拷问三件事：
  1. **参数/机制是否适配离线内网场景**：例如离线局域网 NTP 直接配置 `iburst minpoll 4 maxpoll 6`（16s–64s 轮询）并主动 `chronyc burst 4/4` / `makestep`，从根上消灭公网默认 256s–1024s 指数退避，而不是靠拉长等待时间硬等。
  2. **能否从结构上消灭竞态与对称性漏改**：受管目录、软链、drop-in、hosts 标记统一收口到单一声明式清单 `configs/managed-resources.json`（创建/核验/清理/回归四端共读）；避免多执行器共享同一会被删建的临时路径；运行态占用优先由进程锁推导，减少易残留的静态占位文件。
  3. **校验是否直接断言业务结果而非内部过程符号**：例如 NTP 验收直接校验 `chronyc -n -c tracking` 的参考源 IP、时钟偏移阈值与 Leap Normal，而非依赖 `chronyc sources` 瞬态 `^*` 文本符号。

### 历史 7 类根因与当前治理边界

| 根因类别 | 第一性原理约束 | 当前状态与后续演进边界 |
| :--- | :--- | :--- |
| 受管资源多处硬编码 | 创建 / 核验 / 清理 / 回归四端只读同一份声明式清单 | **已根治**：`configs/managed-resources.json` + 防漂移单测 |
| 照搬公网/单发行版假设 | 离线内网按内网参数与自包含工具链设计，校验盯最终结果 | **已根治**：NTP `minpoll 4 maxpoll 6` + `tracking`、`curl --noproxy '*'`、随包 `curl`+NSS、`resolve_asset_subpath` |
| 结构化数据走错传参通道 | CLI `--set` 只传简单标量，结构化/含逗号数据走 YAML/JSON | **已根治**：`lib/managed_resources.py --inject-yaml` + 单测禁 `--set "rise.managed_` |
| 人工慢节奏掩盖竞态 | 发版前由机器无人值守全自动跑完 A→E 并做宿主机断言 | **已根治**：`tools/e2e-regression.py` |
| 生产者写入与消费者就绪竞态 | 制品先写入 staging 目录再原子 `mv`，校验完成后才发布 `.ready` 信号，禁止轮询目标可执行文件 | **已根治**：`lib/cluster_verify.py`（staging 原子切换 + `.ready` 哨兵）+ 全仓清扫 `until test` |
| 多执行器共享可删建目录 | 避免同机并发执行器共享并 `rm -rf` 同一临时目录 | **已止血（`flock`）**：若未来升级 KubeKey 再遇同类问题，改为按 host 隔离或只清子目录 |
| 静态占位代替运行态真值 | 运行态占用由进程锁推导，持久化状态收口到单一状态机 | **已根治**：`lib/state_store.py` 统一 `<state_dir>.state.json` 与共享集群 `<state_dir>.lock`（`cluster_lock` + `RISE_CLUSTER_LOCK_HELD`），已删除 `claims/` 并完成 4 节点真实浏览器 A→E 实机回归 |

## 6. 收尾自检清单（Definition of Done）

- [ ] 优先复用上游与现有链路，无平行造轮子、无死代码或双套兼容胶水
- [ ] 核心运维能力已同步 Web + CLI，且 `resume` / `redeploy` / `reset --all` 闭环无状态或锁残留
- [ ] 新增或修复的真实缺陷已固化进 `tests/` 回归或静态卫生断言，且同类写法已全仓横扫
- [ ] `bash tools/verify-dev.sh` 全部通过，工作区无 `.test-tmp` / `__pycache__` / `.DS_Store`
- [ ] 涉及发版时已确认 tag 唯一且版本号一致，并执行 `tools/pack-release.sh --mode app`（自动刷新 `SHA256SUMS`）
