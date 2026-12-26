# Delivery 协作与工程规范

适用于当前仓库（`https://github.com/LuandQy/k8s_install`），面向后续维护者与 AI 协作（现场客户交付操作以单文档 `README.md` 为准）。本文件只定**硬红线、价值排序与完工标准**，不束缚具体实现；防回退断言与上游 `kk-project/` 补丁清单见 `tests/test_static_hygiene.py`，历史根因档案按需查阅 `tests/ROOT_CAUSES.md`。

## 1. 硬红线（Non-Negotiables）

- **信任边界**：面向可信内网的 `root`/`sudo` 管理员工具。保留防误操作护栏（`ensure_root`、破坏性操作二次确认、`flock` 互斥、`[REDACTED]` 脱敏），**不加回**重安全防御（Web Token、`Origin`/`Host` 拦截、双进程提权、源码指纹锁）。
- **冷热分离与搜索禁区**：冷资产固化在 `assets/`（约 9.2 GB，支持 `RISE_ASSETS_DIR` / `--assets-dir` 外置），Git 仅托管热代码，严禁提交 `assets/`、`runtime/`、`cluster-vars.env` 或大归档包；严禁对根目录做无范围全文搜索，检索限定在 `deploy.sh`、`lib/`、`web/`、`kk-project/`、`tools/`、`tests/`。
- **架构主线与单文档**：保持 `assets/artifact/kubekey/` 目录化免解压、Harbor/K8s 并行编排、`DEPS_MODE=bundle`（保留内网源 `online`）与静态工具优先；新增独立前置能力走 `extensions/` 插件；交付包保持单 `README.md`（不建 `docs/`，避免破折号），并随包携带 `AGENTS.md`。
- **运行态与安全门禁**：CLI/Web 运行产物统一落 `runtime/`（不默认写 `/tmp`）；不硬编码测试机 IP；`reset`/`redeploy`/清盘等不可逆动作必须显式确认，绝不破坏 `/data` 挂载与宿主机基础服务。

## 2. 价值排序（Trade-offs，冲突时按此裁决）

- **原生优先 > 自研胶水**：凡上游 KubeKey 原生具备的能力（如 `delete_cluster.yaml`、`delete_registry.yaml`），直接委托并只打最小补丁，不另造平行脚本；胶水层反复出坑时优先做减法。
- **第一性原理 > 症状补丁**：遇竞态、时序、清理或跨 OS 疑难，先查阅 `tests/ROOT_CAUSES.md`，禁止条件反射叠加 `sleep`、重试或特判；优先从结构消除问题（单一声明式清单、内网适配参数、直接断言业务终态）。
- **三态幂等收敛 > 盲目跳过或覆写**：宿主机已有状态统一按**自身历史受管**（接管刷新）、**已满足目标**（保留且 `apply`/`verify` 对称放行）、**冲突/不满足**（硬阻塞或先备份告警）决策；配置变更按精确作用域隔离。
- **Web/CLI 同源对称 > 仅 CLI 可用**：核心运维能力须同步闭环 Web 后端 + 前端，复用同一条 CLI/状态机链路，前端关键状态机决策收口到 `web/static/workbench-logic.js` 并附 Node 单测。
- **先删后加 + 同类横扫 > 单点叠补丁**：替换旧实现直接删死代码，不留双套并存；实机暴露缺陷时全仓 `grep` 同类写法一次清零；进入 QA 实机验收后冻结范围，只修 P0/P1 阻断项。

## 3. 仓库地图与协作环境

- `deploy.sh` / `reset.sh` / `redeploy.sh` / `scale-worker.sh`：CLI 入口与安全门禁。
- `lib/`：单一集群状态存储（`state_store.py`）、阶段状态机、资产路径解析（一律走 `resolve_asset_subpath` / `assets_path.py`）与共享函数。
- `kk-project/`：KubeKey 编排与最小上游补丁（升级 v4.x 时按 `tests/test_static_hygiene.py` 顶部清单重打）。
- `web/`：Web API、内置执行器与浅色工作台（禁止 HTML/JS 内联 `style="..."`）。
- `extensions/` / `tools/`：可插拔前置扩展、开发自检与分层发版打包。
- **本机提示**：开发环境为 macOS（Homebrew Bash 5.3 在 `/opt/homebrew/bin/bash`），Linux 专属用例失败属环境边界；小改动直接落地，大重构先对齐方案再动手。

## 4. 完工标准（Definition of Done）与文档自维护

- [ ] 生命周期闭环：`resume` / `redeploy` / `reset --all`（含 `--stateless` 兜底）均无状态或锁残留，Web 与 CLI 同源对称
- [ ] 测试优先于文档：新踩的真实缺陷已固化进 `tests/` 回归或静态守卫，且同类写法已全仓横扫
- [ ] 一键自检全绿：`bash tools/verify-dev.sh` 通过，工作区无 `.test-tmp` / `__pycache__` / `.DS_Store`
- [ ] 发版同步：确认 tag 与版本号一致，执行 `bash tools/pack-release.sh --mode app`（自动携带 `AGENTS.md` 并刷新 `SHA256SUMS`）
- **本文件自维护**：始终保持在 50 行左右，只沉淀跨版本原则、不堆砌具体代码实现；新增系统性根因记入 `tests/ROOT_CAUSES.md`；大改动收尾前须对照本文件反向自查一次。
