/* Pure, DOM-free workbench rules shared by the browser and Node tests. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.RiseWorkbenchLogic = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  function nextNodeName(baseName, usedNames) {
    const used = new Set(usedNames || []);
    const base = String(baseName || 'node');
    const match = /^(.*?)(\d+)$/.exec(base);
    let candidate;
    if (match) {
      let number = Number(match[2]) + 1;
      do { candidate = match[1] + number; number += 1; } while (used.has(candidate));
    } else {
      let number = 2;
      do { candidate = base + number; number += 1; } while (used.has(candidate));
    }
    return candidate;
  }
  function nextIPv4(address) {
    const parts = String(address || '').split('.');
    if (parts.length !== 4 || parts.some((part) => !/^\d{1,3}$/.test(part))) return '';
    const octets = parts.map((part) => Number(part));
    if (octets.some((part) => part < 0 || part > 255)) return '';
    octets[3] += 1;
    if (octets[3] > 254) { octets[3] = 1; octets[2] += 1; }
    if (octets[2] > 254) { octets[2] = 1; octets[1] += 1; }
    if (octets[1] > 254) return '';
    return octets.join('.');
  }
  function storageLinks(dataPath, dataMode, options) {
    if (String(dataMode == null ? '' : dataMode) === 'native') return [];
    let base = String(dataPath == null ? '' : dataPath).trim();
    if (!base || base === '/') base = '/data';
    base = base.replace(/\/+$/, '');
    const opts = options || {};
    const roles = Array.isArray(opts.roles) ? opts.roles : [];
    const filterByRoles = roles.length > 0;
    const hasK8s = !filterByRoles || roles.some((r) => r === 'control_plane' || r === 'worker');
    const hasRegistry = !filterByRoles || roles.indexOf('registry') >= 0;
    const harborSource = String(opts.harborSourceDir || '').trim() || '/var/lib/harbor/data';
    const links = [];
    if (hasK8s || hasRegistry) {
      links.push({source: '/var/lib/containerd', name: 'containerd', target: base + '/containerd'});
    }
    if (hasK8s) {
      links.push({source: '/var/lib/kubelet', name: 'kubelet', target: base + '/kubelet'});
    }
    if (hasRegistry) {
      links.push(
        {source: '/var/lib/docker', name: 'docker', target: base + '/docker'},
        {source: harborSource, name: 'registry (Harbor)', target: base + '/harbor'}
      );
    }
    if (opts.localStorage && opts.localPath && hasK8s) {
      links.push({source: 'local-pv', name: 'local-pv', target: String(opts.localPath)});
    }
    if (opts.nfsMode && opts.nfsMode !== 'none' && opts.nfsPath) {
      const showNfs = !filterByRoles || !opts.nfsNode || !opts.nodeName || opts.nfsNode === opts.nodeName;
      if (showNfs) links.push({source: 'nfs', name: 'nfs', target: String(opts.nfsPath)});
    }
    return links;
  }
  function ruleVisible(rule, values) {
    if (!rule) return true;
    if (Array.isArray(rule.all)) return rule.all.every((part) => ruleVisible(part, values));
    if (Array.isArray(rule.any)) return rule.any.some((part) => ruleVisible(part, values));
    const value = values && values[rule.field];
    if (rule.equals !== undefined && value !== rule.equals) return false;
    if (rule.notEquals !== undefined && value === rule.notEquals) return false;
    if (Array.isArray(rule.in) && !rule.in.includes(value)) return false;
    if (Array.isArray(rule.notIn) && rule.notIn.includes(value)) return false;
    return true;
  }
  function schemaRules(schemaObj) {
    const map = {};
    const settings = schemaObj && Array.isArray(schemaObj.settings) ? schemaObj.settings : [];
    settings.forEach((field) => {
      if (field && field.key && field.visible_when) map[field.key] = field.visible_when;
    });
    return map;
  }
  function syncMasterEtcdRoles(roles, toggledRole, checked) {
    const current = Array.isArray(roles) ? roles.slice() : [];
    if (toggledRole !== 'control_plane' && toggledRole !== 'etcd') {
      const idx = current.indexOf(toggledRole);
      if (checked && idx < 0) current.push(toggledRole);
      if (!checked && idx >= 0) current.splice(idx, 1);
      return current;
    }
    const filtered = current.filter((role) => role !== 'control_plane' && role !== 'etcd');
    if (checked) {
      filtered.push('control_plane', 'etcd');
    }
    return filtered;
  }
  function validateMasterEtcdTopology(nodes, components) {
    const list = Array.isArray(nodes) ? nodes : [];
    let masterCount = 0;
    let etcdCount = 0;
    for (let i = 0; i < list.length; i += 1) {
      const roles = Array.isArray(list[i] && list[i].roles) ? list[i].roles : [];
      const hasMaster = roles.indexOf('control_plane') >= 0;
      const hasEtcd = roles.indexOf('etcd') >= 0;
      if (hasEtcd && !hasMaster) {
        return {
          valid: false,
          masterCount: masterCount,
          etcdCount: etcdCount + 1,
          coLocated: false,
          reason: 'Etcd 必须与 Master 同机部署，禁止在非 Master 节点单独勾选 Etcd。'
        };
      }
      if (hasMaster) masterCount += 1;
      if (hasEtcd) etcdCount += 1;
    }
    if (components === 'harbor') {
      return {valid: true, masterCount: masterCount, etcdCount: etcdCount, coLocated: true, reason: ''};
    }
    if (etcdCount > 0 && etcdCount !== masterCount) {
      return {
        valid: false,
        masterCount: masterCount,
        etcdCount: etcdCount,
        coLocated: false,
        reason: 'Master 与 Etcd 必须同机一一对应（当前 Master：' + masterCount + '，Etcd：' + etcdCount + '）。'
      };
    }
    if (masterCount < 1 || masterCount % 2 === 0) {
      return {
        valid: false,
        masterCount: masterCount,
        etcdCount: etcdCount,
        coLocated: true,
        reason: 'Master 与 Etcd 节点数量必须为 1、3、5… 正奇数（当前为 ' + masterCount + '），偶数节点存在高可用脑裂风险。'
      };
    }
    return {valid: true, masterCount: masterCount, etcdCount: etcdCount || masterCount, coLocated: true, reason: ''};
  }
  function uiStorageStrategy(dataMode) {
    const mode = String(dataMode == null ? 'native' : dataMode);
    if (mode === 'provision' || mode === 'format' || mode === 'auto') {
      return {strategy: 'provision', symlink: true};
    }
    return {strategy: 'reuse', symlink: mode === 'existing'};
  }
  function modelDataMode(strategy, symlink) {
    if (strategy === 'provision') return 'provision';
    return symlink ? 'existing' : 'native';
  }
  function pruneConfig(config, rules, authMode) {
    const copy = JSON.parse(JSON.stringify(config));
    Object.keys(rules || {}).forEach((key) => {
      if (!ruleVisible(rules[key], copy.settings)) delete copy.settings[key];
    });
    if (copy.settings && copy.settings.COMPONENTS === 'harbor') {
      copy.settings.NFS_MODE = 'none';
      copy.settings.NFS_CSI_ENABLED = false;
      copy.settings.LOCAL_STORAGE = false;
    }
    if (copy.settings && copy.settings.COMPONENTS !== 'harbor' && copy.settings.CLUSTER_VERIFY_MODE === 'cross-node') {
      const k8sCount = (copy.nodes || []).filter((n) => Array.isArray(n.roles) && (n.roles.indexOf('control_plane') >= 0 || n.roles.indexOf('worker') >= 0)).length;
      if (k8sCount < 2) copy.settings.CLUSTER_VERIFY_MODE = 'selected-node';
    }
    if (!(copy.nodes || []).some((node) => node.connection === 'ssh')) {
      delete copy.settings.SSH_AUTH_MODE;
      delete copy.settings.SSH_KEY;
    }
    const allNodes = copy.nodes || [];
    const anyExplicitEtcd = allNodes.some((node) => Array.isArray(node.roles) && node.roles.indexOf('etcd') >= 0);
    copy.nodes = allNodes.map((node) => {
      const row = JSON.parse(JSON.stringify(node));
      if (!anyExplicitEtcd && Array.isArray(row.roles) && row.roles.indexOf('control_plane') >= 0 && row.roles.indexOf('etcd') < 0) {
        row.roles.push('etcd');
      }
      if (row.connection === 'local') {
        delete row.user; delete row.port; delete row.password_env;
      } else if (authMode !== 'password') {
        delete row.password_env;
      }
      if ((row.data_mode !== 'format' && row.data_mode !== 'provision') || !String(row.device || '').trim()) {
        delete row.device;
      }
      return row;
    });
    return copy;
  }
  function detectScenarioPreset(config) {
    const s = (config && config.settings) || {};
    const nodes = Array.isArray(config && config.nodes) ? config.nodes : [];
    const comp = String(s.COMPONENTS || 'all');
    const reg = String(s.REGISTRY_MODE || 'harbor');
    const ep = String(s.ENDPOINT_TYPE || 'local');
    let masters = 0;
    let pureWorkers = 0;
    let registries = 0;
    nodes.forEach((n) => {
      const roles = Array.isArray(n && n.roles) ? n.roles : [];
      const hasMaster = roles.indexOf('control_plane') >= 0;
      const hasWorker = roles.indexOf('worker') >= 0;
      const hasReg = roles.indexOf('registry') >= 0;
      if (hasMaster) masters += 1;
      else if (hasWorker) pureWorkers += 1;
      if (hasReg) registries += 1;
    });
    if (comp === 'harbor') {
      if (reg === 'harbor' && nodes.length === 1 && registries === 1 && masters === 0) return 'harbor';
      if (reg === 'ha-harbor' && nodes.length === 2 && registries === 2 && masters === 0) return 'harbor';
      return 'custom';
    }
    if (comp === 'k8s') {
      if (reg === 'external-registry' && ep === 'local' && nodes.length === 2 && masters === 1 && pureWorkers === 1 && registries === 0) {
        return 'k8s-only';
      }
      return 'custom';
    }
    if (comp === 'all' && reg === 'harbor') {
      if (ep === 'kube-vip' && nodes.length === 3 && masters === 3 && registries === 1) return 'ha';
      if (ep === 'local' && nodes.length === 1 && masters === 1 && registries === 1 && nodes[0] && nodes[0].connection === 'local') {
        return 'single';
      }
    }
    return 'custom';
  }
  function parseExternalRegistryUrl(rawUrl) {
    if (typeof rawUrl !== 'string') {
      return {valid: false, empty: true, error: '外部仓库地址必须是文本'};
    }
    const raw = rawUrl.trim();
    if (!raw) {
      return {valid: false, empty: true, error: '请填写外部镜像仓库地址（EXTERNAL_REGISTRY_URL）'};
    }
    for (let i = 0; i < raw.length; i += 1) {
      const code = raw.charCodeAt(i);
      if (/\s/.test(raw[i]) || code < 32 || code === 127) {
        return {valid: false, empty: false, error: '外部仓库地址不能包含空格或控制字符'};
      }
    }
    if (raw.indexOf('?') >= 0 || raw.indexOf('#') >= 0) {
      return {valid: false, empty: false, error: '外部仓库地址不能包含查询参数 (?) 或片段 (#)'};
    }
    if (raw.indexOf('@') >= 0) {
      return {valid: false, empty: false, error: '外部仓库地址中不要嵌入账号密码，请填写在独立账号/密码字段中'};
    }
    let plainHttp = false;
    let scheme = 'https';
    let rest = raw;
    if (raw.indexOf('http://') === 0) {
      plainHttp = true;
      scheme = 'http';
      rest = raw.slice(7);
    } else if (raw.indexOf('https://') === 0) {
      rest = raw.slice(8);
    } else if (raw.indexOf('://') >= 0) {
      return {valid: false, empty: false, error: '外部仓库地址仅支持 https:// 或 http://（或省略协议默认 https）'};
    }
    rest = rest.replace(/\/+$/, '');
    if (!rest || rest[0] === '/') {
      return {valid: false, empty: false, error: '外部仓库地址缺少主机名或 IP'};
    }
    const slashIdx = rest.indexOf('/');
    const hostPort = slashIdx >= 0 ? rest.slice(0, slashIdx) : rest;
    const pathPart = slashIdx >= 0 ? rest.slice(slashIdx + 1) : '';
    let host = hostPort;
    let port = plainHttp ? 80 : 443;
    let explicitPort = false;
    const colonIdx = hostPort.indexOf(':');
    if (colonIdx >= 0) {
      const portStr = hostPort.slice(colonIdx + 1);
      host = hostPort.slice(0, colonIdx);
      if (!host || !/^\d+$/.test(portStr)) {
        return {valid: false, empty: false, error: '外部仓库端口格式无效：' + hostPort};
      }
      port = parseInt(portStr, 10);
      if (port < 1 || port > 65535) {
        return {valid: false, empty: false, error: '外部仓库端口超出范围 (1-65535)：' + port};
      }
      explicitPort = true;
    }
    const ipv4Parts = host.split('.');
    const hostIsIp = ipv4Parts.length === 4 && ipv4Parts.every((p) => /^(?:0|[1-9]\d*)$/.test(p) && Number(p) <= 255);
    if (!hostIsIp && !/^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$/.test(host)) {
      return {valid: false, empty: false, error: '外部仓库主机名格式无效：' + host};
    }
    if (!hostIsIp) host = host.toLowerCase();
    let projectPrefix = '';
    if (pathPart) {
      if (pathPart.indexOf('//') >= 0) {
        return {valid: false, empty: false, error: '外部仓库项目前缀不能包含连续斜杠：' + pathPart};
      }
      const segments = pathPart.split('/').map((s) => s.toLowerCase());
      for (let i = 0; i < segments.length; i += 1) {
        const seg = segments[i];
        if (!seg || seg === '.' || seg === '..' || !/^[a-z0-9][a-z0-9._-]*$/.test(seg)) {
          return {valid: false, empty: false, error: '外部仓库项目前缀片段无效：' + (seg || '(空)')};
        }
      }
      projectPrefix = segments.join('/');
    }
    const defaultPort = plainHttp ? 80 : 443;
    const authority = (explicitPort && port !== defaultPort) ? (host + ':' + port) : host;
    const ref = projectPrefix ? (authority + '/' + projectPrefix) : authority;
    return {
      valid: true,
      empty: false,
      scheme: scheme,
      plain_http: plainHttp,
      host: host,
      port: port,
      host_is_ip: hostIsIp,
      authority: authority,
      project_prefix: projectPrefix,
      ref: ref
    };
  }
  function buildExternalRegistryPreview(settings) {
    const s = settings || {};
    const parsed = parseExternalRegistryUrl(String(s.EXTERNAL_REGISTRY_URL || ''));
    const kubeVer = String(s.KUBE_VERSION || 'v1.36.4').trim() || 'v1.36.4';
    const hasCa = Boolean(String(s.HARBOR_CA || '').trim());
    const skipTls = s.REGISTRY_SKIP_TLS_VERIFY === true;
    const hasUser = Boolean(String(s.REGISTRY_USERNAME || '').trim());
    const upload = s.REGISTRY_UPLOAD !== false;
    const warnings = [];
    if (!parsed.valid) {
      return {valid: false, parsed: parsed, upload: upload, hasUser: hasUser, tlsMode: 'unknown', examples: [], warnings: warnings};
    }
    let tlsMode = 'system-ca';
    if (parsed.plain_http) {
      tlsMode = 'plain-http';
      warnings.push('当前使用明文 http:// 仓库，仅建议用于受控内网；不得同时填写 HARBOR_CA。');
      if (hasCa) warnings.push('配置冲突：http:// 明文仓库与 HARBOR_CA 不能同时存在，请移除 HARBOR_CA。');
    } else if (hasCa && skipTls) {
      tlsMode = 'conflict';
      warnings.push('配置冲突：已提供 HARBOR_CA 时不应再开启 REGISTRY_SKIP_TLS_VERIFY，请二选一。');
    } else if (hasCa) {
      tlsMode = 'custom-ca';
    } else if (skipTls) {
      tlsMode = 'skip-verify';
      warnings.push('风险提示：已开启“跳过 TLS 证书校验”，不校验服务端证书，仅建议在未提供 CA 的内网测试环境临时启用。');
    }
    const base = parsed.ref;
    const examples = [
      base + '/kubesphere/kube-apiserver:' + kubeVer,
      base + '/kubesphere/pause:3.10',
      base + '/openebs/linux-utils:4.2.0'
    ];
    return {
      valid: true,
      parsed: parsed,
      upload: upload,
      hasUser: hasUser,
      tlsMode: tlsMode,
      examples: examples,
      warnings: warnings
    };
  }
  function buildTroubleshootingGuide(job, logText) {
    if (!job || ['failed', 'stopped', 'interrupted'].indexOf(job.state) < 0) return null;
    const rawStage = String(job.failed_stage || job.stage || 'all');
    const stageNames = {
      access: '节点接入检查 (access)',
      prepare: '磁盘与节点准备 (prepare)',
      deps: '系统依赖安装 (deps)',
      'services-init': 'NTP/NFS 服务初始化 (services-init)',
      'services-verify': 'NTP/NFS 服务验收 (services-verify)',
      'harbor-install': 'Harbor 仓库部署 (harbor-install)',
      'harbor-projects': 'Harbor 项目初始化 (harbor-projects)',
      'images-import': '离线镜像导入 (images-import)',
      'images-verify': 'Harbor 镜像验收 (images-verify)',
      'k8s-install': 'Kubernetes 集群部署 (k8s-install)',
      'node-images-verify': '节点镜像拉取校验 (node-images-verify)',
      'cluster-verify': '集群功能验收 (cluster-verify)',
      ledger: '台账生成 (ledger)',
      'add-workers': '扩容 Worker (add-workers)',
      reset: '重置 K8s 集群 (reset)',
      redeploy: '重新部署 K8s (redeploy)',
      resume: '断点续跑 (resume)',
      all: '全量交付 (all)'
    };
    const isMaintenance = ['add-workers', 'reset', 'redeploy'].indexOf(job.stage) >= 0;
    const resumable = !isMaintenance;
    const tail = String(logText || '').slice(-40960);
    const rules = [
      {
        signal: 'SSH/免密/sudo',
        re: /(Permission denied|Connection refused|Connection timed out|No route to host|sshpass|sudo:|免密|公钥|SSH 认证)/i,
        tip: 'SSH/权限问题：核对节点 IP、端口、用户名、密码或控制端私钥（SSH_KEY）权限（0600），确保 root 或免密 sudo 可非交互执行。'
      },
      {
        signal: '克隆虚机/身份冲突',
        re: /(machine[-_.]?id|product_uuid|节点身份变化|节点身份为空或重复|节点标识重复|身份重复|identity)/i,
        tip: '节点身份/UUID 冲突：若虚机由同一模板克隆，请清理 /etc/machine-id 与 /var/lib/dbus/machine-id 后通过 dbus-uuidgen 重建并确认唯一主板 UUID。'
      },
      {
        signal: '磁盘/fstab/空间',
        re: /(已有数据|fstab|findmnt|可用空间|根盘.*空间|MIN_ROOT_FREE_GIB|provision|格式化|ftype|storage)/i,
        tip: '存储与空间问题：检查根盘/数据盘可用空间（必要时在 1C 调低 MIN_ROOT_FREE_GIB），确认 /etc/fstab 无失效条目，或清理由旧运行时遗留的 /var/lib/{containerd,kubelet} 后重试。'
      },
      {
        signal: 'OS/离线依赖包',
        re: /(实际OS与依赖包不匹配|deps|dpkg|apt-get|rpm|yum|dnf|麒麟|kylin)/i,
        tip: '系统依赖不匹配：先在 1B 执行「探测节点连通性」自动校准节点 OS 类型与架构，再核对 ./assets/deps/、同级 ../assets/deps/ 或 RISE_ASSETS_DIR/deps 下是否存在匹配的 .tgz 依赖包。'
      },
      {
        signal: 'NTP/NFS',
        re: /(chrony|ntp|mount\.nfs|exportfs|rpcbind|NFS)/i,
        tip: '时间同步/NFS 异常：检查 NTP 上游可达性（纯离线自建可开启 NTP_ALLOW_LOCAL=true）与 NFS 导出路径权限，或暂时将 NFS 模式调为 none 后续跑。'
      },
      {
        signal: '端口/运行中组件',
        re: /(端口占用|仓库端口占用|address already in use|运行中的服务:)/i,
        tip: '端口或残留服务冲突：核查对应端口占用进程（ss -tlpn）及节点上是否运行旧版 containerd/docker/kubelet；空闲运行时可在 1B 探测卡片点击受控清理，旧集群请走受管 reset。'
      },
      {
        signal: 'VIP/CIDR/Calico',
        re: /(Calico路由|CIDR|路由与集群|kube-vip|6443|VRRP|keepalived)/i,
        tip: '网络路由/VIP 冲突：确认 POD_CIDR 与 SERVICE_CIDR 不与宿主机网段重叠，kube-vip/Harbor VIP 未被其他主机占用且同二层可达；残留 CNI 路由需清理或 reset。'
      },
      {
        signal: 'Harbor/TLS/镜像',
        re: /(harbor|x509|certificate|manifest unknown|镜像验收|preflight)/i,
        tip: 'Harbor 或镜像校验失败：确认 Harbor 端口（默认 443）、HARBOR_DOMAIN 与自签 CA 证书匹配，必要时从 harbor-projects 或 images-import 重跑补齐离线镜像。'
      }
    ];
    const stageHints = {
      access: '接入检查阶段未改动节点集群状态：优先排查 SSH 连通性、sudo 权限、克隆机重复 ID 与 1B 探测出的端口/服务冲突。',
      prepare: '准备阶段失败多与磁盘挂载点、fstab 校验、候选空盘或可用空间阈值有关；确认设备与挂载策略后可继续。',
      deps: '系统依赖安装失败：确认控制端与目标节点 OS 架构一致且 DEPS_MODE=bundle 对应依赖包完整无缺。',
      'services-init': '前置服务初始化失败：核对 NTP/NFS 节点角色与路径；调整 NTP_MODE 或将 NFS_MODE 设为 none 后可勾选“使用当前表单配置续跑”。',
      'services-verify': '前置服务验收失败：登录目标节点核查 chronyc sources/tracking 及 NFS 读写权限后重跑当前阶段。',
      'harbor-install': 'Harbor 部署失败：检查 registry 节点 Docker/容器运行时状态、443 端口及 HARBOR_VIP（如 HA）二层可达性。',
      'harbor-projects': 'Harbor 项目初始化失败：核对 Harbor 管理员密码（默认 Harbor@123456）、域名解析与 HTTPS 证书健康状况。',
      'images-import': '离线镜像导入失败：确认离线制品目录完整性、仓库磁盘剩余空间以及 Harbor 认证可用性。',
      'images-verify': 'Harbor 镜像验收失败：确认目标 K8s 版本所需全部离线镜像已推送至预期项目且摘要完整。',
      'k8s-install': 'Kubernetes 安装失败：查看 KubeKey 日志中的具体失败 Task（常见为 kubeadm init/join、VIP 抢占或 containerd 拉取问题）。',
      'node-images-verify': '节点镜像拉取校验失败：核查各节点 /etc/containerd/certs.d/ 下 Harbor CA 与 hosts.toml 配置是否已同步生效。',
      'cluster-verify': '集群功能验收失败：使用 kubectl get pods -A 核查 CoreDNS、Calico 与测试 Pod/PVC 调度及网络连通性。',
      'add-workers': '扩容 Worker 失败不会破坏既有控制平面：请按日志修复新节点条件后在「受管集群与运维」核查新节点并重新发起扩容。',
      reset: '重置 K8s 集群失败：检查节点 SSH 可达性与残余 kubelet/etcd 进程，必要时在控制端使用 CLI 完成清理后再试。',
      redeploy: '重新部署失败：核对目标版本离线目录与 Harbor CA/密码，定位失败步骤并查看 runs/ 下详细日志。'
    };

    const matchedSignals = [];
    const suggestions = [];
    const pushUnique = (text) => {
      if (text && suggestions.indexOf(text) < 0) suggestions.push(text);
    };
    rules.forEach((rule) => {
      if (rule.re.test(tail)) {
        matchedSignals.push(rule.signal);
        pushUnique(rule.tip);
      }
    });
    if (job.state === 'stopped') {
      pushUnique('任务由人工手动停止：部分节点可能保留了中断前的阶段状态，请结合下方日志确认停留在哪一步。');
    }
    if (stageHints[rawStage]) {
      pushUnique(stageHints[rawStage]);
    }
    if (suggestions.length < 2) {
      pushUnique('先点击日志栏「仅看异常与阶段」，结合上方阶段时间线中的首个失败节点与退出码定位直接原因。');
    }

    const recoverySteps = [];
    if (isMaintenance) {
      recoverySteps.push('1. 先点开日志栏「仅看异常与阶段」，定位具体失败节点与命令退出原因。');
      recoverySteps.push('2. 按报错提示修复目标节点环境或核对集群密码/路径，然后返回「受管集群与运维」刷新集群状态。');
      recoverySteps.push('3. 勿直接手动删改 state 回执目录；如需同配置重建 K8s 集群，请在确认业务允许后执行 reset → redeploy（重置后不可修改基础配置）。');
    } else {
      recoverySteps.push('1. 先用「仅看异常与阶段」定位首个 [ERROR] 或失败 Task，并按上述原因修复节点环境或调整第 1 步参数。');
      if (rawStage === 'access' || rawStage === 'prepare') {
        recoverySteps.push('2. 当前尚未部署 Harbor/K8s 组件：修改配置或清理节点后，可直接点「从选定阶段重跑/续跑 (resume)」；仅需推翻全部参数重新建任务时才点「清理失败占位并重来」。');
      } else {
        recoverySteps.push('2. 修复后保持上方「起始阶段」（默认失败阶段）并勾选「使用当前表单配置续跑」，点击「从选定阶段重跑/续跑 (resume)」接续完成。');
        recoverySteps.push('3. 节点上已写入组件状态时请勿使用「清理失败占位并重来」；若仅需同配置重装 K8s，请前往「受管集群与运维」执行 reset → redeploy（不可修改基础配置）；若需更改核心拓扑/CIDR，需彻底清理环境后重新部署。');
      }
    }

    const directErrors = [];
    const directHints = [];
    let inspectPath = '';
    let inspectCommand = '';
    const logLines = tail ? tail.split(/\r?\n/) : [];
    const errorLineRe = /(\[ERROR\]|FAILED!|FATAL|fatal:|Traceback \(most recent call last\)|(?:Type|Value|Runtime|Key|Import|ModuleNotFound|FileNotFound|Attribute|Permission)Error:|Error:|No such file or directory|Permission denied|sudo:|Connection refused|Connection timed out|No route to host|退出码 [1-9])/i;
    const bannerNoiseRe = /^(Authorized users only|All activities may be monitored|Warning: Permanently added|Please login as)/i;
    const meaningfulLines = [];
    for (let i = 0; i < logLines.length; i += 1) {
      const cleaned = logLines[i].trim();
      if (!cleaned) continue;
      if (!bannerNoiseRe.test(cleaned)) meaningfulLines.push(cleaned);
      if (/^\[HINT\]/i.test(cleaned)) {
        const hintText = cleaned.replace(/^\[HINT\]\s*/i, '').trim();
        if (hintText && directHints.indexOf(hintText) < 0) directHints.push(hintText);
        continue;
      }
      if (errorLineRe.test(cleaned) && directErrors.indexOf(cleaned) < 0) {
        directErrors.push(cleaned);
      }
      const detailLogMatch = /(?:详细日志：|日志:\s*)([^\s）)]+\.log)/.exec(cleaned);
      if (detailLogMatch) {
        inspectPath = detailLogMatch[1];
        inspectCommand = 'tail -n 80 ' + inspectPath;
      } else {
        const runDirMatch = /运行记录：\s*(\S+)/.exec(cleaned);
        if (runDirMatch) {
          inspectPath = runDirMatch[1];
          inspectCommand = 'ls -la ' + inspectPath + ' && tail -n 80 ' + inspectPath + '/*.log 2>/dev/null || true';
        }
      }
    }
    if (!inspectCommand && job.runs_dir) {
      inspectPath = String(job.runs_dir);
      inspectCommand = 'ls -lt ' + inspectPath + ' | head -n 10';
    }

    return {
      title: (job.state === 'stopped' ? '任务已停止 · 排障与恢复引导' : '执行异常 · 排障与恢复引导'),
      stage: rawStage,
      stageLabel: stageNames[rawStage] || rawStage,
      resumable: resumable,
      matchedSignals: matchedSignals,
      directErrors: directErrors.slice(-4),
      directHints: directHints.slice(-2),
      fallbackTailLines: meaningfulLines.slice(-12),
      inspectPath: inspectPath,
      inspectCommand: inspectCommand,
      suggestions: suggestions.slice(0, 4),
      recoverySteps: recoverySteps
    };
  }
  function findResumableJob(jobs, currentJob, targetCluster) {
    const hasWorkflowProgress = (j) => {
      if (!j || !j.workflow_stages || typeof j.workflow_stages !== 'object') return false;
      return Object.keys(j.workflow_stages).some((k) => {
        const st = j.workflow_stages[k];
        return st && st !== 'pending';
      });
    };
    const isResumableDeploy = (j) => Boolean(
      j && ['failed', 'stopped', 'interrupted'].indexOf(j.state) >= 0
        && ['add-workers', 'reset', 'redeploy'].indexOf(j.stage) < 0
        && hasWorkflowProgress(j)
    );
    const cluster = targetCluster || (currentJob && currentJob.cluster_name) || '';
    if (!cluster) return isResumableDeploy(currentJob) ? currentJob : null;
    const list = Array.isArray(jobs) ? jobs : [];
    for (let i = 0; i < list.length; i += 1) {
      const j = list[i];
      if (!j || j.cluster_name !== cluster) continue;
      if (j.stage === 'reset' && j.state === 'succeeded') return null;
      if (['add-workers', 'reset', 'redeploy'].indexOf(j.stage) >= 0) continue;
      if (j.state === 'succeeded') return null;
      if (!hasWorkflowProgress(j)) continue;
      if (isResumableDeploy(j)) return j;
      return null;
    }
    return null;
  }
  return {
    nextNodeName: nextNodeName,
    nextIPv4: nextIPv4,
    storageLinks: storageLinks,
    uiStorageStrategy: uiStorageStrategy,
    modelDataMode: modelDataMode,
    ruleVisible: ruleVisible,
    schemaRules: schemaRules,
    syncMasterEtcdRoles: syncMasterEtcdRoles,
    validateMasterEtcdTopology: validateMasterEtcdTopology,
    pruneConfig: pruneConfig,
    detectScenarioPreset: detectScenarioPreset,
    parseExternalRegistryUrl: parseExternalRegistryUrl,
    buildExternalRegistryPreview: buildExternalRegistryPreview,
    buildTroubleshootingGuide: buildTroubleshootingGuide,
    findResumableJob: findResumableJob
  };
});
