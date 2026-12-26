# 历史系统性根因与演进底线（按需查阅）

本文件记录项目实机验收中沉淀的 8 类系统性根因及对应第一性原理治理方案；日常协作红线与价值排序见仓库根目录 `AGENTS.md`，自动化防回退守卫见 `tests/test_static_hygiene.py`。

| 根因类别 | 第一性原理约束 | 当前治理状态与演进边界 |
| :--- | :--- | :--- |
| 受管资源多处硬编码 | 创建 / 核验 / 清理 / 回归四端只读同一份声明式清单 | **已根治**：`configs/managed-resources.json` + 防漂移单测 |
| 照搬公网/单发行版假设 | 按离线内网参数与自包含工具链设计，校验盯业务终态而非瞬态符号 | **已根治**：NTP `minpoll 4 maxpoll 6` + `chronyc tracking`、`curl --noproxy '*'`、随包 `curl`+NSS、`resolve_asset_subpath`、异构架构前置降级 |
| 老基线 OS 隐性运行时假设 | 不假设目标机为现代 Ubuntu，按 Python 3.7 / glibc 2.28 / cgroup v1 守底线并前置探测 | **已根治**：`test_static_hygiene.py` Python 3.7 守卫、多架构 `containerd-static-*`、`inspect.sh` 前置拦截 `cgroup v1 + K8s>=1.35` 与空 `/etc/resolv.conf` |
| 结构化数据走错传参通道 | CLI `--set` 只传简单标量，结构化/含逗号数据走 YAML/JSON | **已根治**：`lib/managed_resources.py --inject-yaml` + 单测禁 `--set "rise.managed_` |
| 人工慢节奏掩盖竞态 | 发版前由机器无人值守跑完 A→E 并做宿主机断言 | **已根治**：`tools/e2e-regression.py` |
| 生产者写入与消费者就绪竞态 | 制品先写入 staging 目录再原子 `mv`，校验完才发 `.ready` 信号，禁轮询目标文件 | **已根治**：`lib/cluster_verify.py`（staging 原子切换 + `.ready` 哨兵 + `ServiceAccount/default` 就绪等待）+ 全仓清扫 `until test` |
| 多执行器共享可删建目录 | 避免同机并发执行器共享并 `rm -rf` 同一临时目录 | **已止血（`flock`）**：若未来升级 KubeKey 再遇同类问题，改为按 host 隔离或只清子目录 |
| 静态占位代替运行态真值 | 运行态占用由进程锁推导，持久化状态收口到单一状态机 | **已根治**：`lib/state_store.py` 统一 `<state_dir>.state.json` 与共享集群 `<state_dir>.lock`（`cluster_lock` + `RISE_CLUSTER_LOCK_HELD`），已删除 `claims/` |
