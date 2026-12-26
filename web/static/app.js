/* Three-step deployment wizard & managed clusters console. Keeps field names aligned with CLI env. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const clone = (value) => JSON.parse(JSON.stringify(value));
  function randomUuid() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
      crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    return hex.slice(0, 8) + '-' + hex.slice(8, 12) + '-' + hex.slice(12, 16) + '-' + hex.slice(16, 20) + '-' + hex.slice(20);
  }
  const BASIC_KEYS = [
    'CLUSTER_NAME', 'COMPONENTS', 'REGISTRY_MODE', 'EXTERNAL_REGISTRY_URL', 'REGISTRY_USERNAME',
    'REGISTRY_UPLOAD', 'REGISTRY_SKIP_TLS_VERIFY', 'HARBOR_DOMAIN', 'HARBOR_VIP', 'HARBOR_VRRP_ID',
    'HARBOR_ADDRESS', 'HARBOR_CA', 'KUBE_VERSION', 'ARTIFACT_FILE', 'ENDPOINT_TYPE', 'ENDPOINT_ADDRESS', 'SSH_AUTH_MODE', 'SSH_KEY'
  ];
  const EXT_REGISTRY_PANEL_KEYS = ['EXTERNAL_REGISTRY_URL', 'REGISTRY_USERNAME', 'REGISTRY_UPLOAD', 'REGISTRY_SKIP_TLS_VERIFY', 'HARBOR_ADDRESS', 'HARBOR_CA'];
  const PRECHECK_SERVICE_KEYS = ['NTP_MODE', 'NTP_NODE', 'NTP_SERVERS', 'NFS_MODE', 'NFS_NODE', 'NFS_SERVER', 'NFS_PATH', 'NFS_SUBDIRS', 'NFS_CSI_ENABLED'];
  const RESUMABLE_STEPS = [
    ['access', 'access（节点接入与免密）'],
    ['prepare', 'prepare（存储/内核/工具准备）'],
    ['deps', 'deps（OS 离线依赖与扩展）'],
    ['services-init', 'services-init（NTP/NFS 初始化）'],
    ['services-verify', 'services-verify（时间与挂载验收）'],
    ['harbor-install', 'harbor-install（Harbor 安装）'],
    ['harbor-projects', 'harbor-projects（Harbor 项目初始化）'],
    ['images-import', 'images-import（离线镜像导入）'],
    ['images-verify', 'images-verify（仓库镜像校验）'],
    ['k8s-install', 'k8s-install（K8s 集群安装）'],
    ['node-images-verify', 'node-images-verify（节点 CRI 拉取验收）'],
    ['cluster-verify', 'cluster-verify（功能与网络验收）'],
    ['ledger', 'ledger（环境台账导出）']
  ];
  const logic = window.RiseWorkbenchLogic;
  const DEFAULT_HARBOR_PASSWORD = 'Harbor@123456';
  const nodeRules = {
    user: (node) => node.connection === 'ssh',
    port: (node) => node.connection === 'ssh',
    password: (node) => nodeNeedsPassword(node),
    'harbor-password': (node) => harborManaged() && !isExternalRegistryMode() && Array.isArray(node.roles) && node.roles.indexOf('registry') >= 0,
    password_env: (node) => node.connection === 'ssh' && authMode() === 'password',
    symlink_box: (node) => logic.uiStorageStrategy(node.data_mode).strategy === 'reuse',
    data_path: (node) => node.data_mode !== 'native',
    native_path_note: (node) => node.data_mode === 'native',
    device: (node) => node.data_mode === 'format' || node.data_mode === 'provision'
  };
  const state = {
    schema: null, defaults: null, suggestions: {}, config: null,
    dirty: false, generation: 0, validatedGeneration: -1, busy: false,
    credentials: {harbor: DEFAULT_HARBOR_PASSWORD, nodes: new Map()},
    showPasswords: false, workspace: 'deploy', step: 1,
    capability: null, jobs: [], job: null, poll: null,
    offset: 0, log: '', logFilter: 'all', logAutoScroll: true, logExpanded: false,
    executorLoading: false, envView: false,
    clusters: [], expandTarget: null, expandProbeBlocked: false, probedNodes: {},
    expandedNodes: new WeakSet(),
    panelOpen: {advanced: false, services: false, extensions: false, extRegistryAdvanced: false},
    resumeJobId: null,
    activePreset: 'ha',
    _autoAddedHarbor2Ip: ''
  };

  function activeRules() {
    return state.schema ? logic.schemaRules(state.schema) : {};
  }
  function defaultHarborPassword() {
    const spec = state.schema && state.schema.credentials && state.schema.credentials.harbor;
    return (spec && spec.default) || DEFAULT_HARBOR_PASSWORD;
  }
  function authMode() {
    return state.config && state.config.settings ? state.config.settings.SSH_AUTH_MODE : 'bootstrap';
  }
  function harborEnabled() {
    return Boolean(state.config && state.config.settings && ['all', 'harbor'].includes(state.config.settings.COMPONENTS));
  }
  function nodeNames() {
    return (state.config && state.config.nodes || []).map((node) => node.name).filter(Boolean);
  }
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  async function copyTextToClipboard(text) {
    const value = String(text == null ? '' : text);
    if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(value);
        return;
      } catch (e) { /* fall back to execCommand below */ }
    }
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } finally { ta.remove(); }
    if (!ok) throw new Error('浏览器禁止了剪贴板写入，请手动选中复制');
  }
  function notice(message, type) {
    const area = $('notice');
    if (!area) return;
    area.textContent = message || '';
    area.className = 'notice' + (type ? ' ' + type : '');
    area.hidden = !message;
  }
  function setBusy(value) {
    state.busy = Boolean(value);
    document.querySelectorAll('button:not([data-always-enabled])').forEach((button) => { button.disabled = value; });
    if (!value) {
      document.querySelectorAll('button:not([data-always-enabled])').forEach((button) => { button.disabled = false; });
      syncButtons();
    }
  }
  async function api(path, method, body, timeoutMs) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs || 30000);
    try {
      const headers = {};
      const options = {method: method || 'GET', headers: headers, credentials: 'omit', cache: 'no-store', signal: controller.signal};
      if (body !== undefined) {
        headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(body);
      }
      const response = await fetch(path, options);
      let data = null;
      try { data = await response.json(); } catch (_) { data = null; }
      if (!response.ok) {
        const message = data && data.error && data.error.message ? data.error.message : '请求失败（HTTP ' + response.status + '）';
        const error = new Error(message); error.status = response.status; error.code = data && data.error ? data.error.code : ''; throw error;
      }
      return data;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('请求超时，结果未确认；请刷新任务列表核对，不要重复提交。');
      throw error;
    } finally { clearTimeout(timeout); }
  }
  function optionLabel(field, value) {
    const labels = field.option_labels || {};
    return labels[String(value)] ? labels[String(value)] + '（' + value + '）' : String(value);
  }
  function optionHelp(field, value) {
    return (field.option_help || {})[String(value)] || '';
  }
  function typeValue(input, field) {
    if (field.type === 'boolean') return input.checked;
    if (field.type === 'integer') return input.value === '' ? '' : Number(input.value);
    return input.value;
  }
  function ruleVisible(rule) {
    return logic.ruleVisible(rule, state.config.settings);
  }
  function setHidden(holder, hidden) {
    holder.hidden = hidden;
    holder.querySelectorAll('input,select,textarea').forEach((control) => { control.disabled = hidden; });
  }
  function masterTopology() {
    const components = state.config && state.config.settings ? state.config.settings.COMPONENTS : 'all';
    return logic.validateMasterEtcdTopology(state.config && state.config.nodes || [], components);
  }
  function masterCount() {
    return masterTopology().masterCount;
  }
  function masterValid() {
    return masterTopology().valid;
  }
  function registryMode() {
    return state.config && state.config.settings ? state.config.settings.REGISTRY_MODE : 'harbor';
  }
  function isExternalRegistryMode(mode) {
    const m = mode === undefined ? registryMode() : mode;
    return m === 'external-registry';
  }
  function harborManaged() {
    return Boolean(state.config && state.config.settings && ['all', 'harbor'].includes(state.config.settings.COMPONENTS));
  }
  function harborRoleCount() {
    return (state.config && state.config.nodes || []).reduce((count, node) => count + (Array.isArray(node.roles) && node.roles.indexOf('registry') >= 0 ? 1 : 0), 0);
  }
  function harborRoleValid() {
    if (!harborManaged() || isExternalRegistryMode()) return true;
    if (registryMode() === 'harbor') return harborRoleCount() === 1;
    return harborRoleCount() >= 2;
  }
  function normalizeHarborRoles() {
    if (!state.config) return;
    if (!harborManaged() || isExternalRegistryMode()) {
      state.config.nodes.forEach((node) => { node.roles = (node.roles || []).filter((role) => role !== 'registry'); });
      return;
    }
    if (registryMode() === 'harbor') {
      let found = false;
      state.config.nodes.forEach((node) => {
        if (!Array.isArray(node.roles)) node.roles = [];
        if (node.roles.indexOf('registry') >= 0) {
          if (found) node.roles = node.roles.filter((role) => role !== 'registry');
          else found = true;
        }
      });
    }
  }
  function syncServiceRolesFromSettings() {
    if (!state.config || !state.config.settings || !Array.isArray(state.config.nodes)) return;
    const s = state.config.settings;
    const ntpTarget = s.NTP_MODE === 'node' ? String(s.NTP_NODE || '') : '';
    const nfsTarget = (s.COMPONENTS !== 'harbor' && s.NFS_MODE === 'new') ? String(s.NFS_NODE || '') : '';
    state.config.nodes.forEach((node) => {
      if (!Array.isArray(node.roles)) node.roles = [];
      node.roles = node.roles.filter((r) => r !== 'ntp' && r !== 'nfs');
      if (ntpTarget && node.name === ntpTarget) node.roles.push('ntp');
      if (nfsTarget && node.name === nfsTarget) node.roles.push('nfs');
    });
  }
  function syncScenarioCards() {
    if (!state.config || !state.config.settings) return;
    const s = state.config.settings;
    const comp = s.COMPONENTS || 'all';
    const reg = s.REGISTRY_MODE || 'harbor';
    const ep = s.ENDPOINT_TYPE || 'local';
    const nodes = Array.isArray(state.config.nodes) ? state.config.nodes : [];
    const activePreset = logic.detectScenarioPreset(state.config);
    state.activePreset = activePreset;
    const isCustom = activePreset === 'custom';
    document.querySelectorAll('.scenario-card[data-preset]').forEach((card) => {
      card.classList.toggle('active', card.dataset.preset === activePreset);
    });
    const grid = document.querySelector('.scenario-grid');
    if (grid) grid.classList.toggle('has-custom', isCustom);
    const customCard = $('preset-custom');
    if (customCard) {
      customCard.hidden = !isCustom;
      if (isCustom) {
        const topo = masterTopology();
        const rCount = harborRoleCount();
        const tag = $('preset-custom-tag');
        const desc = $('preset-custom-desc');
        if (tag) tag.textContent = comp + ' · ' + reg + (comp !== 'harbor' ? ' · ' + ep : '');
        if (desc) {
          const masterDesc = comp === 'harbor' ? '纯 Harbor' : ('Master ' + topo.masterCount);
          const regDesc = reg === 'external-registry' ? '外部 OCI 仓库' : ('Harbor ' + rCount);
          desc.textContent = '共 ' + nodes.length + ' 节点（' + masterDesc + ' / ' + regDesc + '）；已保留全部当前配置，点击左侧标准预设可切换模板';
        }
      }
    }
    const chip = $('step1-scope-chip');
    if (chip) {
      if (isCustom) {
        chip.textContent = '自定义配置 · ' + comp + ' + ' + reg + (comp !== 'harbor' ? ' · ' + ep : '');
        chip.className = 'status-chip custom';
      } else {
        if (comp === 'harbor') {
          chip.textContent = reg === 'ha-harbor' ? '独立高可用仓库 · harbor + ha-harbor' : '独立仓库 · harbor + 单机';
        } else {
          const scopeLabel = comp === 'k8s' ? '仅部署 K8s' : '一体化全套';
          chip.textContent = scopeLabel + ' · ' + comp + ' + ' + reg;
        }
        chip.className = 'status-chip valid';
      }
    }
  }
  function isSettingRequired(key) {
    if (!state.config || !state.config.settings) return false;
    const s = state.config.settings;
    const comp = s.COMPONENTS || 'all';
    const reg = s.REGISTRY_MODE || 'harbor';
    const anySsh = (state.config.nodes || []).some((n) => n && n.connection === 'ssh');
    if (['CLUSTER_NAME', 'COMPONENTS', 'REGISTRY_MODE', 'ARTIFACT_FILE', 'KK_VERSION', 'NTP_MODE'].includes(key)) return true;
    if (reg !== 'external-registry' && key === 'HARBOR_DOMAIN') return true;
    if (reg === 'external-registry' && key === 'EXTERNAL_REGISTRY_URL') return true;
    if (comp !== 'harbor' && ['KUBE_VERSION', 'ENDPOINT_TYPE', 'K8S_DOMAIN', 'POD_CIDR', 'SERVICE_CIDR', 'NFS_MODE'].includes(key)) return true;
    if (comp !== 'harbor' && (s.ENDPOINT_TYPE === 'kube-vip' || s.ENDPOINT_TYPE === 'external') && key === 'ENDPOINT_ADDRESS') return true;
    if (harborManaged() && reg === 'ha-harbor' && (key === 'HARBOR_VIP' || key === 'HARBOR_VRRP_ID')) return true;
    if (anySsh && key === 'SSH_AUTH_MODE') return true;
    if (anySsh && s.SSH_AUTH_MODE === 'key' && key === 'SSH_KEY') return true;
    if (s.NTP_MODE === 'node' && key === 'NTP_NODE') return true;
    if (s.NTP_MODE === 'external' && key === 'NTP_SERVERS') return true;
    if (comp !== 'harbor' && s.NFS_MODE === 'new' && (key === 'NFS_NODE' || key === 'NFS_PATH')) return true;
    if (comp !== 'harbor' && s.NFS_MODE === 'existing' && (key === 'NFS_SERVER' || key === 'NFS_PATH')) return true;
    return false;
  }
  function isNodeFieldRequired(key, node) {
    if (key === 'data_path') return !node || node.data_mode !== 'native';
    if (['name', 'address', 'internal_address', 'arch', 'os', 'roles', 'data_mode'].includes(key)) return true;
    if (node && node.connection === 'ssh' && (key === 'user' || key === 'port')) return true;
    if (node && node.data_mode === 'format' && key === 'device') return true;
    return false;
  }
  function positionHelpPopover(tip) {
    const pop = tip.querySelector('.help-tip-popover');
    if (!pop) return;
    pop.classList.remove('align-left', 'align-right', 'place-below');
    pop.style.left = '';
    pop.style.right = '';
    pop.style.transform = '';
    const rect = tip.getBoundingClientRect();
    const popW = Math.min(380, Math.max(200, pop.offsetWidth || 300));
    const popH = Math.max(60, pop.offsetHeight || 120);
    if (rect.top < popH + 20 && window.innerHeight - rect.bottom > rect.top) {
      pop.classList.add('place-below');
    }
    const desiredLeft = rect.left + rect.width / 2 - popW / 2;
    const maxLeft = Math.max(12, window.innerWidth - popW - 12);
    const clampedLeft = Math.max(12, Math.min(maxLeft, desiredLeft));
    pop.style.left = Math.round(clampedLeft - rect.left) + 'px';
    pop.style.transform = 'none';
  }
  function closeAllHelpTips(exceptTip) {
    document.querySelectorAll('.help-tip.open').forEach((tip) => {
      if (tip !== exceptTip) tip.classList.remove('open');
    });
  }
  function createHelpTip(text, helpText, optionSpec) {
    const tip = el('span', null, 'help-tip');
    const btn = el('button', '?', 'help-tip-btn');
    btn.type = 'button';
    btn.dataset.alwaysEnabled = 'true';
    btn.setAttribute('aria-label', text + ' 说明');
    const pop = el('div', null, 'help-tip-popover');
    pop.setAttribute('role', 'tooltip');
    if (helpText) pop.append(el('div', helpText, 'help-tip-summary'));
    const rawOpts = optionSpec && typeof optionSpec.options === 'function' ? optionSpec.options() : (optionSpec && Array.isArray(optionSpec.options) ? optionSpec.options : []);
    const itemRefs = [];
    if (rawOpts.length) {
      pop.classList.add('has-options');
      pop.append(el('div', '可选项说明', 'help-tip-options-title'));
      const ul = el('ul', null, 'help-tip-options');
      rawOpts.forEach((opt) => {
        const li = el('li', null, 'help-tip-opt');
        const head = el('div', null, 'help-tip-opt-head');
        head.append(el('strong', opt.label || String(opt.value)));
        const tag = el('span', '当前', 'help-tip-current-tag');
        tag.hidden = true;
        head.append(tag);
        li.append(head);
        if (opt.help) li.append(el('div', opt.help, 'help-tip-opt-desc'));
        ul.append(li);
        itemRefs.push({value: String(opt.value), li: li, tag: tag});
      });
      pop.append(ul);
    }
    const refreshCurrent = () => {
      if (!itemRefs.length || !optionSpec || typeof optionSpec.getCurrent !== 'function') return;
      const cur = String(optionSpec.getCurrent() == null ? '' : optionSpec.getCurrent());
      itemRefs.forEach((ref) => {
        const matched = ref.value === cur;
        ref.li.classList.toggle('is-current', matched);
        ref.tag.hidden = !matched;
      });
    };
    tip.addEventListener('mouseenter', () => { refreshCurrent(); positionHelpPopover(tip); });
    tip.addEventListener('focusin', () => { refreshCurrent(); positionHelpPopover(tip); });
    btn.addEventListener('click', (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const willOpen = !tip.classList.contains('open');
      closeAllHelpTips(tip);
      if (willOpen) {
        refreshCurrent();
        positionHelpPopover(tip);
        tip.classList.add('open');
      } else {
        tip.classList.remove('open');
      }
    });
    tip.append(btn, pop);
    return tip;
  }
  function hydrateStaticHelpTips() {
    const nodeFieldMap = new Map(((state.schema && state.schema.node_fields) || []).map((f) => [f.key, f]));
    document.querySelectorAll('.help-tip-placeholder[data-help]').forEach((holder) => {
      const text = holder.dataset.help || '';
      const row = holder.closest('.field-label-row');
      const label = row ? row.querySelector('label') : null;
      const title = (label && label.textContent) || '参数';
      let optionSpec = null;
      const selId = holder.dataset.selectFor || '';
      const selEl = selId ? $(selId) : null;
      if (selEl && selEl.tagName === 'SELECT') {
        const schemaKey = selId === 'expand-node-arch' ? 'arch' : (selId === 'expand-node-os' ? 'os' : (selId === 'expand-node-data-mode' ? 'data_mode' : ''));
        const schemaField = schemaKey ? nodeFieldMap.get(schemaKey) : null;
        const options = Array.from(selEl.options).map((o) => ({
          value: o.value,
          label: o.textContent || o.value,
          help: (schemaField && optionHelp(schemaField, o.value)) || ''
        }));
        if (options.length) optionSpec = {options: options, getCurrent: () => selEl.value};
      }
      if (text || optionSpec) holder.replaceWith(createHelpTip(title, text, optionSpec));
      else holder.remove();
    });
  }
  function buildFieldLabel(text, htmlFor, required, helpText, optionSpec) {
    const row = el('div', null, 'field-label-row');
    const label = el('label', text);
    if (htmlFor) label.htmlFor = htmlFor;
    row.append(label);
    if (required) {
      const star = el('span', '*', 'req-mark');
      star.setAttribute('aria-hidden', 'true');
      star.title = '当前模式下必填';
      row.append(star);
    }
    if (helpText || (optionSpec && optionSpec.options && optionSpec.options.length)) {
      row.append(createHelpTip(text, helpText, optionSpec));
    }
    return row;
  }
  function updateStickySummary() {
    const elSummary = $('step1-sticky-summary');
    if (!elSummary || !state.config || !state.config.settings) return;
    const s = state.config.settings;
    const nodes = state.config.nodes || [];
    const probedList = nodes.map((n) => state.probedNodes[n.name]).filter(Boolean);
    let probeText = '未探测';
    if (probedList.length) {
      const ok = probedList.filter((p) => p.status === 'passed').length;
      const issue = probedList.length - ok;
      probeText = issue === 0 ? ('探测 ' + ok + '/' + nodes.length + ' 通过') : ('探测异常 ' + issue + ' 项');
    }
    const topoOk = masterValid() && harborRoleValid();
    elSummary.textContent = '集群「' + (s.CLUSTER_NAME || '未命名') + '」 · 范围 ' + s.COMPONENTS + ' (' + s.REGISTRY_MODE + ') · ' + nodes.length + ' 节点 · ' + probeText + (topoOk ? ' · 角色校验就绪' : ' · 角色数量待调整');
  }
  function applyMasterRules() {
    if (!state.config || !state.config.settings) return;
    const topo = masterTopology();
    const count = topo.masterCount;
    const valid = topo.valid;
    const isHarborOnly = state.config.settings.COMPONENTS === 'harbor';
    const status = $('master-count-status');
    const error = $('master-count-error');
    if (status) {
      status.textContent = isHarborOnly
        ? 'Master/Etcd：纯 Harbor 模式免配'
        : ('Master/Etcd：' + count + '/' + topo.etcdCount + (valid ? '（奇数高可用就绪）' : '（须同机且为 1、3、5… 正奇数）'));
      status.className = 'status-chip ' + (valid ? 'valid' : 'invalid');
    }
    if (error) {
      error.hidden = valid;
      error.textContent = valid ? '' : topo.reason;
    }
    const type = state.config.settings.ENDPOINT_TYPE;
    const typeSelect = document.getElementById('setting-ENDPOINT_TYPE');
    if (!isHarborOnly && count === 1 && type === 'kube-vip') {
      state.config.settings.ENDPOINT_TYPE = 'local';
      if (typeSelect) typeSelect.value = 'local';
    } else if (!isHarborOnly && count >= 3 && type === 'local') {
      state.config.settings.ENDPOINT_TYPE = 'kube-vip';
      if (typeSelect) typeSelect.value = 'kube-vip';
    }
    const effectiveType = state.config.settings.ENDPOINT_TYPE;
    const epTypeHolder = document.querySelector('[data-setting-key="ENDPOINT_TYPE"]');
    if (epTypeHolder) setHidden(epTypeHolder, isHarborOnly);
    const vip = document.querySelector('[data-setting-key="ENDPOINT_ADDRESS"]');
    if (vip) {
      const needVip = !isHarborOnly && (effectiveType === 'kube-vip' || effectiveType === 'external');
      setHidden(vip, !needVip);
      const input = vip.querySelector('input');
      if (input) input.required = needVip;
    }
    applyHarborRules();
    syncScenarioCards();
    updateStickySummary();
    syncButtons();
  }
  function applyHarborRules() {
    const error = $('harbor-count-error');
    if (!error) return;
    const valid = harborRoleValid();
    error.hidden = valid;
    if (valid) { error.textContent = ''; return; }
    error.textContent = registryMode() === 'harbor'
      ? '单节点受管 Harbor 模式必须且只能勾选 1 个 Harbor 节点。'
      : 'HA Harbor 模式至少需要勾选 2 个 Harbor 节点。';
  }
  function renderMasterStepError() {
    const area = $('results-content');
    const topo = masterTopology();
    $('result-status').textContent = '未通过'; $('result-status').className = 'status-chip invalid';
    area.replaceChildren(el('p', topo.reason || 'Master/Etcd 节点数量必须为 1、3、5… 正奇数且同机绑定。', 'result-errors'));
    $('next-step-3').disabled = true;
  }
  function renderHarborStepError() {
    const area = $('results-content');
    $('result-status').textContent = '未通过'; $('result-status').className = 'status-chip invalid';
    area.replaceChildren(el('p', registryMode() === 'harbor' ? '单节点受管 Harbor 模式必须且只能勾选 1 个 Harbor 节点。' : 'HA Harbor 模式至少需要勾选 2 个 Harbor 节点。', 'result-errors'));
    $('next-step-3').disabled = true;
  }
  function applyVisibility() {
    if (!state.config || !state.config.settings) return;
    document.querySelectorAll('[data-show-when]').forEach((holder) => {
      let rule;
      try { rule = JSON.parse(holder.dataset.showWhen); } catch (_) { return; }
      setHidden(holder, !ruleVisible(rule));
    });
    const anySsh = state.config.nodes.some((node) => node.connection === 'ssh');
    document.querySelectorAll('[data-requires-ssh]').forEach((holder) => setHidden(holder, !anySsh));
    document.querySelectorAll('[data-setting-key="SSH_KEY"]').forEach((holder) => setHidden(holder, authMode() !== 'key'));
    document.querySelectorAll('[data-node-field]').forEach((holder) => {
      const index = Number(holder.dataset.nodeIndex);
      const node = state.config.nodes[index];
      if (!node) return;
      const key = holder.dataset.nodeField;
      setHidden(holder, !(nodeRules[key] ? nodeRules[key](node) : true));
    });
    document.querySelectorAll('tr.node-primary').forEach((row) => {
      const index = Number(row.dataset.nodeIndex);
      const node = state.config.nodes[index];
      if (!node) return;
      row.querySelectorAll('[data-node-primary-field]').forEach((cell) => {
        const key = cell.dataset.nodePrimaryField;
        setHidden(cell, !(nodeRules[key] ? nodeRules[key](node) : true));
      });
    });
    applyMasterRules();
    updateAdvancedBadge();
    syncButtons();
  }
  function updateAdvancedBadge() {
    const badge = $('advanced-badge');
    if (!badge || !state.config || !state.defaults) return;
    let changedCustom = false;
    state.schema.settings.forEach((field) => {
      if (!BASIC_KEYS.includes(field.key) && JSON.stringify(state.config.settings[field.key]) !== JSON.stringify(state.defaults.settings[field.key])) changedCustom = true;
    });
    badge.hidden = !changedCustom;
    badge.textContent = changedCustom ? '已修改自定义项' : '';
  }
  function primitive(value) {
    return typeof value === 'string' ? value : String(value === undefined || value === null ? '' : value);
  }
  function fieldControl(field, value, prefix, onChange, nodeCtx) {
    const holder = el('div', null, 'field');
    holder.dataset.settingKey = prefix === 'setting' ? field.key : '';
    const rulesMap = activeRules();
    if (prefix === 'setting' && rulesMap[field.key]) holder.dataset.showWhen = JSON.stringify(rulesMap[field.key]);
    if (prefix === 'setting' && (field.key === 'SSH_AUTH_MODE' || field.key === 'SSH_KEY')) holder.dataset.requiresSsh = 'true';
    if (prefix.indexOf('node-') === 0) {
      holder.dataset.nodeField = field.key;
      holder.dataset.nodeIndex = prefix.slice(5);
    }
    const id = prefix + '-' + field.key;
    const labelText = field.key === 'ENDPOINT_ADDRESS' ? 'API VIP / 外部入口地址（APISERVER_VIP → ENDPOINT_ADDRESS）' : (field.label || field.key);
    const required = prefix === 'setting' ? isSettingRequired(field.key) : isNodeFieldRequired(field.key, nodeCtx);
    const isEnumSelect = Array.isArray(field.enum) && field.key !== 'roles' && field.type !== 'array';
    const optionSpec = isEnumSelect ? {
      options: field.enum.map((choice) => ({
        value: String(choice),
        label: optionLabel(field, choice),
        help: optionHelp(field, choice)
      })),
      getCurrent: () => {
        const ctrl = document.getElementById(id);
        return ctrl ? ctrl.value : primitive(value);
      }
    } : null;
    holder.append(buildFieldLabel(labelText, id, required, field.help || '', optionSpec));
    let input;
    if (prefix === 'setting' && (field.key === 'NTP_NODE' || field.key === 'NFS_NODE')) {
      input = document.createElement('select'); input.id = id; input.name = field.key;
      const empty = el('option', '未指定节点'); empty.value = ''; input.append(empty);
      const names = nodeNames();
      names.forEach((name) => { const option = el('option', name); option.value = name; input.append(option); });
      if (value && names.indexOf(value) < 0) { const option = el('option', value); option.value = value; input.append(option); }
      input.value = primitive(value);
      input.addEventListener('change', () => { onChange(input.value); applyVisibility(); });
      holder.append(input);
    } else if (field.key === 'roles' || field.type === 'array') {
      holder.classList.add('roles-field');
      const options = el('div', null, 'role-options');
      const allowed = field.enum || field.items_enum || [];
      allowed.forEach((role, index) => {
        const option = el('label', null, 'role-option');
        input = document.createElement('input'); input.type = 'checkbox'; input.id = id + '-' + index;
        input.value = String(role); input.checked = Array.isArray(value) && value.indexOf(role) >= 0;
        input.addEventListener('change', () => {
          onChange(Array.from(options.querySelectorAll('input:checked')).map((box) => box.value));
          applyVisibility();
        });
        const copy = el('span', null, 'role-copy');
        copy.append(el('span', optionLabel(field, role)));
        option.append(input, copy); options.append(option);
      });
      holder.append(options);
    } else if (field.type === 'boolean') {
      const line = el('div', null, 'checkbox-field');
      input = document.createElement('input'); input.type = 'checkbox'; input.id = id; input.checked = value === true;
      const boxLabel = el('label', input.checked ? '启用' : '关闭'); boxLabel.htmlFor = id;
      input.addEventListener('change', () => {
        boxLabel.textContent = input.checked ? '启用' : '关闭';
        onChange(input.checked); applyVisibility();
      });
      line.append(input, boxLabel); holder.append(line);
    } else {
      if (Array.isArray(field.enum)) {
        input = document.createElement('select');
        field.enum.forEach((choice) => {
          const option = el('option', optionLabel(field, choice)); option.value = String(choice); option.title = optionHelp(field, choice); input.append(option);
        });
      } else {
        input = document.createElement('input'); input.type = field.type === 'integer' ? 'number' : 'text';
        input.autocomplete = 'off'; input.spellcheck = false;
        if (field.type === 'integer') input.step = '1';
        if (field.minimum !== undefined) input.min = String(field.minimum);
        if (field.maximum !== undefined) input.max = String(field.maximum);
        if (field.max_length) input.maxLength = field.max_length;
      }
      input.id = id; input.name = field.key; input.value = primitive(value);
      holder.append(input);
      if (Array.isArray(field.enum)) {
        input.addEventListener('change', () => { onChange(input.value); applyVisibility(); });
      } else {
        input.addEventListener('input', () => { onChange(typeValue(input, field)); applyVisibility(); });
      }
    }
    return holder;
  }
  function authControl() {
    const holder = el('div', null, 'field');
    holder.dataset.settingKey = 'SSH_AUTH_MODE';
    holder.dataset.requiresSsh = 'true';
    const map = new Map((state.schema && state.schema.settings || []).map((f) => [f.key, f]));
    const sshField = map.get('SSH_AUTH_MODE') || {};
    const sshOptionSpec = {
      options: [
        {value: 'bootstrap', label: '自动生成并分发 SSH 密钥免密 (bootstrap，默认)', help: optionHelp(sshField, 'bootstrap')},
        {value: 'key', label: '使用已有 SSH 密钥免密 (key)', help: optionHelp(sshField, 'key')},
        {value: 'password', label: '密码认证 (password)', help: optionHelp(sshField, 'password')}
      ],
      getCurrent: () => authMode()
    };
    holder.append(buildFieldLabel('SSH 认证方式', 'setting-SSH_AUTH_MODE', isSettingRequired('SSH_AUTH_MODE'), sshField.help || '', sshOptionSpec));
    const select = document.createElement('select'); select.id = 'setting-SSH_AUTH_MODE'; select.name = 'SSH_AUTH_MODE';
    [
      ['bootstrap', '自动生成并分发 SSH 密钥免密 (bootstrap，默认)'],
      ['key', '使用已有 SSH 密钥免密 (key)'],
      ['password', '密码认证 (password)']
    ].forEach((pair) => { const option = el('option', pair[1]); option.value = pair[0]; select.append(option); });
    const sync = () => {
      const mode = authMode();
      select.value = (mode === 'key' || mode === 'password') ? mode : 'bootstrap';
    };
    select.addEventListener('change', () => {
      state.config.settings.SSH_AUTH_MODE = select.value;
      changed(); sync(); renderNodes(); applyVisibility();
    });
    sync();
    holder.append(select);
    return holder;
  }
  function renderExternalRegistryPreview(previewHost) {
    if (!previewHost || !state.config) return;
    previewHost.replaceChildren();
    const s = state.config.settings || {};
    const info = logic.buildExternalRegistryPreview(s);
    previewHost.className = 'ext-registry-preview' + ((!info.valid && !info.parsed.empty) ? ' has-error' : '');
    if (!info.valid) {
      previewHost.append(el('strong', info.parsed.empty ? '传输后镜像路径示例：填写外部仓库地址后实时预览' : ('地址格式有误：' + info.parsed.error)));
      previewHost.append(el('p', '支持 harbor.123.com/rise 或 192.168.10.200:5000/k8s（默认 https://，显式 http:// 走明文 HTTP）。若不填写账号和密码则按匿名方式校验。', 'ext-registry-note'));
      return;
    }
    const tlsLabels = {
      'plain-http': 'HTTP 明文（不走 TLS）',
      'system-ca': 'HTTPS 系统信任 CA',
      'custom-ca': 'HTTPS 自定义公开 CA',
      'skip-verify': 'HTTPS 跳过证书校验（不推荐）',
      'conflict': 'TLS 配置冲突'
    };
    const meta = el('div', null, 'ext-registry-meta');
    meta.append(
      el('strong', '传输后镜像路径示例'),
      el('span', '协议/访问前缀：'),
      el('code', info.parsed.scheme + '://' + info.parsed.ref),
      el('span', 'TLS：' + (tlsLabels[info.tlsMode] || info.tlsMode)),
      el('span', '导入离线镜像：' + (info.upload ? '开启' : '跳过推送（仅校验/拉取）')),
      el('span', '认证：' + (info.hasUser ? ('账号 ' + s.REGISTRY_USERNAME) : '匿名访问'))
    );
    previewHost.append(meta);
    const list = el('ul', null, 'ext-registry-examples');
    info.examples.forEach((ref) => {
      const li = document.createElement('li');
      li.append(el('code', ref));
      list.append(li);
    });
    previewHost.append(list);
    if (info.parsed.project_prefix) {
      previewHost.append(el('p', '提示：当前含项目/命名空间前缀 /' + info.parsed.project_prefix + '，请预先在目标仓库创建对应项目并确认具备推送与拉取权限（如使用非 Harbor 仓库请提前建立命名空间）。', 'ext-registry-note'));
    } else {
      previewHost.append(el('p', '提示：未指定子项目前缀，系统镜像将按原始子路径直接推送至仓库根目录；若对接外部 Harbor 且开启自动上传，请预先创建以下 7 个项目：calico、coredns、dns、openebs、tigera、kubernetes、library（否则导入镜像会报 401/404）。', 'ext-registry-note'));
    }
    if (!info.hasUser) {
      previewHost.append(el('p', '认证提示：当前为匿名访问（账号/密码留空），仅适用于免密或公开只读仓库；若目标项目为私有（或启用自动上传镜像），请补填仓库账号与仅内存密码。', 'ext-registry-note'));
    }
    info.warnings.forEach((w) => previewHost.append(el('p', w, 'ext-registry-warn')));
  }
  function externalRegistryPanel(map, previewRef) {
    const panel = el('div', null, 'ext-registry-panel');
    panel.id = 'external-registry-panel';
    const head = el('div', null, 'ext-registry-head');
    head.append(
      el('strong', '外部通用 OCI 仓库（非 Harbor）极简配置'),
      el('span', '只需填写地址与可选账号/仅内存密码；自动拆分域名、端口与项目前缀', 'small-label')
    );
    panel.append(head);

    const coreGrid = el('div', null, 'ext-registry-core-grid');
    const previewBox = el('div', null, 'ext-registry-preview');
    previewBox.id = 'ext-registry-preview-box';
    previewRef.box = previewBox;
    const syncPreview = () => renderExternalRegistryPreview(previewBox);

    const urlField = map.get('EXTERNAL_REGISTRY_URL');
    if (urlField) {
      const ctrl = fieldControl(urlField, state.config.settings.EXTERNAL_REGISTRY_URL, 'setting', (value) => {
        state.config.settings.EXTERNAL_REGISTRY_URL = value; changed(); syncPreview();
      });
      const inputEl = ctrl.querySelector('input');
      if (inputEl) inputEl.placeholder = 'harbor.123.com/rise 或 192.168.10.200:5000/k8s';
      coreGrid.append(ctrl);
    }

    let pwLabelStar = null;
    let pwInputEl = null;
    const syncPwRequiredMark = () => {
      const hasUser = Boolean(String(state.config.settings.REGISTRY_USERNAME || '').trim());
      if (pwLabelStar) pwLabelStar.hidden = !hasUser;
      if (pwInputEl) {
        pwInputEl.placeholder = hasUser ? '必填，支持任意长度与符号（仅内存）' : '匿名访问时请留空';
      }
    };

    const userField = map.get('REGISTRY_USERNAME');
    if (userField) {
      const ctrl = fieldControl(userField, state.config.settings.REGISTRY_USERNAME, 'setting', (value) => {
        state.config.settings.REGISTRY_USERNAME = value; changed(); syncPwRequiredMark(); syncPreview();
      });
      const inputEl = ctrl.querySelector('input');
      if (inputEl) inputEl.placeholder = '可留空（匿名访问/免密推送）';
      coreGrid.append(ctrl);
    }

    const pwHolder = el('div', null, 'field');
    const pwLabelRow = el('div', null, 'field-label-row');
    const pwLabel = document.createElement('label');
    pwLabel.htmlFor = 'setting-EXT_REGISTRY_PASSWORD';
    pwLabel.textContent = '仓库密码（仅内存）';
    pwLabelStar = el('span', '*', 'req-mark');
    pwLabelStar.setAttribute('aria-hidden', 'true');
    pwLabelRow.append(pwLabel, pwLabelStar, createHelpTip('外部仓库密码', '仅保存在当前浏览器内存，不会写入 .env、草稿或控制台日志；支持短密码与特殊字符，匿名时请留空。'));
    const pwWrap = el('div', null, 'ext-pw-input-wrap');
    pwInputEl = document.createElement('input');
    pwInputEl.id = 'setting-EXT_REGISTRY_PASSWORD';
    pwInputEl.type = state.showPasswords ? 'text' : 'password';
    pwInputEl.autocomplete = 'new-password';
    pwInputEl.spellcheck = false;
    pwInputEl.value = state.credentials.harbor || '';
    pwInputEl.addEventListener('input', () => {
      state.credentials.harbor = pwInputEl.value;
    });
    const pwToggle = el('button', state.showPasswords ? '隐藏' : '显示', 'button quiet compact');
    pwToggle.type = 'button';
    pwToggle.id = 'toggle-ext-registry-password';
    pwToggle.addEventListener('click', () => {
      state.showPasswords = !state.showPasswords;
      pwInputEl.type = state.showPasswords ? 'text' : 'password';
      pwToggle.textContent = state.showPasswords ? '隐藏' : '显示';
      renderCredentials();
    });
    pwWrap.append(pwInputEl, pwToggle);
    pwHolder.append(pwLabelRow, pwWrap);
    coreGrid.append(pwHolder);
    syncPwRequiredMark();

    panel.append(coreGrid, previewBox);

    const advDetails = el('details', null, 'ext-registry-advanced');
    advDetails.open = Boolean(state.panelOpen.extRegistryAdvanced || !state.config.settings.REGISTRY_UPLOAD || state.config.settings.REGISTRY_SKIP_TLS_VERIFY || state.config.settings.HARBOR_CA || state.config.settings.HARBOR_ADDRESS);
    advDetails.addEventListener('toggle', () => { state.panelOpen.extRegistryAdvanced = advDetails.open; });
    const advSum = document.createElement('summary');
    advSum.append(el('span', '外部仓库高级参数（镜像导入开关 / 跳过 TLS 校验 / 自定义 CA / 静态 IP 解析）'), el('span', '默认推荐收起', 'small-label'));
    const advGrid = el('div', null, 'field-grid');
    ['REGISTRY_UPLOAD', 'REGISTRY_SKIP_TLS_VERIFY', 'HARBOR_CA', 'HARBOR_ADDRESS'].forEach((advKey) => {
      const f = map.get(advKey);
      if (!f) return;
      advGrid.append(fieldControl(f, state.config.settings[advKey], 'setting', (value) => {
        state.config.settings[advKey] = value; changed(); syncPreview();
      }));
    });
    advDetails.append(advSum, advGrid);
    panel.append(advDetails);
    syncPreview();
    return panel;
  }
  function basicFields() {
    if (!state.schema || !state.config) return;
    const area = $('basic-settings'); area.replaceChildren();
    const map = new Map(state.schema.settings.map((field) => [field.key, field]));
    const isExtReg = registryMode() === 'external-registry';
    const previewRef = {box: null};
    const grid = el('div', null, 'field-grid');
    BASIC_KEYS.forEach((key) => {
      if (EXT_REGISTRY_PANEL_KEYS.includes(key)) return;
      const field = map.get(key);
      if (!field) return;
      if (key === 'SSH_AUTH_MODE') { grid.append(authControl()); return; }
      grid.append(fieldControl(field, state.config.settings[key], 'setting', (value) => {
        state.config.settings[key] = value; changed();
        if (key === 'KUBE_VERSION' && previewRef.box) renderExternalRegistryPreview(previewRef.box);
        if (key === 'COMPONENTS') {
          const prevMode = state.config.settings.REGISTRY_MODE;
          if (value === 'harbor') {
            if (isExternalRegistryMode(prevMode)) state.config.settings.REGISTRY_MODE = 'harbor';
            state.config.settings.NFS_MODE = 'none';
            state.config.nodes.forEach((n) => {
              n.roles = (n.roles || []).filter((r) => ['control_plane', 'etcd', 'worker'].indexOf(r) < 0);
              if (n.roles.indexOf('registry') < 0) n.roles.push('registry');
            });
          } else if (value === 'k8s') {
            if (!isExternalRegistryMode(prevMode)) state.config.settings.REGISTRY_MODE = 'external-registry';
            state.config.nodes.forEach((n) => { n.roles = (n.roles || []).filter((r) => r !== 'registry'); });
          } else if (isExternalRegistryMode(prevMode)) {
            state.config.settings.REGISTRY_MODE = 'harbor';
          }
          if (state.config.settings.REGISTRY_MODE === 'external-registry' && state.credentials.harbor === defaultHarborPassword()) {
            state.credentials.harbor = '';
          } else if (prevMode === 'external-registry' && state.config.settings.REGISTRY_MODE !== 'external-registry' && !state.credentials.harbor) {
            state.credentials.harbor = defaultHarborPassword();
          }
          state._lastRegistryMode = state.config.settings.REGISTRY_MODE;
          normalizeHarborRoles(); syncServiceRolesFromSettings(); renderSettings(); renderNodes(); renderCredentials();
          return;
        }
        if (key === 'ENDPOINT_TYPE') applyMasterRules();
        if (key === 'REGISTRY_MODE') {
          const prevExt = state._lastRegistryMode;
          if (value === 'external-registry') {
            if (state.config.settings.COMPONENTS !== 'k8s') state.config.settings.COMPONENTS = 'k8s';
            if (prevExt !== 'external-registry' && state.credentials.harbor === defaultHarborPassword()) {
              state.credentials.harbor = '';
            }
          } else {
            if (state.config.settings.COMPONENTS === 'k8s') state.config.settings.COMPONENTS = 'all';
            if (prevExt === 'external-registry' && !state.credentials.harbor) {
              state.credentials.harbor = defaultHarborPassword();
            }
          }
          state._lastRegistryMode = value;
          let regSyncMsg = '';
          if (state.config.settings.COMPONENTS === 'harbor') {
            if (value === 'ha-harbor') {
              state.config.nodes.forEach((n) => {
                if (!Array.isArray(n.roles)) n.roles = [];
                if (n.roles.indexOf('registry') < 0) n.roles.push('registry');
              });
              if (state.config.nodes.length < 2 && state.defaults && state.defaults.nodes && state.defaults.nodes[0]) {
                const first = state.config.nodes[0] || {};
                const nextIp = (typeof first.address === 'string' && /^(?:\d{1,3}\.){3}\d{1,3}$/.test(first.address))
                  ? logic.nextIPv4(first.address) : '';
                const n2 = clone(state.defaults.nodes[0]);
                n2.name = 'harbor2';
                n2.address = nextIp || '192.0.2.32';
                n2.internal_address = nextIp || '192.0.2.32';
                n2.connection = 'ssh';
                n2.roles = ['registry'];
                n2.data_mode = first.data_mode || 'existing';
                n2.data_path = first.data_path || '/data';
                n2.password_env = '';
                n2.device = '';
                state.config.nodes.push(n2);
                state._autoAddedHarbor2Ip = n2.address;
              }
              if (!state.config.settings.HARBOR_VIP) state.config.settings.HARBOR_VIP = '192.0.2.111';
              if (!state.config.settings.HARBOR_VRRP_ID) state.config.settings.HARBOR_VRRP_ID = 31;
              regSyncMsg = '已切换为高可用 HA Harbor：已联动双节点拓扑与 VIP 配置，请核对第 2 台节点 IP 与 HARBOR_VIP。';
            } else if (value === 'harbor') {
              state.config.settings.HARBOR_VIP = '';
              if (state.config.nodes.length === 2) {
                const second = state.config.nodes[1] || {};
                const untouched = second.name === 'harbor2'
                  && (second.address === state._autoAddedHarbor2Ip || second.address === '192.0.2.32')
                  && !(state.probedNodes && state.probedNodes[second.name]);
                if (untouched) {
                  state.config.nodes.splice(1, 1);
                  state._autoAddedHarbor2Ip = '';
                  regSyncMsg = '已切换为单机 Harbor：已收回默认第 2 节点并隐藏 VIP。';
                } else {
                  regSyncMsg = '已切换为单机 Harbor：单机模式仅支持 1 台 registry 节点，请按需在 1B 调整节点列表。';
                }
              }
            }
          } else if (value === 'ha-harbor') {
            state.config.nodes.forEach((n) => {
              if (state.config.settings.COMPONENTS === 'harbor' && (n.roles || []).indexOf('registry') < 0) n.roles.push('registry');
            });
          }
          normalizeHarborRoles(); syncServiceRolesFromSettings(); renderSettings(); renderNodes(); renderCredentials();
          if (regSyncMsg) notice(regSyncMsg, 'success');
          return;
        }
        if (key === 'SSH_AUTH_MODE') renderNodes();
      }));
    });
    area.append(grid);
    if (isExtReg) {
      area.append(externalRegistryPanel(map, previewRef));
    }
    if (state.config.settings.COMPONENTS !== 'harbor') {
      const fixed = el('div', null, 'fixed-field');
      fixed.append(el('span', '网络插件'), el('strong', 'Calico（当前交付固定，支持 KubeKey 极简零追加配置部署）'));
      fixed.append(el('p', '其余与安全/网络段相关的高级参数折叠于下方 1C「KubeKey 高级与安全参数」。', 'field-help'));
      area.append(fixed);
    }
  }
  function precheckServiceFields() {
    if (!state.schema || !state.config) return;
    const host = $('precheck-services-settings');
    if (!host) return;
    host.replaceChildren();
    const map = new Map(state.schema.settings.map((field) => [field.key, field]));
    const details = el('details', null, 'config-group advanced-settings');
    details.open = Boolean(state.panelOpen.services);
    details.addEventListener('toggle', () => { state.panelOpen.services = details.open; });
    const summary = document.createElement('summary');
    summary.append(el('span', '前置基础设施服务（NTP 时间同步与 NFS 共享存储）'), el('span', '可选 · 续跑可调', 'group-count'));
    const body = el('div', null, 'advanced-groups');
    const grid = el('div', null, 'field-grid');
    PRECHECK_SERVICE_KEYS.forEach((key) => {
      const field = map.get(key);
      if (!field) return;
      grid.append(fieldControl(field, state.config.settings[key], 'setting', (value) => {
        state.config.settings[key] = value; changed();
        if (key === 'NTP_MODE' || key === 'NTP_NODE' || key === 'NFS_MODE' || key === 'NFS_NODE') {
          syncServiceRolesFromSettings();
          renderNodes();
        }
        if (['NFS_MODE', 'NFS_PATH', 'NFS_SUBDIRS', 'NFS_CSI_ENABLED'].indexOf(key) >= 0) {
          refreshStoragePreviews();
        }
      }));
    });
    body.append(grid);
    details.append(summary, body);
    host.append(details);
  }
  function extensionsPanel() {
    if (!state.schema || !state.config) return;
    const host = $('extensions-panel');
    if (!host) return;
    host.replaceChildren();
    const extensions = Array.isArray(state.schema.extensions) ? state.schema.extensions : [];
    const selectedRaw = String(state.config.settings.PRE_DEPLOY_EXTENSIONS || '').split(',').map((s) => s.trim()).filter(Boolean);
    const selected = new Set(selectedRaw);
    const details = el('details', null, 'config-group advanced-settings');
    details.open = Boolean(state.panelOpen.extensions || selected.size > 0);
    details.addEventListener('toggle', () => { state.panelOpen.extensions = details.open; });
    const summary = document.createElement('summary');
    summary.append(
      el('span', '可插拔前置扩展模块（GPU / 硬件检查 / 自定义插件入口）'),
      el('span', selected.size ? ('已启用 ' + selected.size + ' 项') : ('已发现 ' + extensions.length + ' 项'), 'group-count')
    );
    const body = el('div', null, 'extensions-grid');
    if (!extensions.length) {
      body.append(el('p', '当前 extensions/ 目录尚未注册外部插件；后续新增 GPU 驱动或运行时组件可按 plugin.json 规范直接挂入，无需修改 KubeKey 主流程。', 'empty-state'));
    } else {
      extensions.forEach((ext) => {
        const card = el('div', null, 'extension-card');
        const head = el('div', null, 'extension-card-head');
        const toggleLabel = el('label', null, 'checkbox-field');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.id = 'ext-toggle-' + ext.id;
        box.checked = selected.has(ext.id);
        box.addEventListener('change', () => {
          if (box.checked) selected.add(ext.id);
          else selected.delete(ext.id);
          state.config.settings.PRE_DEPLOY_EXTENSIONS = Array.from(selected).join(',');
          changed();
          updateAdvancedBadge();
          extensionsPanel();
        });
        toggleLabel.append(box, el('strong', ext.name + ' (' + ext.id + ')'));
        head.append(toggleLabel, el('span', (ext.read_only ? '只读 · ' : '') + ext.phase, 'extension-tag'));
        card.append(head);
        card.append(el('p', ext.description || '', 'extension-meta'));
        const tags = el('div', null, 'extension-tags');
        tags.append(el('span', 'v' + ext.version, 'extension-tag'), el('span', '阶段：' + ext.stage_after + ' 后', 'extension-tag'));
        (ext.tags || []).forEach((t) => tags.append(el('span', t, 'extension-tag')));
        card.append(tags);
        body.append(card);
      });
    }
    details.append(summary, body);
    host.append(details);
  }
  function advancedFields() {
    if (!state.schema || !state.config) return;
    const host = $('advanced-settings'); host.replaceChildren();
    const details = el('details', null, 'config-group advanced-settings');
    details.open = Boolean(state.panelOpen.advanced);
    details.addEventListener('toggle', () => { state.panelOpen.advanced = details.open; });
    const summary = document.createElement('summary');
    summary.append(el('span', 'KubeKey 高级与安全参数'), el('span', '默认极简无需展开', 'group-count'));
    const badge = el('span', '', 'status-chip advanced-badge'); badge.id = 'advanced-badge'; badge.hidden = true;
    summary.append(badge);
    const body = el('div', null, 'advanced-groups');
    const baselineFields = [];
    state.schema.groups.forEach((group) => {
      const fields = state.schema.settings.filter((field) => (
        field.group === group.id
        && BASIC_KEYS.indexOf(field.key) < 0
        && PRECHECK_SERVICE_KEYS.indexOf(field.key) < 0
        && field.key !== 'ARTIFACT_SHA256'
        && field.key !== 'PRE_DEPLOY_EXTENSIONS'
      ));
      if (!fields.length) return;
      const editableFields = [];
      fields.forEach((field) => {
        if (Array.isArray(field.enum) && field.enum.length === 1) baselineFields.push(field);
        else editableFields.push(field);
      });
      if (!editableFields.length) return;
      const block = el('section', null, 'advanced-block');
      const blockHead = el('div', null, 'advanced-block-head');
      blockHead.append(el('h4', group.label || group.id));
      if (group.description) blockHead.append(el('span', group.description, 'advanced-block-desc'));
      block.append(blockHead);
      const grid = el('div', null, 'field-grid');
      editableFields.forEach((field) => grid.append(fieldControl(field, state.config.settings[field.key], 'setting', (value) => {
        state.config.settings[field.key] = value; changed();
        if (field.key === 'SSH_AUTH_MODE') renderNodes();
        if (['LOCAL_STORAGE', 'LOCAL_PATH', 'NFS_MODE', 'NFS_PATH', 'NFS_SUBDIRS', 'NFS_CSI_ENABLED', 'HARBOR_SOURCE_DIR'].indexOf(field.key) >= 0) {
          refreshStoragePreviews();
        }
      })));
      block.append(grid); body.append(block);
    });
    if (baselineFields.length) {
      const strip = el('div', null, 'baseline-chips');
      strip.append(el('span', '交付固定基线：', 'small-label'));
      baselineFields.forEach((field) => {
        const val = primitive(state.config.settings[field.key] || field.default || field.enum[0]);
        const chip = el('span', null, 'baseline-chip');
        chip.dataset.settingKey = field.key;
        chip.append(el('span', (field.label || field.key) + '：'), el('code', optionLabel(field, val)));
        if (field.help) chip.append(createHelpTip(field.label || field.key, field.help));
        strip.append(chip);
      });
      body.append(strip);
    }
    details.append(summary, body); host.append(details);
  }
  function renderSettings() {
    basicFields(); precheckServiceFields(); extensionsPanel(); advancedFields(); applyVisibility();
  }
  async function setConfigView(showEnv) {
    state.envView = Boolean(showEnv);
    $('config-form-view').hidden = state.envView;
    $('env-preview').hidden = !state.envView;
    $('view-form').classList.toggle('active', !state.envView);
    $('view-env').classList.toggle('active', state.envView);
    $('view-form').setAttribute('aria-pressed', String(!state.envView));
    $('view-env').setAttribute('aria-pressed', String(state.envView));
    if (!state.envView) { $('env-preview-status').textContent = ''; return; }
    $('env-preview-status').textContent = '正在生成…';
    try {
      const response = await api('/api/export', 'POST', {config: pruneConfig()});
      $('env-preview').textContent = response.text || '';
      $('env-preview-status').textContent = '已由服务端生成；不包含密码。';
    } catch (error) {
      $('env-preview').textContent = '';
      $('env-preview-status').textContent = '生成失败：' + error.message;
    }
  }
  function nodeIsNonRootSsh(node) {
    return Boolean(node && node.connection === 'ssh' && node.user && node.user !== 'root');
  }
  function nodeNeedsPassword(node) {
    return Boolean(node && node.connection === 'ssh' && (authMode() === 'password' || authMode() === 'bootstrap' || nodeIsNonRootSsh(node)));
  }
  function nodePasswordRequired(node) {
    return Boolean(node && node.connection === 'ssh' && authMode() === 'password');
  }
  function collectCredentials() {
    const values = {};
    const mode = registryMode();
    if (mode === 'external-registry') {
      const hasUser = Boolean(String((state.config && state.config.settings && state.config.settings.REGISTRY_USERNAME) || '').trim());
      const extPw = state.credentials.harbor || '';
      if (hasUser || extPw) values.harbor = extPw;
    } else if (harborManaged() && harborRoleCount() > 0) {
      values.harbor = state.credentials.harbor || defaultHarborPassword();
    }
    state.config.nodes.forEach((node) => {
      if (!nodeNeedsPassword(node) || !node.name) return;
      const value = state.credentials.nodes.get(node) || '';
      if (value) values['node:' + node.name] = value;
    });
    return values;
  }
  function renderCredentials() {
    const button = $('toggle-password-visibility');
    if (!button) return;
    button.textContent = state.showPasswords ? '隐藏密码' : '显示密码';
    button.setAttribute('aria-pressed', String(state.showPasswords));
  }
  function harborPasswordControl(node) {
    if (!harborManaged() || isExternalRegistryMode()) return null;
    if (!Array.isArray(node.roles) || node.roles.indexOf('registry') < 0) return null;
    const input = document.createElement('input');
    input.type = state.showPasswords ? 'text' : 'password';
    input.className = 'matrix-harbor-password';
    input.autocomplete = 'new-password'; input.spellcheck = false;
    input.required = false; input.placeholder = '默认 ' + defaultHarborPassword() + '，可修改';
    input.value = state.credentials.harbor || '';
    input.addEventListener('input', () => {
      state.credentials.harbor = input.value;
      document.querySelectorAll('.matrix-harbor-password').forEach((item) => {
        if (item !== input) item.value = input.value;
      });
    });
    return input;
  }
  function matrixInput(node, key, index, type, placeholder) {
    const input = document.createElement('input');
    input.type = type || 'text'; input.value = primitive(node[key]); input.autocomplete = 'off'; input.spellcheck = false;
    input.placeholder = placeholder || ''; input.dataset.nodePrimaryFieldInput = key;
    input.addEventListener('input', () => {
      const oldVal = node[key];
      const newVal = type === 'number' ? (input.value === '' ? '' : Number(input.value)) : input.value;
      node[key] = newVal;
      if (key === 'address' && (!node.internal_address || node.internal_address === oldVal)) {
        node.internal_address = newVal;
        const internalEl = $('node-' + index + '-internal_address');
        if (internalEl) internalEl.value = primitive(newVal);
      }
      if (key === 'name') {
        if (state.config.settings.NTP_NODE === oldVal) state.config.settings.NTP_NODE = newVal;
        if (state.config.settings.NFS_NODE === oldVal) state.config.settings.NFS_NODE = newVal;
        refreshNodeSelects();
      }
      changed(); applyVisibility();
    });
    return input;
  }
  function matrixCell(content, field, className) {
    const cell = el('td', null, className || '');
    if (field) cell.dataset.nodePrimaryField = field;
    if (content) cell.append(content);
    return cell;
  }
  function roleLabels() {
    return {control_plane: 'Master', worker: 'Worker', etcd: 'Etcd(同机)', registry: 'Harbor', nfs: 'NFS', ntp: 'NTP'};
  }
  function roleControl(node) {
    const holder = el('div', null, 'role-options');
    const labels = roleLabels();
    const available = ['control_plane', 'worker', 'etcd', 'registry', 'nfs', 'ntp'];
    const isHarborOnly = state.config && state.config.settings && state.config.settings.COMPONENTS === 'harbor';
    const harborDisabled = !harborManaged() || isExternalRegistryMode();
    const harborSingular = harborManaged() && registryMode() === 'harbor';
    available.forEach((role) => {
      const label = el('label', null, 'role-option');
      const box = document.createElement('input');
      box.type = role === 'registry' && harborSingular ? 'radio' : 'checkbox';
      if (box.type === 'radio') box.name = 'harbor-registry';
      box.value = role;
      box.checked = Array.isArray(node.roles) && node.roles.indexOf(role) >= 0;
      if (isHarborOnly && ['control_plane', 'worker', 'etcd', 'nfs'].indexOf(role) >= 0) {
        label.hidden = true; box.disabled = true;
      }
      if (role === 'registry' && harborDisabled) {
        label.hidden = true; box.disabled = true; box.checked = false;
      }
      box.addEventListener('change', () => {
        if (role === 'registry') {
          if (harborSingular) {
            state.config.nodes.forEach((item) => { item.roles = (item.roles || []).filter((value) => value !== 'registry'); });
            node.roles = (node.roles || []).concat('registry');
          } else {
            node.roles = Array.from(holder.querySelectorAll('input:checked')).map((item) => item.value);
          }
          changed(); renderNodes(); return;
        }
        if (role === 'control_plane' || role === 'etcd') {
          node.roles = logic.syncMasterEtcdRoles(node.roles, role, box.checked);
          changed(); renderNodes(); return;
        }
        if (role === 'ntp') {
          if (box.checked) {
            state.config.settings.NTP_MODE = 'node';
            state.config.settings.NTP_NODE = node.name;
          } else if (state.config.settings.NTP_NODE === node.name) {
            state.config.settings.NTP_NODE = '';
          }
          syncServiceRolesFromSettings();
          changed(); precheckServiceFields(); renderNodes(); return;
        }
        if (role === 'nfs') {
          if (box.checked) {
            state.config.settings.NFS_MODE = 'new';
            state.config.settings.NFS_NODE = node.name;
          } else if (state.config.settings.NFS_NODE === node.name) {
            state.config.settings.NFS_NODE = '';
            state.config.settings.NFS_MODE = 'none';
          }
          syncServiceRolesFromSettings();
          changed(); precheckServiceFields(); renderNodes(); return;
        }
        node.roles = Array.from(holder.querySelectorAll('input:checked')).map((item) => item.value);
        changed(); applyMasterRules(); applyHarborRules(); refreshStoragePreviews(); syncButtons();
      });
      label.append(box, el('span', labels[role] || role)); holder.append(label);
    });
    return holder;
  }
  function nodePasswordControl(node) {
    if (!nodeNeedsPassword(node)) return el('span', 'local / key 免填', 'matrix-note');
    const input = document.createElement('input'); input.type = state.showPasswords ? 'text' : 'password';
    input.autocomplete = 'new-password'; input.spellcheck = false;
    if (nodePasswordRequired(node)) {
      input.placeholder = nodeIsNonRootSsh(node) ? '必填 SSH/sudo 密码' : '必填 SSH 密码';
    } else if (authMode() === 'key') {
      input.placeholder = '普通用户 sudo 提权密码（已免密可留空）';
    } else {
      input.placeholder = nodeIsNonRootSsh(node) ? '免密分发 / sudo 提权密码（均免密可留空）' : '新机免密分发可填，已免密留空';
    }
    input.value = state.credentials.nodes.get(node) || '';
    input.addEventListener('input', () => state.credentials.nodes.set(node, input.value));
    return input;
  }
  function storagePreview(node, index) {
    const box = el('div', null, 'derived-links');
    if (index !== undefined) box.dataset.storagePreviewIndex = String(index);
    const settings = state.config.settings;
    const links = logic.storageLinks(node.data_path, node.data_mode, {
      roles: node.roles,
      harborSourceDir: settings.HARBOR_SOURCE_DIR || '/var/lib/harbor/data',
      localStorage: settings.LOCAL_STORAGE === true,
      localPath: settings.LOCAL_PATH,
      nfsMode: settings.NFS_MODE,
      nfsPath: settings.NFS_PATH,
      nfsNode: settings.NFS_NODE,
      nodeName: node.name
    });
    const nfsExtra = () => {
      if (!settings.NFS_MODE || settings.NFS_MODE === 'none') return '';
      const subdirs = settings.NFS_MODE !== 'none' && settings.NFS_SUBDIRS
        ? ('；默认子目录(0777)：' + String(settings.NFS_SUBDIRS).split(',').map((s) => s.trim().replace(/^\/+/, '')).filter(Boolean).map((s) => '/' + s).join(', '))
        : '';
      const csi = '；K8s NFS CSI：' + (settings.NFS_CSI_ENABLED === true ? '启用 (nfs-client)' : '关闭');
      return 'NFS(' + settings.NFS_MODE + ')' + subdirs + csi;
    };
    if (!links.length) {
      box.append(el('span', 'native：使用系统原生 /var/lib，不创建组件软链接；数据根目录只作声明/台账。etcd 始终使用系统盘 /var/lib/etcd。启用本地存储/NFS 时仍会创建 LOCAL_PATH/NFS_PATH（默认 /data/local-pv、/data/share/nfs-data）。', 'native-storage-note'));
      const extra = nfsExtra();
      if (extra) box.append(el('span', extra, 'native-storage-note'));
      return box;
    }
    links.forEach((link) => {
      box.append(el('span', link.name + ' → ' + link.source), el('span', '⇒ ' + link.target, 'arrow'));
    });
    box.append(el('span', 'etcd → /var/lib/etcd（系统盘，不迁移）', 'native-storage-note'));
    const extra = nfsExtra();
    if (extra) box.append(el('span', extra, 'native-storage-note'));
    return box;
  }
  function refreshStoragePreviews() {
    if (!state.config || !state.config.nodes) return;
    document.querySelectorAll('[data-storage-preview-index]').forEach((previewEl) => {
      const idx = Number(previewEl.dataset.storagePreviewIndex);
      const node = state.config.nodes[idx];
      if (node) previewEl.replaceWith(storagePreview(node, idx));
    });
  }
  function nodeStatusCellContent(node, onOpenDetail) {
    const stack = el('div', null, 'node-status-stack');
    const modeLabel = node.data_mode === 'provision' ? ('新盘格式化 ' + (node.data_path || '/data'))
      : (node.data_mode === 'existing' ? ('挂载盘 ' + (node.data_path || '/data')) : '系统根盘 native');
    stack.append(el('span', modeLabel, 'storage-chip'));
    const probed = state.probedNodes && state.probedNodes[node.name];
    if (!probed) {
      stack.append(el('span', (node.arch || 'amd64') + ' · 未探测', 'probe-badge idle'));
      return stack;
    }
    const rootAvail = probed.root_mount && probed.root_mount.avail ? (' / ' + probed.root_mount.avail) : '';
    const m = (probed.existing_mounts || []).find((item) => item.target === (node.data_path || '/data')) || (probed.existing_mounts || [])[0];
    const dataAvail = m ? (' · ' + m.target + ' ' + m.avail) : rootAvail;
    if (probed.status === 'passed') {
      const capWarn = (probed.capacity_warnings && probed.capacity_warnings.length) ? ' · 容量预警' : '';
      stack.append(el('span', '✓ ' + (probed.os_package || node.os) + dataAvail + capWarn, probed.capacity_warnings && probed.capacity_warnings.length ? 'probe-badge warn' : 'probe-badge ok'));
    } else if (probed.status === 'collected_with_conflicts') {
      const count = (probed.conflicts || []).length;
      const badge = el('button', '⚠ 冲突 (' + count + ') · 点击查看', 'probe-badge warn');
      badge.type = 'button';
      badge.addEventListener('click', onOpenDetail);
      stack.append(badge);
    } else {
      const badge = el('button', '✗ 探测失败 · 点击查看', 'probe-badge err');
      badge.type = 'button';
      badge.addEventListener('click', onOpenDetail);
      stack.append(badge);
    }
    return stack;
  }
  function renderNodes() {
    const list = $('nodes-list'); if (!list || !state.config) return;
    normalizeHarborRoles();
    syncServiceRolesFromSettings();
    list.replaceChildren();
    if (!state.config.nodes.length) {
      list.append(el('p', '尚未添加节点。', 'empty-state'));
      $('add-node').disabled = state.busy;
      refreshNodeSelects(); applyVisibility(); renderCredentials(); updateStickySummary(); return;
    }
    const showSshPassword = state.config.nodes.some((n) => nodeNeedsPassword(n));
    const showHarborPassword = harborManaged() && !isExternalRegistryMode();
    const wrap = el('div', null, 'node-matrix-wrap');
    const table = el('table', null, 'node-matrix');
    const head = document.createElement('thead'); const headRow = document.createElement('tr');
    [
      ['主机名', '', false, true, ''],
      ['IP / 连接', '', false, true, ''],
      ['SSH / sudo 密码', 'ssh-password-header', !showSshPassword, authMode() === 'password', 'password 模式下全部 SSH 节点必填；bootstrap 模式下用于未免密主机分发密钥；key/bootstrap 模式下非 root 普通用户可填写 sudo 提权密码（无需修改 /etc/sudoers，已配 NOPASSWD 可留空）。'],
      ['Harbor 密码', 'harbor-password-header', !showHarborPassword, false, ''],
      ['角色', '', false, true, ''],
      ['存储与探测', '', false, false, ''],
      ['操作', '', false, false, '']
    ].forEach((spec) => {
      const cell = document.createElement('th');
      const wrapTh = el('span', null, 'th-help-wrap');
      wrapTh.append(document.createTextNode(spec[0]));
      if (spec[3]) {
        const star = el('span', ' *', 'req-mark');
        star.setAttribute('aria-hidden', 'true');
        wrapTh.append(star);
      }
      if (spec[4]) wrapTh.append(createHelpTip(spec[0], spec[4]));
      cell.append(wrapTh);
      if (spec[1]) cell.id = spec[1];
      if (spec[2]) cell.hidden = true;
      headRow.append(cell);
    });
    head.append(headRow); table.append(head);
    const body = document.createElement('tbody');
    state.config.nodes.forEach((node, index) => {
      const row = document.createElement('tr'); row.className = 'node-primary'; row.dataset.nodeIndex = String(index);
      row.append(matrixCell(matrixInput(node, 'name', index, 'text', 'nodeN'), null, 'matrix-name'));

      const addrWrap = el('div', null);
      const addrRow = el('div', null, 'matrix-addr-row');
      addrRow.append(matrixInput(node, 'address', index, 'text', '192.0.2.10'));
      const connection = document.createElement('select');
      [['ssh', 'SSH'], ['local', 'local']].forEach((pair) => { const option = el('option', pair[1]); option.value = pair[0]; connection.append(option); });
      connection.value = node.connection || 'ssh';
      connection.addEventListener('change', () => { node.connection = connection.value; changed(); renderNodes(); });
      addrRow.append(connection);
      addrWrap.append(addrRow);
      if (node.internal_address && node.internal_address !== node.address) {
        addrWrap.append(el('div', '内网：' + node.internal_address, 'matrix-sub-note'));
      }
      row.append(matrixCell(addrWrap, null, 'matrix-address'));

      const passwordCell = matrixCell(nodePasswordControl(node), 'password', 'matrix-password node-credential');
      passwordCell.dataset.nodeCredential = 'true';
      if (!showSshPassword) passwordCell.hidden = true;
      row.append(passwordCell);

      const harborCell = matrixCell(harborPasswordControl(node), 'harbor-password', 'matrix-harbor');
      if (!showHarborPassword || !Array.isArray(node.roles) || node.roles.indexOf('registry') < 0) harborCell.hidden = true;
      row.append(harborCell);

      row.append(matrixCell(roleControl(node), null, 'matrix-roles'));

      let detailsRef = null;
      const openNodeDetail = () => {
        if (!detailsRef) return;
        detailsRef.open = true;
        state.expandedNodes.add(node);
      };
      row.append(matrixCell(nodeStatusCellContent(node, openNodeDetail), null, 'matrix-status'));

      const actions = el('div', null, 'matrix-actions');
      const expandButton = el('button', '展开', 'button quiet compact node-expand'); expandButton.type = 'button'; expandButton.setAttribute('aria-expanded', 'false');
      const cloneButton = el('button', '克隆行', 'button secondary compact node-clone'); cloneButton.type = 'button';
      cloneButton.addEventListener('click', () => {
        const copy = clone(node);
        copy.name = logic.nextNodeName(node.name || 'node', nodeNames());
        const used = new Set(state.config.nodes.map((item) => item.address).filter(Boolean));
        let address = logic.nextIPv4(node.address);
        while (address && used.has(address)) address = logic.nextIPv4(address);
        copy.address = address || '';
        const usedInternal = new Set(state.config.nodes.map((item) => item.internal_address).filter(Boolean));
        let internal = logic.nextIPv4(node.internal_address || node.address);
        while (internal && usedInternal.has(internal)) internal = logic.nextIPv4(internal);
        copy.internal_address = internal || copy.address;
        copy.password_env = 'NODE' + (state.config.nodes.length + 1) + '_PASSWORD';
        state.config.nodes.splice(index + 1, 0, copy);
        const password = state.credentials.nodes.get(node);
        if (password) state.credentials.nodes.set(copy, password);
        changed(); renderNodes();
      });
      const remove = el('button', '删除', 'button danger compact'); remove.type = 'button';
      remove.addEventListener('click', () => {
        if (!window.confirm('移除当前草稿节点“' + (node.name || String(index + 1)) + '”？不会操作实际节点。')) return;
        state.credentials.nodes.delete(node); state.config.nodes.splice(index, 1); changed(); renderNodes();
      });
      actions.append(expandButton, cloneButton, remove); row.append(matrixCell(actions, null, 'matrix-actions'));
      body.append(row);

      const detailRow = document.createElement('tr'); detailRow.className = 'node-detail';
      const detailCell = document.createElement('td'); detailCell.colSpan = 7;
      const details = document.createElement('details');
      detailsRef = details;
      details.open = state.expandedNodes.has(node);
      expandButton.textContent = details.open ? '收起' : '展开';
      expandButton.setAttribute('aria-expanded', String(details.open));
      details.append(el('summary', '节点扩展参数'));
      const sections = el('div', null, 'node-detail-sections');

      const metaSec = el('section', null, 'node-detail-section');
      const metaHead = el('div', null, 'node-detail-sec-head');
      metaHead.append(el('strong', '基础接入与系统规格'), el('span', '内网通信地址、SSH 凭证与目标主机 OS/架构', 'small-label'));
      const metaGrid = el('div', null, 'node-meta-grid');

      const storageSec = el('section', null, 'node-detail-section');
      const storageHead = el('div', null, 'node-detail-sec-head');
      storageHead.append(el('strong', '存储策略与落盘路径'), el('span', '勾选软链接迁移独立盘或自动新建挂载数据盘（详情见下方各项 ? 说明）', 'small-label'));
      const storageGrid = el('div', null, 'node-storage-grid');
      const previewRow = el('div', null, 'node-storage-preview-row');

      let strategySelect = null;
      let symlinkCheckbox = null;
      let deviceInput = null;
      const updateNodeStorageInPlace = () => {
        const info = logic.uiStorageStrategy(node.data_mode);
        if (strategySelect) strategySelect.value = info.strategy;
        if (symlinkCheckbox) symlinkCheckbox.checked = info.symlink;
        if (deviceInput) deviceInput.value = primitive(node.device);
        const curPreview = previewRow.querySelector('[data-storage-preview-index]');
        if (curPreview) curPreview.replaceWith(storagePreview(node, index));
        const statusCell = row.querySelector('.matrix-status');
        if (statusCell) statusCell.replaceChildren(nodeStatusCellContent(node, openNodeDetail));
        applyVisibility();
      };
      const nodeFieldMap = new Map((state.schema.node_fields || []).map((f) => [f.key, f]));
      ['internal_address', 'user', 'port', 'arch', 'os'].forEach((k) => {
        const field = nodeFieldMap.get(k);
        if (!field) return;
        metaGrid.append(fieldControl(field, node[field.key], 'node-' + index, (value) => {
          node[field.key] = value; changed();
          if (k === 'user') {
            passwordCell.replaceChildren(nodePasswordControl(node));
            const anyPw = state.config.nodes.some((n) => nodeNeedsPassword(n));
            const pwHeader = headRow.querySelector('.ssh-password-header');
            if (pwHeader) pwHeader.hidden = !anyPw;
            table.querySelectorAll('td.matrix-password').forEach((td) => { td.hidden = !anyPw; });
          }
          applyVisibility();
        }, node));
      });
      metaSec.append(metaHead, metaGrid);
      sections.append(metaSec);

      {
        const modeField = nodeFieldMap.get('data_mode') || {};
        const holder = el('div', null, 'field');
        holder.dataset.nodeField = 'data_mode';
        holder.dataset.nodeIndex = String(index);
        const modeId = 'node-' + index + '-data_mode';
        const strategyOptionSpec = {
          options: [
            {value: 'reuse', label: '复用已有挂载/根盘（native / existing）', help: '按右侧软链接开关决定：不勾选保留系统根盘 /var/lib/*（native），勾选则强制核验非根盘独立挂载与 /etc/fstab 并创建软链接（existing）。'},
            {value: 'provision', label: '检测并新建挂载数据盘（provision）', help: optionHelp(modeField, 'provision') || '检测空盘并格式化 GPT+ext4、原子写入 /etc/fstab UUID、校验挂载与读写（幂等重入不重复格式化）。'}
          ],
          getCurrent: () => (strategySelect ? strategySelect.value : logic.uiStorageStrategy(node.data_mode).strategy)
        };
        holder.append(buildFieldLabel('数据策略', modeId, true, modeField.help || '选择容器/Harbor 数据盘策略；etcd 始终保留在系统盘 /var/lib/etcd，LocalPV/NFS 仍按对应目录创建。', strategyOptionSpec));
        strategySelect = document.createElement('select');
        strategySelect.id = modeId;
        [
          ['reuse', '复用已有挂载/根盘（可选软链接）'],
          ['provision', '检测并新建挂载数据盘（GPT+ext4）']
        ].forEach((pair) => {
          const opt = el('option', pair[1]); opt.value = pair[0]; strategySelect.append(opt);
        });
        strategySelect.value = logic.uiStorageStrategy(node.data_mode).strategy;
        strategySelect.addEventListener('change', () => {
          const checked = symlinkCheckbox ? symlinkCheckbox.checked : false;
          node.data_mode = logic.modelDataMode(strategySelect.value, checked);
          if (node.data_mode !== 'native' && !String(node.data_path || '').trim()) node.data_path = '/data';
          changed();
          updateNodeStorageInPlace();
        });
        holder.append(strategySelect);
        storageGrid.append(holder);
      }

      {
        const pathField = nodeFieldMap.get('data_path');
        if (pathField) {
          const holder = fieldControl(pathField, node.data_path, 'node-' + index, (value) => {
            node.data_path = value; changed();
            const current = previewRow.querySelector('[data-storage-preview-index]');
            if (current) current.replaceWith(storagePreview(node, index));
            const statusCell = row.querySelector('.matrix-status');
            if (statusCell) statusCell.replaceChildren(nodeStatusCellContent(node, openNodeDetail));
            applyVisibility();
          }, node);
          storageGrid.append(holder);
        }
        const nativeHolder = el('div', null, 'field');
        nativeHolder.dataset.nodeField = 'native_path_note';
        nativeHolder.dataset.nodeIndex = String(index);
        nativeHolder.append(buildFieldLabel('组件落盘路径', '', false, '当前未勾选组件数据软链接（native）：跳过格式化与挂载，校验根盘可用空间并将 containerd/kubelet/docker/Harbor 直接写入系统盘 /var/lib/*；etcd 始终保留在 /var/lib/etcd，LocalPV/NFS 仍按对应配置目录创建。'));
        const nativeNote = el('p', null, 'native-path-note');
        nativeNote.append('系统盘 ', el('code', '/var/lib/*'), '（原生 ', el('code', 'native'), '）');
        nativeHolder.append(nativeNote);
        storageGrid.append(nativeHolder);
      }

      {
        const symHolder = el('div', null, 'field symlink-toggle-box');
        symHolder.dataset.nodeField = 'symlink_box';
        symHolder.dataset.nodeIndex = String(index);
        const symId = 'node-' + index + '-data_symlink';
        symHolder.append(buildFieldLabel('组件数据软链接', symId, false, '勾选（existing）：核验数据根目录位于非根盘独立挂载（ext4/xfs ftype=1）且已写 /etc/fstab 后，建立 /var/lib/{containerd,kubelet,docker,harbor} → <数据目录>/* 软链接并配置 systemd RequiresMountsFor；未勾选（native）则保留系统盘 /var/lib/*。注：etcd 始终留在 /var/lib/etcd，LocalPV/NFS 按各自目录创建。'));
        const symLine = el('div', null, 'checkbox-field');
        symlinkCheckbox = document.createElement('input');
        symlinkCheckbox.type = 'checkbox';
        symlinkCheckbox.id = symId;
        symlinkCheckbox.checked = logic.uiStorageStrategy(node.data_mode).symlink;
        const symCopy = el('label', '创建软链接（迁至数据目录）');
        symCopy.htmlFor = symId;
        symlinkCheckbox.addEventListener('change', () => {
          node.data_mode = logic.modelDataMode('reuse', symlinkCheckbox.checked);
          if (node.data_mode === 'existing' && !String(node.data_path || '').trim()) node.data_path = '/data';
          if (node.data_mode === 'native' && !String(node.data_path || '').trim()) node.data_path = '/data';
          changed();
          updateNodeStorageInPlace();
        });
        symLine.append(symlinkCheckbox, symCopy);
        symHolder.append(symLine);
        storageGrid.append(symHolder);
      }

      {
        const devField = nodeFieldMap.get('device');
        if (devField) {
          const holder = fieldControl(devField, node.device, 'node-' + index, (value) => {
            node.device = value; changed();
            applyVisibility();
          }, node);
          deviceInput = holder.querySelector('input');
          const lbl = holder.querySelector('label');
          if (lbl) lbl.textContent = '目标空盘设备（单空盘留空自动选）';
          const probed = state.probedNodes && state.probedNodes[node.name];
          const disks = probed && Array.isArray(probed.disks) ? probed.disks : [];
          if (disks.length) {
            const suggestions = el('div', null, 'disk-suggestions');
            suggestions.append(el('span', '候选空盘：', 'small-label'));
            disks.forEach((disk) => {
              const btn = el('button', disk.device + ' (' + disk.size + ')', 'disk-chip');
              btn.type = 'button';
              btn.title = (disk.model && disk.model !== '-' ? disk.model + ' ' : '') + (disk.serial && disk.serial !== '-' ? disk.serial : '');
              btn.addEventListener('click', () => {
                node.data_mode = 'provision';
                node.device = disk.device;
                changed();
                updateNodeStorageInPlace();
              });
              suggestions.append(btn);
            });
            holder.append(suggestions);
          }
          storageGrid.append(holder);
        }
      }

      previewRow.append(storagePreview(node, index));
      storageSec.append(storageHead, storageGrid, previewRow);
      sections.append(storageSec);

      const probed = state.probedNodes && state.probedNodes[node.name];
      if (probed) {
        const hasIssue = Boolean((probed.conflicts && probed.conflicts.length) || probed.status === 'failed');
        const probeBox = el('div', null, 'inline-probe-box' + (hasIssue ? ' has-issue' : ''));
        const rootText = probed.root_mount && probed.root_mount.avail ? (' · 根盘 / 可用 ' + probed.root_mount.avail) : '';
        probeBox.append(el('strong', '节点探测实况：' + (probed.hostname || node.name) + ' · ' + (probed.arch || '-') + ' · ' + (probed.os_package || '-') + rootText));
        const mounts = (probed.existing_mounts || []).map((m) => m.target + '(' + m.fstype + ', 可用 ' + m.avail + ')').join('、');
        if (mounts) probeBox.append(el('span', '已有挂载：' + mounts));
        (probed.auto_fixed || []).forEach((msg) => probeBox.append(el('span', '✓ ' + msg, 'probe-auto-fixed')));
        (probed.capacity_warnings || []).forEach((warn) => probeBox.append(el('span', '容量提示：' + warn, 'probe-capacity-warn')));
        if (hasIssue) {
          probeBox.append(el('span', '阻断/冲突：' + ((probed.conflicts && probed.conflicts.length) ? probed.conflicts.join('；') : (probed.error_summary || '接入失败'))));
        }
        if ((probed.cleanable_services && probed.cleanable_services.length) || (probed.podman_installed && !(probed.conflicts_detail || []).some((d) => d.category === 'hard' && !/^节点标识重复/.test(d.text || '')))) {
          const actRow = el('div', null, 'probe-inline-actions');
          if (probed.cleanable_services && probed.cleanable_services.length) {
            const cleanBtn = el('button', formatCleanupButtonLabel(probed.cleanable_services), 'button danger compact cleanup-runtime-btn');
            cleanBtn.type = 'button';
            cleanBtn.addEventListener('click', () => triggerCleanupIdleRuntime(node.name, probed.cleanable_services, probeNodes));
            actRow.append(cleanBtn);
          } else if (probed.podman_installed) {
            const podmanBtn = el('button', '卸载预装 Podman', 'button secondary compact cleanup-runtime-btn');
            podmanBtn.type = 'button';
            podmanBtn.addEventListener('click', () => triggerCleanupIdleRuntime(node.name, ['podman'], probeNodes));
            actRow.append(podmanBtn);
          }
          probeBox.append(actRow);
        }
        sections.append(probeBox);
      }
      details.append(sections); detailCell.append(details); detailRow.append(detailCell); body.append(detailRow);
      details.addEventListener('toggle', () => {
        if (details.open) state.expandedNodes.add(node);
        else state.expandedNodes.delete(node);
        expandButton.textContent = details.open ? '收起' : '展开';
        expandButton.setAttribute('aria-expanded', String(details.open));
      });
      expandButton.addEventListener('click', () => {
        details.open = !details.open;
      });
    });
    table.append(body); wrap.append(table); list.append(wrap);
    $('add-node').disabled = state.busy || state.config.nodes.length >= 32;
    refreshNodeSelects(); applyVisibility(); renderCredentials(); updateStickySummary();
  }
  function refreshNodeSelects() {
    if (!state.config) return;
    const names = nodeNames();
    document.querySelectorAll('[data-setting-key="NTP_NODE"], [data-setting-key="NFS_NODE"]').forEach((holder) => {
      const select = holder.querySelector('select'); if (!select) return;
      const key = holder.dataset.settingKey;
      const current = state.config.settings[key] || '';
      select.replaceChildren();
      const empty = el('option', '未指定节点'); empty.value = ''; select.append(empty);
      names.forEach((name) => { const option = el('option', name); option.value = name; select.append(option); });
      if (current && names.indexOf(current) < 0) { const option = el('option', current); option.value = current; select.append(option); }
      select.value = current;
    });
  }
  function pruneConfig() {
    const config = logic.pruneConfig(state.config, activeRules(), authMode());
    delete config.settings.ARTIFACT_SHA256;
    if (config.settings.ENDPOINT_TYPE === 'local' || config.settings.ENDPOINT_TYPE === 'haproxy') {
      config.settings.ENDPOINT_ADDRESS = '';
    }
    if (config.settings.SSH_AUTH_MODE !== 'key') delete config.settings.SSH_KEY;
    if (config.settings.SSH_AUTH_MODE === 'password') {
      config.nodes.forEach((node, index) => { if (node.connection === 'ssh') node.password_env = 'NODE' + (index + 1) + '_PASSWORD'; });
    }
    if (!harborManaged() || isExternalRegistryMode(config.settings.REGISTRY_MODE)) {
      config.nodes.forEach((node) => { node.roles = (node.roles || []).filter((role) => role !== 'registry'); });
    } else if (config.settings.REGISTRY_MODE === 'harbor') {
      let found = false;
      config.nodes.forEach((node) => {
        if ((node.roles || []).indexOf('registry') >= 0) {
          if (found) node.roles = node.roles.filter((role) => role !== 'registry');
          else found = true;
        }
      });
    }
    return config;
  }
  function loadConfig(config) {
    state.generation += 1;
    state.validatedGeneration = -1;
    state.config = clone(config);
    const anyExplicitEtcd = (state.config.nodes || []).some((node) => Array.isArray(node.roles) && node.roles.indexOf('etcd') >= 0);
    if (!anyExplicitEtcd) {
      (state.config.nodes || []).forEach((node) => {
        if (Array.isArray(node.roles) && node.roles.indexOf('control_plane') >= 0 && node.roles.indexOf('etcd') < 0) {
          node.roles.push('etcd');
        }
      });
    }
    if (!state.config.settings.ARTIFACT_FILE && suggestionPath()) state.config.settings.ARTIFACT_FILE = suggestionPath();
    syncServiceRolesFromSettings();
    const isExtRegLoaded = Boolean(state.config && state.config.settings && state.config.settings.REGISTRY_MODE === 'external-registry');
    state._lastRegistryMode = state.config && state.config.settings ? state.config.settings.REGISTRY_MODE : 'harbor';
    state.dirty = false;
    state.credentials = {harbor: isExtRegLoaded ? '' : defaultHarborPassword(), nodes: new Map()};
    clearProbeResults();
    renderSettings(); renderNodes(); renderCredentials(); clearResults();
  }
  function changed() {
    state.generation += 1; state.dirty = true;
  }
  function clearProbeResults() {
    state.probedNodes = {};
    const host = $('probe-results');
    if (host) { host.hidden = true; host.replaceChildren(); }
    updateStickySummary();
  }
  function applyRecommendedStorage() {
    if (!state.config || !Array.isArray(state.config.nodes)) return 0;
    let updated = 0;
    state.config.nodes.forEach((node) => {
      const probed = state.probedNodes && state.probedNodes[node.name];
      if (!probed || probed.status === 'failed') return;
      const rec = probed.recommended_data_mode;
      if (rec === 'existing') {
        const mounts = probed.existing_mounts || [];
        const preferred = mounts.find((m) => m.target === (node.data_path || '/data'))
          || mounts.find((m) => m.target === '/data')
          || mounts[0];
        if (preferred) {
          if (node.data_mode !== 'existing' || node.data_path !== preferred.target) {
            node.data_mode = 'existing';
            node.data_path = preferred.target;
            node.device = '';
            updated += 1;
          }
        }
      } else if (rec === 'format') {
        const disks = probed.disks || [];
        const targetDev = disks.length === 1 ? disks[0].device : '';
        if (node.data_mode !== 'provision' || node.device !== targetDev || !node.data_path) {
          node.data_mode = 'provision';
          node.device = targetDev;
          if (!String(node.data_path || '').trim()) node.data_path = '/data';
          updated += 1;
        }
      } else if (rec === 'choose' && (probed.disks || []).length > 1) {
        if (node.data_mode !== 'provision') {
          node.data_mode = 'provision';
          if (!String(node.data_path || '').trim()) node.data_path = '/data';
          updated += 1;
        }
      } else if (rec === 'native' && node.data_mode !== 'native') {
        node.data_mode = 'native';
        node.device = '';
        if (!String(node.data_path || '').trim()) node.data_path = '/data';
        updated += 1;
      }
    });
    if (updated > 0) {
      changed();
      renderNodes();
      notice('已按探测结果采纳 ' + updated + ' 个节点的推荐存储策略。', 'success');
    } else {
      notice('当前各节点存储策略已与探测推荐一致。', 'success');
    }
    return updated;
  }
  function renderProbeResults(response) {
    const host = $('probe-results');
    if (!host) return;
    host.replaceChildren();
    state.probedNodes = {};
    const nodes = response && response.nodes || [];
    if (!nodes.length) { host.hidden = true; updateStickySummary(); return; }
    nodes.forEach((item) => { if (item && item.name) state.probedNodes[item.name] = item; });
    const passedCount = nodes.filter((n) => n.status === 'passed').length;
    const conflictCount = nodes.filter((n) => n.conflicts && n.conflicts.length).length;
    const failedCount = nodes.filter((n) => n.status === 'failed').length;
    const globalErrors = (response && Array.isArray(response.global_errors)) ? response.global_errors : [];
    const headSummary = el('div', null, 'probe-summary-head');
    headSummary.append(
      el('strong', '节点探测完成：' + passedCount + '/' + nodes.length + ' 通过' + (conflictCount ? (' · ' + conflictCount + ' 个有冲突') : '') + (failedCount ? (' · ' + failedCount + ' 个失败') : '') + (globalErrors.length ? (' · ' + globalErrors.length + ' 项跨节点阻断') : '')),
      el('span', '状态已同步至下方各节点「存储与探测」列', 'small-label')
    );
    const hasRec = nodes.some((n) => n.status !== 'failed' && n.recommended_data_mode);
    const hasResidualConflicts = nodes.some((n) => n.status !== 'failed' && (
      n.managed_harbor || (n.conflicts || []).some((c) =>
        /^(已有配置或数据:|已有K8s二进制:|运行中的服务:(kubelet|etcd|harbor)|仓库端口占用:|端口占用:)/.test(c)
      )
    ));
    if (hasRec || hasResidualConflicts) {
      const actionsBar = el('div', null, 'probe-actions-bar');
      if (hasRec) {
        const applyRecBtn = el('button', '一键采纳推荐存储策略', 'button secondary compact');
        applyRecBtn.id = 'apply-recommended-storage';
        applyRecBtn.type = 'button';
        applyRecBtn.addEventListener('click', applyRecommendedStorage);
        actionsBar.append(applyRecBtn);
      }
      if (hasResidualConflicts && state.capability) {
        const forceResetBtn = el('button', '强制全量清场 (reset --all)', 'button danger compact');
        forceResetBtn.id = 'probe-reset-nodes-stateless';
        forceResetBtn.type = 'button';
        forceResetBtn.addEventListener('click', triggerStatelessResetNodes);
        actionsBar.append(forceResetBtn);
      }
      headSummary.append(actionsBar);
    }
    host.append(headSummary);
    if (globalErrors.length) {
      const globalBox = el('div', null, 'inline-probe-box has-issue');
      globalBox.id = 'probe-global-errors';
      globalBox.append(el('strong', '✗ 跨节点全局阻断（克隆机/身份重复）：' + globalErrors.length + ' 项'));
      globalErrors.forEach((err) => {
        const msg = (err && typeof err === 'object')
          ? (err.message || ((err.field ? err.field + ' 重复' : '') + (Array.isArray(err.nodes) && err.nodes.length ? '：' + err.nodes.join('、') : '')))
          : String(err || '');
        if (msg) globalBox.append(el('span', '✗ ' + msg));
      });
      globalBox.append(el('span', '修复建议：在冲突节点执行 sudo rm -f /etc/machine-id /var/lib/dbus/machine-id && sudo systemd-machine-id-setup 重建 machine-id；若 product_uuid 重复请在虚拟化平台重新生成唯一 BIOS UUID 后重新探测。'));
      host.append(globalBox);
    }
    const podmanConflictNodes = nodes.filter((n) => n.status !== 'failed' && Array.isArray(n.cleanable_services) && n.cleanable_services.includes('podman')).map((n) => n.name);
    const podmanInstalledNodes = nodes.filter((n) => n.status !== 'failed' && n.podman_installed && !(n.conflicts_detail || []).some((d) => d.category === 'hard' && !/^节点标识重复/.test(d.text || ''))).map((n) => n.name);
    const podmanTargetNodes = Array.from(new Set(podmanConflictNodes.concat(podmanInstalledNodes)));
    const midDupNodes = computeDuplicateMachineIdTargets(nodes, globalErrors);
    if (podmanTargetNodes.length || midDupNodes.length) {
      const remBox = el('div', null, 'inline-probe-box' + ((podmanConflictNodes.length || midDupNodes.length) ? ' has-issue' : ''));
      remBox.id = 'probe-remediation-box';
      remBox.append(el('strong', '节点预清理选项（勾选后点击下方按钮统一执行，需集群名二次确认）：'));
      const optList = el('div', null, 'probe-remediation-options');
      let podmanCheck = null;
      if (podmanTargetNodes.length) {
        const lbl = document.createElement('label');
        lbl.className = 'checkbox-row';
        podmanCheck = document.createElement('input');
        podmanCheck.type = 'checkbox';
        podmanCheck.id = 'remediate-uninstall-podman';
        podmanCheck.checked = podmanConflictNodes.length > 0;
        lbl.append(podmanCheck, document.createTextNode(' 卸载预装 Podman 并清理 /etc/cni/net.d 默认配置（目标节点：' + podmanTargetNodes.join('、') + '）'));
        optList.append(lbl);
      }
      let midCheck = null;
      if (midDupNodes.length) {
        const lbl = document.createElement('label');
        lbl.className = 'checkbox-row';
        midCheck = document.createElement('input');
        midCheck.type = 'checkbox';
        midCheck.id = 'remediate-reset-machine-id';
        midCheck.checked = true;
        lbl.append(midCheck, document.createTextNode(' 清除并重建重复 machine-id（将保留每组首个节点，重建：' + midDupNodes.join('、') + '；不影响 BIOS product_uuid）'));
        optList.append(lbl);
      }
      remBox.append(optList);
      const actRow = el('div', null, 'probe-inline-actions');
      const runBtn = el('button', '执行选中预清理并复查', 'button danger compact');
      runBtn.id = 'run-probe-remediation';
      runBtn.type = 'button';
      runBtn.addEventListener('click', () => triggerBatchRemediation({
        uninstallPodman: Boolean(podmanCheck && podmanCheck.checked),
        podmanNodes: podmanTargetNodes,
        resetMachineId: Boolean(midCheck && midCheck.checked),
        machineIdNodes: midDupNodes,
      }));
      actRow.append(runBtn);
      remBox.append(actRow);
      host.append(remBox);
    }
    const extProbe = response && response.external_registry;
    if (extProbe) {
      const extOk = extProbe.status === 'passed';
      const extBox = el('div', null, 'inline-probe-box' + (extOk ? '' : ' has-issue'));
      const refLabel = extProbe.registry_ref || extProbe.url || '未填写';
      extBox.append(el('strong', '外部 OCI 仓库探测：' + (extOk ? '✓ 通过' : '✗ 失败') + ' · ' + refLabel));
      const metaParts = [
        extProbe.tls_mode ? ('TLS: ' + extProbe.tls_mode) : '',
        extProbe.auth_mode ? ('认证: ' + extProbe.auth_mode) : '',
        extProbe.resolve_ip ? ('静态解析 IP: ' + extProbe.resolve_ip) : ''
      ].filter(Boolean);
      if (metaParts.length) extBox.append(el('span', metaParts.join(' · ')));
      extBox.append(el('span', extProbe.message || (extOk ? '连通正常' : '探测失败')));
      host.append(extBox);
    }
    const vipProbes = (response && Array.isArray(response.vips)) ? response.vips : [];
    if (vipProbes.length) {
      const vipFailed = vipProbes.some((v) => v.status !== 'passed');
      const vipBox = el('div', null, 'inline-probe-box' + (vipFailed ? ' has-issue' : ''));
      vipBox.append(el('strong', 'VIP 占用前置探测：' + (vipFailed ? '✗ 存在冲突或无效配置' : '✓ 全部空闲可用')));
      vipProbes.forEach((v) => {
        const prefix = v.status === 'passed' ? '✓ ' : '✗ ';
        vipBox.append(el('span', prefix + (v.label || v.field) + ' (' + (v.ip || '未填写') + ')：' + (v.message || '')));
      });
      host.append(vipBox);
    }
    const details = el('details', null, 'probe-table-details');
    details.open = conflictCount > 0 || failedCount > 0 || globalErrors.length > 0 || nodes.some((n) => n.capacity_warnings && n.capacity_warnings.length);
    details.append(el('summary', details.open ? '收起完整探测对比表' : '查看全部节点完整探测对比表'));
    const table = el('table', null, 'probe-table');
    const head = document.createElement('thead');
    const hrow = document.createElement('tr');
    ['节点', 'SSH / 接入状态', '实测主机名', '实测架构', '实测 OS 依赖包', '根盘与候选数据盘 / 推荐策略', '冲突 / 容量详情'].forEach((label) => hrow.append(el('th', label)));
    head.append(hrow); table.append(head);
    const body = document.createElement('tbody');
    nodes.forEach((item) => {
      const row = document.createElement('tr');
      row.append(el('td', item.name + (item.ip ? ' (' + item.ip + ')' : '')));
      const statusText = item.status === 'passed' ? '通过' : (item.status === 'collected_with_conflicts' ? '连通（有冲突）' : '失败');
      row.append(el('td', statusText));
      row.append(el('td', item.hostname || '未采集'));
      row.append(el('td', item.arch || '未识别'));
      row.append(el('td', item.os_package || '未映射'));
      const mountParts = (item.existing_mounts || []).map((m) => m.target + '(' + m.fstype + ', 可用 ' + m.avail + ')');
      const rootPart = item.root_mount && item.root_mount.avail ? ('/ 可用 ' + item.root_mount.avail) : '';
      const diskSummary = [
        rootPart,
        (item.disks && item.disks.length)
          ? ('空盘：' + item.disks.map((d) => d.device + '(' + d.size + ')').join('、'))
          : '无空盘',
        mountParts.length ? ('已有挂载：' + mountParts.join('、')) : '',
        '推荐 ' + (item.recommended_data_mode || 'native')
      ].filter(Boolean).join(' · ');
      row.append(el('td', diskSummary));
      const detailCell = document.createElement('td');
      const conflictText = (item.conflicts && item.conflicts.length) ? item.conflicts.join('；') : (item.error_summary || '');
      detailCell.append(el('span', conflictText || '无冲突'));
      (item.auto_fixed || []).forEach((msg) => detailCell.append(el('span', '✓ ' + msg, 'probe-auto-fixed')));
      (item.capacity_warnings || []).forEach((warn) => detailCell.append(el('span', '容量：' + warn, 'probe-capacity-warn')));
      if (item.cleanable_services && item.cleanable_services.length) {
        const cleanBtn = el('button', formatCleanupButtonLabel(item.cleanable_services), 'button danger compact cleanup-runtime-btn');
        cleanBtn.type = 'button';
        cleanBtn.addEventListener('click', () => triggerCleanupIdleRuntime(item.name, item.cleanable_services, probeNodes));
        const actRow = el('div', null, 'probe-inline-actions');
        actRow.append(cleanBtn);
        detailCell.append(actRow);
      }
      row.append(detailCell);
      body.append(row);
    });
    table.append(body); details.append(table); host.append(details); host.hidden = false;
    updateStickySummary();
  }
  async function probeNodes() {
    if (!state.capability) { notice('执行器未启用，无法在线探测节点。', 'error'); return; }
    if (!state.config || !state.config.nodes.length) { notice('请先添加至少一个节点。', 'error'); return; }
    notice(''); setBusy(true);
    if ($('probe-nodes')) $('probe-nodes').textContent = '探测中…';
    if ($('sticky-probe-nodes')) $('sticky-probe-nodes').textContent = '探测中…';
    try {
      const response = await api('/api/execution/probe-nodes', 'POST', {
        config: pruneConfig(), credentials: collectCredentials()
      }, 120000);
      let synced = 0;
      (response.nodes || []).forEach((probed) => {
        const target = state.config.nodes.find((row) => row.name === probed.name);
        if (!target) return;
        const autoFixed = [];
        if ((probed.arch === 'amd64' || probed.arch === 'arm64') && target.arch !== probed.arch) {
          target.arch = probed.arch; synced += 1;
          if (Array.isArray(probed.conflicts) && probed.conflicts.includes('实际架构与配置不一致')) {
            probed.conflicts = probed.conflicts.filter((c) => c !== '实际架构与配置不一致');
            if (Array.isArray(probed.conflicts_detail)) {
              probed.conflicts_detail = probed.conflicts_detail.filter((d) => d.text !== '实际架构与配置不一致');
            }
            autoFixed.push('已自动校准架构为实测值：' + probed.arch);
          }
        }
        const osField = (state.schema && state.schema.node_fields || []).find((f) => f.key === 'os');
        const allowedOs = (osField && osField.enum) || ['ubuntu-24.04-debs', 'ubuntu-22.04-debs', 'kylin-v10SP3-2403-rpms'];
        if (probed.os_package && allowedOs.includes(probed.os_package) && target.os !== probed.os_package) {
          target.os = probed.os_package; synced += 1;
          if (Array.isArray(probed.conflicts)) {
            const beforeLen = probed.conflicts.length;
            probed.conflicts = probed.conflicts.filter((c) => !/^(实际OS|需核对麒麟)/.test(c));
            if (Array.isArray(probed.conflicts_detail)) {
              probed.conflicts_detail = probed.conflicts_detail.filter((d) => d.category !== 'os_mismatch');
            }
            if (probed.conflicts.length < beforeLen) {
              autoFixed.push('已自动校准依赖包为实测 OS：' + probed.os_package);
            }
          }
        }
        if (autoFixed.length) {
          probed.auto_fixed = (probed.auto_fixed || []).concat(autoFixed);
          if ((!probed.conflicts || !probed.conflicts.length) && probed.status === 'collected_with_conflicts') {
            probed.status = 'passed';
          }
        }
      });
      renderProbeResults(response);
      if (synced > 0) changed();
      renderNodes();
      const failedCount = (response.nodes || []).filter((n) => n.status === 'failed').length;
      const conflictCount = (response.nodes || []).filter((n) => n.conflicts && n.conflicts.length).length;
      const globalErrorCount = Array.isArray(response.global_errors) ? response.global_errors.length : 0;
      const extFailed = Boolean(response.external_registry && response.external_registry.status !== 'passed');
      const vipFailedCount = (response.vips || []).filter((v) => v.status !== 'passed').length;
      if (!failedCount && !conflictCount && !globalErrorCount && !extFailed && !vipFailedCount) {
        const extras = [];
        if (response.external_registry) extras.push('外部仓库连通通过');
        if (response.vips && response.vips.length) extras.push('VIP 探测空闲');
        const extraText = extras.length ? ('（' + extras.join('、') + '）') : '';
        notice('全部节点探测通过' + extraText + (synced > 0 ? '，并已按实测结果自动校准节点架构或系统包（原 OS 差异提示已消除）。' : '。'), 'success');
      } else {
        const issues = [];
        if (failedCount) issues.push(failedCount + ' 个节点接入失败');
        if (conflictCount) issues.push(conflictCount + ' 个节点存在冲突');
        if (globalErrorCount) issues.push(globalErrorCount + ' 项跨节点阻断（如克隆机身份重复）');
        if (extFailed) issues.push('外部仓库探测失败');
        if (vipFailedCount) issues.push(vipFailedCount + ' 个 VIP 存在冲突或无效');
        notice('前置探测发现问题：' + issues.join('，') + (synced > 0 ? '（已自动校准实测架构/系统包）；' : '；') + '请查看上方探测详情。', 'error');
      }
    } catch (error) {
      notice('节点探测失败：' + error.message, 'error');
    } finally {
      if ($('probe-nodes')) $('probe-nodes').textContent = '探测节点连通性';
      if ($('sticky-probe-nodes')) $('sticky-probe-nodes').textContent = '探测节点连通性';
      setBusy(false);
    }
  }
  function clearResults() {
    $('result-status').textContent = '尚未校验'; $('result-status').className = 'status-chip neutral';
    $('results-content').replaceChildren(el('p', '填写第 1 步后点击“校验配置”或直接进入本步自动生成计划。', 'empty-state'));
    $('next-step-3').disabled = true;
  }
  function applyPreset(kind, notify) {
    const wasCustom = state.activePreset === 'custom';
    const base = clone(state.defaults);
    const artifact = state.suggestions && state.suggestions.artifact_file ? state.suggestions.artifact_file.value : '';
    if (artifact) base.settings.ARTIFACT_FILE = artifact;
    base.settings.ARTIFACT_SHA256 = '';
    base.settings.DEPS_MODE = 'bundle';
    base.settings.LOCAL_STORAGE = true;
    base.settings.NTP_MODE = 'node'; base.settings.NTP_ALLOW_LOCAL = true;
    base.settings.NFS_MODE = 'new'; base.settings.NFS_PATH = '/data/share/nfs-data';
    base.settings.NFS_SUBDIRS = 'nfs-data,tensorboard-logs,models,aicp-init,volcano-data';
    base.settings.NFS_CSI_ENABLED = false;
    base.settings.REGISTRY_MODE = 'harbor';
    base.settings.SSH_AUTH_MODE = 'bootstrap';
    base.settings.SSH_KEY = '/root/.ssh/rise_deploy';
    if (kind === 'single') {
      base.settings.CLUSTER_NAME = 'rise-single'; base.settings.COMPONENTS = 'all';
      base.settings.ENDPOINT_TYPE = 'local'; base.settings.ENDPOINT_ADDRESS = '';
      base.settings.CLUSTER_VERIFY_MODE = 'selected-node';
      base.settings.K8S_DOMAIN = 'k8s.single.local'; base.settings.HARBOR_DOMAIN = 'harbor.single.local';
      const suggestedIp = state.suggestions && typeof state.suggestions.host_ip === 'string' && /^(?:\d{1,3}\.){3}\d{1,3}$/.test(state.suggestions.host_ip)
        ? state.suggestions.host_ip : '';
      const node = base.nodes[0];
      node.name = 'node1'; node.address = suggestedIp || '192.0.2.10'; node.internal_address = suggestedIp || '192.0.2.10';
      node.connection = 'local'; node.roles = ['control_plane', 'worker', 'etcd', 'registry'];
      node.data_mode = 'native'; node.password_env = ''; node.device = '';
      base.settings.NTP_NODE = 'node1'; base.settings.NFS_NODE = 'node1';
      base.nodes = [node];
      if (state.suggestions && state.suggestions.work_root_on_root_fs === true) {
        base.settings.ALLOW_ROOT_WORKDIR = true;
      }
    } else if (kind === 'harbor' || kind === 'harbor-single' || kind === 'harbor-ha') {
      const wantHa = kind === 'harbor-ha';
      base.settings.CLUSTER_NAME = wantHa ? 'rise-harbor-ha' : 'rise-harbor';
      base.settings.COMPONENTS = 'harbor';
      base.settings.REGISTRY_MODE = wantHa ? 'ha-harbor' : 'harbor';
      base.settings.HARBOR_DOMAIN = 'harbor.rise.io';
      base.settings.HARBOR_VIP = wantHa ? '192.0.2.111' : '';
      if (wantHa) base.settings.HARBOR_VRRP_ID = 31;
      base.settings.NFS_MODE = 'none'; base.settings.ENDPOINT_TYPE = 'local'; base.settings.ENDPOINT_ADDRESS = '';
      const suggestedIp = state.suggestions && typeof state.suggestions.host_ip === 'string' && /^(?:\d{1,3}\.){3}\d{1,3}$/.test(state.suggestions.host_ip)
        ? state.suggestions.host_ip : '';
      const n1 = clone(base.nodes[0]);
      n1.name = 'harbor1'; n1.address = suggestedIp || '192.0.2.31'; n1.internal_address = suggestedIp || '192.0.2.31';
      n1.connection = 'local'; n1.roles = ['registry']; n1.data_mode = 'existing'; n1.data_path = '/data'; n1.password_env = ''; n1.device = '';
      base.settings.NTP_NODE = 'harbor1';
      if (wantHa) {
        const n2 = clone(base.nodes[0]);
        n2.name = 'harbor2';
        const ip2 = suggestedIp ? logic.nextIPv4(suggestedIp) : '';
        n2.address = ip2 || '192.0.2.32'; n2.internal_address = ip2 || '192.0.2.32';
        n2.connection = 'ssh'; n2.roles = ['registry']; n2.data_mode = 'existing'; n2.data_path = '/data'; n2.password_env = ''; n2.device = '';
        base.nodes = [n1, n2];
      } else {
        base.nodes = [n1];
      }
    } else if (kind === 'k8s-only') {
      base.settings.CLUSTER_NAME = 'rise-k8s'; base.settings.COMPONENTS = 'k8s';
      base.settings.REGISTRY_MODE = 'external-registry';
      base.settings.EXTERNAL_REGISTRY_URL = 'https://harbor.rise.io';
      base.settings.REGISTRY_USERNAME = ''; base.settings.REGISTRY_UPLOAD = false; base.settings.REGISTRY_SKIP_TLS_VERIFY = false;
      base.settings.HARBOR_ADDRESS = '192.0.2.111'; base.settings.HARBOR_CA = '';
      base.settings.NFS_MODE = 'none'; base.settings.ENDPOINT_TYPE = 'local'; base.settings.ENDPOINT_ADDRESS = '';
      base.settings.NTP_MODE = 'node'; base.settings.NTP_NODE = 'master1'; base.settings.NTP_SERVERS = ''; base.settings.NTP_ALLOW_LOCAL = true;
      const n1 = clone(base.nodes[0]);
      n1.name = 'master1'; n1.address = '192.0.2.41'; n1.internal_address = '192.0.2.41';
      n1.connection = 'ssh'; n1.roles = ['control_plane', 'etcd', 'worker']; n1.data_mode = 'existing'; n1.data_path = '/data'; n1.password_env = ''; n1.device = '';
      const n2 = clone(base.nodes[0]);
      n2.name = 'worker1'; n2.address = '192.0.2.42'; n2.internal_address = '192.0.2.42';
      n2.connection = 'ssh'; n2.roles = ['worker']; n2.data_mode = 'existing'; n2.data_path = '/data'; n2.password_env = ''; n2.device = '';
      base.nodes = [n1, n2];
    } else {
      base.settings.CLUSTER_NAME = 'rise-ha'; base.settings.COMPONENTS = 'all';
      base.settings.ENDPOINT_TYPE = 'kube-vip'; base.settings.ENDPOINT_ADDRESS = '192.0.2.100';
      base.settings.K8S_DOMAIN = 'k8s.ha.local'; base.settings.HARBOR_DOMAIN = 'harbor.ha.local';
      base.settings.NTP_NODE = base.nodes[0].name; base.settings.NFS_NODE = base.nodes[0].name;
    }
    state.config = base;
    state._autoAddedHarbor2Ip = '';
    syncServiceRolesFromSettings();
    state._lastRegistryMode = base.settings.REGISTRY_MODE || 'harbor';
    state.credentials = {harbor: base.settings.REGISTRY_MODE === 'external-registry' ? '' : defaultHarborPassword(), nodes: new Map()};
    state.dirty = false;
    state.generation += 1;
    state.validatedGeneration = -1;
    clearProbeResults();
    renderSettings(); renderNodes(); renderCredentials(); clearResults();
    const rootHint = (kind === 'single' && base.settings.ALLOW_ROOT_WORKDIR) ? '（检测到工作目录位于根分区，已自动启用 ALLOW_ROOT_WORKDIR=true）' : '';
    const presetLabel = {single: '单机模板', harbor: '仅部署独立 Harbor 模板', 'harbor-single': '仅部署独立 Harbor 模板', 'harbor-ha': '仅部署独立 Harbor（HA）模板', 'k8s-only': '仅部署 K8s（对接外部仓库）模板', ha: '三节点 HA 模板'}[kind] || '预设模板';
    const prefix = wasCustom ? ('已从自定义配置切换并应用「' + presetLabel + '」') : ('已应用「' + presetLabel + '」');
    if (notify !== false) notice(prefix + rootHint + '；请核对 IP、域名、密码、CA 与离线制品目录路径。', 'success');
    else notice('');
  }
  async function exportEnv() {
    try {
      const response = await api('/api/export', 'POST', {config: pruneConfig()});
      const blob = new Blob([response.text || ''], {type: 'text/plain;charset=utf-8'});
      const url = URL.createObjectURL(blob); const link = document.createElement('a');
      link.href = url; link.download = response.filename || 'cluster-vars.env';
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      notice('已导出不含密码的 .env；请按现场配置审阅后交给 CLI。', 'success');
    } catch (error) { notice('导出失败：' + error.message, 'error'); }
  }
  async function importEnv(file) {
    if (!file) return;
    if (file.size > 128 * 1024) { notice('导入文件超过 128 KiB。', 'error'); return; }
    try {
      const text = await file.text();
      const response = await api('/api/import', 'POST', {text: text});
      loadConfig(response.config);
      notice('已导入 .env；Harbor 密码已填充默认 Harbor@123456（可按需修改），节点 SSH 密码请重新填写。', 'success');
    } catch (error) { notice('导入失败：' + error.message, 'error'); }
    finally { const input = $('import-env-file'); if (input) input.value = ''; }
  }
  async function validateCurrent(kind) {
    if (!masterValid()) { renderMasterStepError(); notice(masterTopology().reason || 'Master/Etcd 节点数量必须为 1、3、5… 正奇数。', 'error'); return; }
    if (!harborRoleValid()) { applyHarborRules(); renderHarborStepError(); notice('Harbor 节点数量与仓库模式不匹配。', 'error'); return; }
    setBusy(true);
    try {
      const genSnapshot = state.generation;
      const response = await api(kind === 'plan' ? '/api/plan' : '/api/validate', 'POST', {config: pruneConfig()});
      renderResult(response, kind === 'plan');
      if (response.valid) {
        state.validatedGeneration = genSnapshot;
        $('next-step-3').disabled = false;
      }
    } catch (error) { notice(error.message, 'error'); }
    finally { setBusy(false); }
  }
  function renderResult(response, isPlan) {
    const area = $('results-content'); area.replaceChildren();
    if (!response || !response.valid) {
      $('result-status').textContent = '未通过'; $('result-status').className = 'status-chip invalid';
      const list = el('ul', null, 'result-errors');
      (response && response.errors || ['配置未通过校验']).forEach((error) => list.append(el('li', typeof error === 'string' ? error : JSON.stringify(error))));
      area.append(list); return;
    }
    $('result-status').textContent = isPlan ? '计划已生成' : '校验通过';
    $('result-status').className = 'status-chip valid';
    const result = response.result || {};
    const cfg = result.config || {};
    area.append(el('p', isPlan ? '只读计划已自动核对；确认阶段与节点无误后点击「下一步：执行」。' : '参数校验通过；未连接节点。', 'result-intro'));
    const summary = el('div', null, 'plan-summary');
    const regAddrLabel = (state.config && state.config.settings && state.config.settings.REGISTRY_MODE === 'external-registry' && state.config.settings.EXTERNAL_REGISTRY_URL)
      ? state.config.settings.EXTERNAL_REGISTRY_URL
      : (cfg.registry && cfg.registry.address ? cfg.registry.address : '');
    const regInfo = cfg.registry ? (cfg.registry.mode + (regAddrLabel ? (' (' + regAddrLabel + ')') : '')) : (state.config.settings.REGISTRY_MODE || '-');
    const summaryTiles = [
      ['集群名称', cfg.cluster_name],
      ['部署范围', cfg.components || state.config.settings.COMPONENTS],
      ['仓库模式', regInfo],
      ['Kubernetes', cfg.components === 'harbor' ? '跳过 (仅 Harbor)' : cfg.kubernetes_version],
      ['声明节点', (cfg.declared_nodes || []).length + ' 台'],
      ['拟执行阶段', (result.steps || []).length + ' 项']
    ];
    if (cfg.nfs) {
      const nfsCfg = cfg.nfs;
      const nfsText = nfsCfg.mode === 'none'
        ? 'none'
        : (nfsCfg.mode + ' · ' + (nfsCfg.path || '-') + (nfsCfg.csi_enabled ? ' · CSI 开' : ' · CSI 关'));
      summaryTiles.push(['NFS', nfsText]);
    }
    summaryTiles.forEach((pair) => {
      const tile = el('div', null, 'summary-tile'); tile.append(el('span', pair[0]), el('strong', pair[1] === undefined ? '—' : pair[1])); summary.append(tile);
    });
    area.append(summary);

    const cols = el('div', null, 'plan-columns');
    if (isPlan) {
      const leftPanel = el('div', null, 'plan-panel');
      leftPanel.append(el('h4', '阶段执行清单（含自动跳过阶段）'));
      const steps = el('ol', null, 'plan-steps');
      const planned = result.steps || [];
      planned.forEach((step) => steps.append(el('li', step)));
      const plannedIds = new Set(planned.map((s) => String(s).split(/[\s（(]/)[0].trim()));
      RESUMABLE_STEPS.forEach((pair) => {
        if (!plannedIds.has(pair[0])) {
          steps.append(el('li', pair[1] + '（按当前模式自动跳过）', 'plan-step-skipped'));
        }
      });
      leftPanel.append(steps);
      cols.append(leftPanel);
    }

    const rightPanel = el('div', null, 'plan-panel');
    rightPanel.append(el('h4', '目标节点拓扑摘要'));
    const nodeList = el('div', null, 'plan-node-list');
    (state.config && state.config.nodes || []).forEach((n) => {
      const item = el('div', n.name + ' · ' + (n.address || '-') + ' [' + (n.roles || []).join(', ') + '] · ' + n.data_mode + ' (' + (n.data_path || '/data') + ')', 'plan-node-item');
      nodeList.append(item);
    });
    rightPanel.append(nodeList);
    if (result.blockers && result.blockers.length) {
      rightPanel.append(el('h4', '已知阻塞'));
      rightPanel.append(el('p', result.blockers.join('、'), 'result-errors'));
    }
    cols.append(rightPanel);
    area.append(cols);
  }
  function syncRecoveryBanner() {
    const banner = $('recovery-banner');
    if (banner) banner.hidden = !(state.capability && state.capability.recovery_required);
  }
  async function clearRecovery() {
    if (!window.confirm('确认已完成人工核查，解除执行器中断恢复锁？')) return;
    setBusy(true);
    try {
      await api('/api/execution/clear-recovery', 'POST', {acknowledged: true});
      await refreshExecution();
      notice('已解除恢复锁，可执行续跑或提交新任务。', 'success');
    } catch (error) {
      notice('解除恢复锁失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  async function refreshExecution() {
    state.executorLoading = true; syncButtons();
    try {
      const capability = await api('/api/execution');
      state.capability = capability && capability.enabled ? capability : null;
      $('execution-mode').textContent = state.capability ? '执行器就绪' : '配置模式';
      $('execution-capability').textContent = state.capability
        ? '执行器已就绪：' + state.capability.executor.user + ' @ ' + state.capability.executor.host + '。'
        : '执行器未启用；可填写并导出 .env，但不能在线安装。';
      syncRecoveryBanner();
      if (state.capability) {
        await refreshJobs();
        await refreshClusters();
      } else {
        state.clusters = []; state.expandTarget = null; renderClusters();
      }
    } catch (error) {
      state.capability = null; $('execution-mode').textContent = '执行能力未确认'; $('execution-capability').textContent = error.message;
      syncRecoveryBanner();
    } finally { state.executorLoading = false; syncButtons(); }
  }
  async function refreshClusters() {
    if (!state.capability) return;
    try {
      const response = await api('/api/execution/clusters');
      state.clusters = response.clusters || [];
      if (state.expandTarget) {
        state.expandTarget = state.clusters.find((c) => c.state_dir === state.expandTarget.state_dir) || null;
      }
      renderClusters();
    } catch (error) {
      if ($('clusters-status')) $('clusters-status').textContent = '读取受管集群失败：' + error.message;
    } finally { syncButtons(); }
  }
  function selectExpandCluster(cluster) {
    state.expandTarget = cluster;
    state.expandProbeBlocked = false;
    const section = $('worker-expand-section');
    if (!section) return;
    section.hidden = !cluster;
    if (!cluster) { syncButtons(); return; }
    $('expand-target-label').textContent = '目标：' + cluster.cluster_name + '（' + cluster.kube_version + ' · ' + cluster.state_dir + '）';
    const existingNames = (cluster.nodes || []).map((n) => n.name);
    const nameInput = $('expand-node-name');
    if (nameInput && !nameInput.value.trim()) nameInput.value = logic.nextNodeName('worker', existingNames);
    const lastIp = (cluster.nodes || []).slice(-1)[0];
    const suggestedIp = lastIp ? logic.nextIPv4(lastIp.internal_address || lastIp.address) : '';
    if ($('expand-node-address') && !$('expand-node-address').value.trim() && suggestedIp) $('expand-node-address').value = suggestedIp;
    if ($('expand-node-internal') && !$('expand-node-internal').value.trim() && suggestedIp) $('expand-node-internal').value = suggestedIp;
    const isExtAuth = cluster.registry_mode === 'external-registry' && Boolean(String(cluster.registry_username || '').trim());
    const needHarbor = (cluster.components !== 'k8s' && !isExternalRegistryMode(cluster.registry_mode)) || isExtAuth;
    if ($('expand-harbor-pw-holder')) $('expand-harbor-pw-holder').hidden = !needHarbor;
    if ($('expand-harbor-pw-label')) {
      $('expand-harbor-pw-label').textContent = isExtAuth
        ? ('外部仓库密码（账号 ' + cluster.registry_username + '）')
        : '原集群 Harbor admin 密码';
    }
    const harborPwInput = $('expand-node-harbor-password');
    if (harborPwInput) {
      harborPwInput.placeholder = isExtAuth ? '必填外部仓库密码（仅内存）' : '默认 Harbor@123456，可修改';
      if (isExtAuth) harborPwInput.value = '';
      else if (needHarbor && !harborPwInput.value) harborPwInput.value = defaultHarborPassword();
    }
    const sshPwInput = $('expand-node-ssh-password');
    if (sshPwInput) sshPwInput.placeholder = cluster.ssh_auth_mode === 'password' ? '必填 SSH 密码' : '新机免密分发可填，已免密留空';
    if ($('expand-probe-result')) { $('expand-probe-result').hidden = true; $('expand-probe-result').replaceChildren(); }
    syncExpandDeviceField();
    syncButtons();
  }
  async function triggerClearExpansion(cluster) {
    if (!state.capability || !cluster) return;
    const confirmed = await openDestructiveDialog({
      mode: 'format',
      title: '确认清理未完成的扩容占位标记',
      warning: '提示：仅将受阻的 .expansion 占位目录归档（不删除已运行的 Kubernetes 节点或数据），以恢复该集群的扩容/重置/重部署按钮；请确保上一次失败的扩容确实未留下半成品节点，或已清理目标新节点后再重试。',
      items: [
        '目标集群：' + cluster.cluster_name + '（状态目录：' + cluster.state_dir + '）',
        '处理方式：归档 ' + cluster.state_dir + '.expansion 至时间戳后缀目录'
      ],
      clusterName: cluster.cluster_name,
      submitText: '确认清理扩容占位',
      buttonStyle: 'danger'
    });
    if (!confirmed) return;
    setBusy(true);
    try {
      await api('/api/execution/clear-expansion', 'POST', {
        cluster_name: cluster.cluster_name,
        state_dir: cluster.state_dir,
        confirm_cluster: confirmed.confirm_cluster
      });
      await refreshClusters();
      notice('已清理并归档未完成的扩容占位标记；可重新探测新 Worker 或重置/重部署集群。', 'success');
    } catch (error) {
      notice('清理扩容占位失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  function renderClusters() {
    const list = $('clusters-list');
    const statusLabel = $('clusters-status');
    const pill = $('clusters-count-pill');
    if (pill) pill.textContent = String((state.clusters || []).length);
    if (!list) return;
    list.replaceChildren();
    if (!state.capability) {
      if (statusLabel) statusLabel.textContent = '连接执行器后可查看已有集群、一键对接 Harbor、执行 Worker 扩容、重置 K8s 集群 (reset) 或重新部署 K8s (redeploy)。';
      if ($('worker-expand-section')) $('worker-expand-section').hidden = true;
      return;
    }
    if (!state.clusters.length) {
      if (statusLabel) statusLabel.textContent = '尚未发现已部署的受管集群状态目录。';
      list.append(el('p', '暂无受管集群记录。', 'empty-state'));
      if ($('worker-expand-section')) $('worker-expand-section').hidden = true;
      return;
    }
    if (statusLabel) statusLabel.textContent = '共发现 ' + state.clusters.length + ' 个受管集群（' + state.clusters.filter((c) => c.expandable).length + ' 个可扩容，' + state.clusters.filter((c) => c.resettable).length + ' 个可重置，' + state.clusters.filter((c) => c.redeployable).length + ' 个可重新部署）。';
    const activeJob = (state.jobs || []).some((item) => ['queued', 'running', 'stop_requested'].indexOf(item.state) >= 0)
      || Boolean(state.job && ['queued', 'running', 'stop_requested'].indexOf(state.job.state) >= 0);
    const recoveryLocked = Boolean(state.capability && state.capability.recovery_required);
    state.clusters.forEach((cluster) => {
      const card = el('div', null, 'cluster-card');
      const head = el('div', null, 'cluster-card-head');
      const titleWrap = el('div', null, 'cluster-card-title');
      const title = el('strong', cluster.cluster_name + ' · ' + (cluster.components === 'harbor' ? 'HA/受管 Harbor' : cluster.kube_version + ' (' + cluster.endpoint_type + ')'));
      const badge = el('span', cluster.pending_expansion ? '存在未完成扩容' : ('回执：' + cluster.deployment_status), 'status-chip ' + (cluster.deployment_status === 'complete' ? 'valid' : 'neutral'));
      titleWrap.append(title, badge);
      head.append(titleWrap);
      const nodesSummary = (cluster.nodes || []).map((n) => n.name + '[' + (n.roles || []).join(',') + ']').join('，');
      const wfSummary = Object.keys(cluster.workflow_stages || {}).sort().map((k) => k + ':' + cluster.workflow_stages[k]).join(' · ');
      const harborInfo = cluster.components === 'harbor'
        ? (' | 入口：' + (cluster.harbor_vip || ((cluster.nodes && cluster.nodes[0]) ? cluster.nodes[0].internal_address : '-')) + ' (' + (cluster.harbor_domain || 'harbor.rise.io') + ')' + (cluster.harbor_ca_path ? (' | CA：' + cluster.harbor_ca_path) : ''))
        : '';
      const meta = el('div', '范围：' + cluster.components + ' | 仓库：' + cluster.registry_mode + harborInfo + ' | 节点：' + nodesSummary, 'cluster-meta');
      const wfLine = el('div', '阶段快照：' + (wfSummary || '无'), 'cluster-meta');
      const actions = el('div', null, 'cluster-card-actions');
      if (cluster.components === 'harbor') {
        const useForK8sBtn = el('button', '对接此 Harbor 部署 K8s', 'button primary compact');
        useForK8sBtn.type = 'button';
        useForK8sBtn.disabled = cluster.deployment_status !== 'complete' || state.busy;
        useForK8sBtn.addEventListener('click', () => {
          applyPreset('k8s-only', false);
          const regAddr = cluster.harbor_vip || ((cluster.nodes && cluster.nodes[0]) ? (cluster.nodes[0].internal_address || cluster.nodes[0].address) : '');
          const regDomain = cluster.harbor_domain || 'harbor.rise.io';
          const regPort = Number(cluster.harbor_port || 443);
          state.config.settings.REGISTRY_MODE = 'external-registry';
          state.config.settings.EXTERNAL_REGISTRY_URL = 'https://' + regDomain + (regPort !== 443 ? (':' + regPort) : '');
          state.config.settings.REGISTRY_USERNAME = '';
          state.config.settings.REGISTRY_UPLOAD = false;
          state.config.settings.REGISTRY_SKIP_TLS_VERIFY = false;
          state.config.settings.HARBOR_ADDRESS = regAddr || '';
          state.config.settings.HARBOR_CA = cluster.harbor_ca_path || '';
          state.credentials.harbor = '';
          state._lastRegistryMode = 'external-registry';
          syncServiceRolesFromSettings();
          renderSettings(); renderNodes(); renderCredentials(); clearResults();
          setWorkspace('deploy');
          goStep(1);
          notice('已按 Harbor「' + cluster.cluster_name + '」预填外部仓库地址 (' + state.config.settings.EXTERNAL_REGISTRY_URL + ')、静态解析 IP (' + (regAddr || '-') + ') 与 CA 路径（默认只读跳过重复推送），请确认 K8s 目标节点列表。', 'success');
        });
        const resetAllBtn = el('button', '彻底清理 Harbor (reset --all)', 'button danger compact');
        resetAllBtn.type = 'button';
        resetAllBtn.disabled = !cluster.resettable_all || activeJob || state.busy || recoveryLocked;
        if (!cluster.resettable_all) {
          resetAllBtn.title = '当前 Harbor 状态或回执不允许执行全量清理';
        } else if (activeJob || recoveryLocked) {
          resetAllBtn.title = recoveryLocked ? '存在待确认恢复锁，请先解除后再操作' : '当前有任务运行中，请等待结束后再操作';
        } else {
          resetAllBtn.title = '彻底卸载 Harbor、Docker/CRI、受管 hosts 并归档本地状态，同时释放集群占用以便全新部署（保留 /data 挂载与 chrony）';
        }
        resetAllBtn.addEventListener('click', () => triggerResetCluster(cluster, true));
        actions.append(useForK8sBtn, resetAllBtn);
      } else {
        const expandBtn = el('button', '扩容 Worker', 'button secondary compact');
        expandBtn.type = 'button';
        expandBtn.disabled = !cluster.expandable || activeJob || state.busy || recoveryLocked;
        if (!cluster.expandable) {
          expandBtn.title = cluster.pending_expansion ? '存在未完成扩容记录，请先核查/清理后再扩容' : '仅状态为 complete 的 K8s 集群可执行 Worker 扩容';
        } else if (activeJob || recoveryLocked) {
          expandBtn.title = recoveryLocked ? '存在待确认恢复锁，请先在执行页解除恢复锁' : '当前有任务运行中，请等待结束后再操作';
        }
        expandBtn.addEventListener('click', () => {
          selectExpandCluster(cluster);
          const expandEl = $('worker-expand-section');
          if (expandEl) expandEl.scrollIntoView({behavior: 'smooth', block: 'nearest'});
        });
        const onlyResetAll = !cluster.resettable && Boolean(cluster.resettable_all);
        const resetBtn = el('button', onlyResetAll ? '全量清理 (reset --all)' : '重置 K8s 集群 (reset)', 'button danger compact');
        resetBtn.type = 'button';
        resetBtn.disabled = (!cluster.resettable && !cluster.resettable_all) || activeJob || state.busy || recoveryLocked;
        if (!cluster.resettable && !cluster.resettable_all) {
          resetBtn.title = '集群当前状态或回执不允许执行重置/清理';
        } else if (activeJob || recoveryLocked) {
          resetBtn.title = recoveryLocked ? '存在待确认恢复锁，请先解除后再操作' : '当前有任务运行中，请等待结束后再操作';
        } else if (onlyResetAll) {
          resetBtn.title = '集群已完成 K8s 重置，可继续执行全量清理 (reset --all) 彻底卸载 Harbor/CRI/hosts 并释放集群名以便全新部署';
        } else {
          resetBtn.title = '默认仅重置 K8s 与 etcd（保留 Harbor，解锁 redeploy）；也可在弹窗中勾选 reset --all 执行全量清理';
        }
        resetBtn.addEventListener('click', () => triggerResetCluster(cluster, onlyResetAll));
        const redeployBtn = el('button', '重新部署 (redeploy)', 'button primary compact');
        redeployBtn.type = 'button';
        redeployBtn.disabled = !cluster.redeployable || activeJob || state.busy || recoveryLocked;
        if (!cluster.redeployable) {
          redeployBtn.title = '集群当前处于运行状态（' + cluster.deployment_status + '），为防止误覆盖需先执行「重置 K8s 集群 (reset)」清空 K8s 与 etcd 后才可重新部署';
        } else if (activeJob || recoveryLocked) {
          redeployBtn.title = recoveryLocked ? '存在待确认恢复锁，请先解除后再操作' : '当前有任务运行中，请等待结束后再操作';
        } else {
          redeployBtn.title = '沿用原集群基础配置重新安装 K8s（不可修改节点/IP/CIDR/存储/仓库模式，仅可调整 K8s 版本与离线资源路径）';
        }
        redeployBtn.addEventListener('click', () => triggerRedeployCluster(cluster));
        actions.append(expandBtn, resetBtn, redeployBtn);
        if (cluster.pending_expansion) {
          const clearExpBtn = el('button', '清理扩容占位', 'button danger compact');
          clearExpBtn.type = 'button';
          clearExpBtn.disabled = activeJob || state.busy || recoveryLocked;
          clearExpBtn.title = '上一次 Worker 扩容未完成导致维护操作被锁定，核实目标节点已清理后可点击归档此占位标记';
          clearExpBtn.addEventListener('click', () => triggerClearExpansion(cluster));
          actions.append(clearExpBtn);
        }
      }
      head.append(actions);
      card.append(head, meta, wfLine);
      list.append(card);
    });
    if (state.expandTarget) selectExpandCluster(state.expandTarget);
  }
  function openDestructiveDialog(options) {
    const dialog = $('destructive-confirm-dialog');
    if (!dialog) return Promise.resolve(null);
    $('destructive-title').textContent = options.title || '高危操作二次确认';
    $('destructive-warning').textContent = options.warning || '';
    const list = $('destructive-list');
    list.replaceChildren();
    (options.items || []).forEach((text) => list.append(el('li', text)));
    const expected = options.clusterName || '';
    $('destructive-expected-name').textContent = expected;
    const input = $('destructive-confirm-input');
    input.value = '';
    const submitBtn = $('destructive-confirm-submit');
    submitBtn.textContent = options.submitText || '确认执行';
    submitBtn.className = 'button ' + (options.buttonStyle || 'danger');
    submitBtn.disabled = true;

    const resetAllBox = $('destructive-reset-all-box');
    const resetAllCheck = $('reset-all-checkbox');
    if (resetAllBox && resetAllCheck) {
      resetAllBox.hidden = options.mode !== 'reset';
      resetAllCheck.checked = Boolean(options.defaultResetAll);
      resetAllCheck.disabled = Boolean(options.forceResetAll);
    }
    const applyResetCopy = () => {
      if (options.mode !== 'reset' || typeof options.onResetAllChange !== 'function' || !resetAllCheck) return;
      const copy = options.onResetAllChange(Boolean(resetAllCheck.checked));
      if (!copy) return;
      if (copy.title) $('destructive-title').textContent = copy.title;
      if (copy.warning !== undefined) $('destructive-warning').textContent = copy.warning;
      if (Array.isArray(copy.items)) {
        list.replaceChildren();
        copy.items.forEach((text) => list.append(el('li', text)));
      }
      if (copy.submitText) submitBtn.textContent = copy.submitText;
    };
    applyResetCopy();

    const redeployBox = $('destructive-redeploy-fields');
    redeployBox.hidden = options.mode !== 'redeploy';
    if (options.mode === 'redeploy') {
      const versionSelect = $('redeploy-kube-version');
      versionSelect.replaceChildren();
      const keepOpt = el('option', '沿用原版本 (' + (options.currentVersion || '-') + ')');
      keepOpt.value = '';
      versionSelect.append(keepOpt);
      const kubeField = state.schema && (state.schema.settings || []).find((f) => f.key === 'KUBE_VERSION');
      ((kubeField && kubeField.enum) || []).forEach((v) => {
        const opt = el('option', v); opt.value = v; versionSelect.append(opt);
      });
      $('redeploy-artifact-file').value = options.currentArtifact || '';
      $('redeploy-harbor-pw-holder').hidden = !options.needHarbor;
      if ($('redeploy-harbor-pw-label')) $('redeploy-harbor-pw-label').textContent = options.harborLabel || 'Harbor admin 密码';
      $('redeploy-harbor-password').placeholder = options.harborPlaceholder || '默认 Harbor@123456';
      $('redeploy-harbor-password').value = options.needHarbor ? (options.harborDefault || '') : '';
    }

    const sshBox = $('destructive-ssh-fields');
    sshBox.replaceChildren();
    const sshNodes = (options.sshNodes || []).filter((n) => n && n.name);
    sshBox.hidden = !sshNodes.length;
    const sshInputs = new Map();
    sshNodes.forEach((n) => {
      const field = el('div', null, 'field');
      const label = el('label', n.name + ' SSH 密码' + (options.sshRequired ? '（必填）' : '（已免密留空）'));
      const pw = document.createElement('input');
      pw.type = 'password'; pw.autocomplete = 'new-password';
      pw.placeholder = options.sshRequired ? '必填 SSH 密码' : '已配置免密可留空';
      field.append(label, pw);
      sshBox.append(field);
      sshInputs.set(n.name, pw);
    });

    return new Promise((resolve) => {
      const cleanup = (result) => {
        input.removeEventListener('input', onInput);
        if (resetAllCheck) resetAllCheck.removeEventListener('change', applyResetCopy);
        submitBtn.removeEventListener('click', onSubmit);
        $('destructive-confirm-cancel').removeEventListener('click', onCancel);
        $('destructive-confirm-close').removeEventListener('click', onCancel);
        dialog.removeEventListener('cancel', onDialogCancel);
        if (dialog.open) dialog.close();
        resolve(result);
      };
      const onInput = () => { submitBtn.disabled = input.value.trim() !== expected; };
      const onCancel = () => cleanup(null);
      const onDialogCancel = (ev) => { ev.preventDefault(); cleanup(null); };
      const onSubmit = () => {
        if (input.value.trim() !== expected) return;
        const credentials = {};
        sshInputs.forEach((elInput, nodeName) => { if (elInput.value) credentials['node:' + nodeName] = elInput.value; });
        if (options.mode === 'redeploy' && options.needHarbor) {
          credentials.harbor = $('redeploy-harbor-password').value || options.harborDefault || '';
        }
        cleanup({
          confirm_cluster: expected,
          credentials: credentials,
          reset_all: options.mode === 'reset' ? Boolean(resetAllCheck && resetAllCheck.checked) : false,
          kube_version: options.mode === 'redeploy' ? $('redeploy-kube-version').value : '',
          artifact_file: options.mode === 'redeploy' ? ($('redeploy-artifact-file').value || '').trim() : ''
        });
      };
      input.addEventListener('input', onInput);
      if (resetAllCheck) resetAllCheck.addEventListener('change', applyResetCopy);
      submitBtn.addEventListener('click', onSubmit);
      $('destructive-confirm-cancel').addEventListener('click', onCancel);
      $('destructive-confirm-close').addEventListener('click', onCancel);
      dialog.addEventListener('cancel', onDialogCancel);
      dialog.showModal();
      input.focus();
    });
  }
  async function triggerResetCluster(cluster, forceAll) {
    if (!state.capability || !cluster) return;
    const sshNodes = cluster.ssh_auth_mode === 'password'
      ? (cluster.nodes || [])
      : (cluster.nodes || []).filter((n) => (n.connection || 'ssh') === 'ssh' && n.user && n.user !== 'root');
    const isStandaloneHarbor = cluster.components === 'harbor';
    const forceResetAll = Boolean(forceAll || isStandaloneHarbor || !cluster.resettable);
    const nodesSummary = (cluster.nodes || []).map((n) => n.name + '(' + n.internal_address + ')').join('、');
    const buildCopy = (isAll) => isAll ? ({
      title: isStandaloneHarbor ? '确认彻底清理 Harbor (reset --all)' : '确认全量清理集群 (reset --all)',
      warning: '高危警告：将调用 KubeKey 原生卸载彻底清理 K8s、etcd、CRI（containerd/docker）、Harbor 与受管 /etc/hosts，并归档本地状态目录与释放集群名占用（完成后不可 redeploy，需发起全新部署）。',
      items: [
        '目标集群：' + cluster.cluster_name + '（状态目录：' + cluster.state_dir + '）',
        '影响节点：' + nodesSummary,
        '清理范围：K8s + etcd + CRI（containerd/docker）+ 受管 Harbor + # rise-deploy cluster hosts 段落；归档本地 STATE_DIR / WORK_DIR 并释放 Web 集群占位。',
        '安全保留：保留数据盘分区与 /data 挂载（/etc/fstab）、chrony 时间同步及 NFS 导出目录，便于直接发起全新部署。'
      ],
      submitText: '确认执行 reset --all'
    }) : ({
      title: '确认重置 K8s 集群 (reset)',
      warning: '警告：仅重置 Kubernetes 集群（卸载 K8s、kubelet/CNI 与 etcd 并清空 etcd 数据，先自动备份）；Harbor、数据盘挂载与镜像保留。重置后重新部署 (redeploy) 不可修改基础配置。',
      items: [
        '目标集群：' + cluster.cluster_name + '（状态目录：' + cluster.state_dir + '）',
        '影响节点：' + nodesSummary,
        '清理范围：/etc/kubernetes、/etc/ssl/etcd、etcd 数据、Calico 网络状态；保留 Harbor、CRI、PV 数据与 WORK_DIR/pki。',
        '配置限制：重置后重新部署 (redeploy) 不可修改节点、角色、IP、CIDR、存储与仓库模式等基础配置（仅支持调整 K8s 版本与离线资源路径）；如需彻底重装，可勾选上方 reset --all。'
      ],
      submitText: '确认执行 reset'
    });
    const initialCopy = buildCopy(forceResetAll);
    const confirmed = await openDestructiveDialog({
      mode: 'reset',
      title: initialCopy.title,
      warning: initialCopy.warning,
      items: initialCopy.items,
      clusterName: cluster.cluster_name,
      submitText: initialCopy.submitText,
      buttonStyle: 'danger',
      defaultResetAll: forceResetAll,
      forceResetAll: forceResetAll,
      onResetAllChange: buildCopy,
      sshNodes: sshNodes,
      sshRequired: cluster.ssh_auth_mode === 'password'
    });
    if (!confirmed) return;
    if (cluster.ssh_auth_mode === 'password') {
      const missing = sshNodes.filter((n) => !confirmed.credentials['node:' + n.name]);
      if (missing.length) { notice('密码模式下执行重置/清理必须填写全部节点 SSH 密码。', 'error'); return; }
    }
    setBusy(true);
    try {
      const job = await api('/api/execution/reset-cluster', 'POST', {
        request_id: randomUuid(),
        cluster_name: cluster.cluster_name,
        state_dir: cluster.state_dir,
        confirm_cluster: confirmed.confirm_cluster,
        purge_etcd: true,
        reset_all: Boolean(confirmed.reset_all),
        credentials: confirmed.credentials,
        debug: debugEnabled()
      });
      state.job = job; state.offset = 0; state.log = '';
      setWorkspace('deploy'); goStep(3);
      await refreshJobs(); await refreshClusters();
      notice(
        confirmed.reset_all
          ? '全量清理 (reset --all) 任务已提交；完成后将自动归档本地状态并释放集群名占用，可直接发起全新部署。'
          : 'K8s 集群重置 (reset) 任务已提交；完成后可在「受管集群与运维」沿用原基础配置执行 redeploy。',
        'success'
      );
    } catch (error) {
      notice('提交重置/清理任务失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  async function triggerRedeployCluster(cluster) {
    if (!state.capability || !cluster) return;
    const isExtAuth = cluster.registry_mode === 'external-registry' && Boolean(String(cluster.registry_username || '').trim());
    const needHarbor = (cluster.components !== 'k8s' && !isExternalRegistryMode(cluster.registry_mode)) || isExtAuth;
    const sshNodes = cluster.ssh_auth_mode === 'password'
      ? (cluster.nodes || [])
      : (cluster.nodes || []).filter((n) => (n.connection || 'ssh') === 'ssh' && n.user && n.user !== 'root');
    const confirmed = await openDestructiveDialog({
      mode: 'redeploy',
      title: '确认重新部署 K8s (redeploy)',
      warning: '提示：将沿用原集群基础配置（节点、存储、网络与仓库）重新安装 Kubernetes，不可修改基础配置，并自动归档旧阶段记录。',
      items: [
        '目标集群：' + cluster.cluster_name + '（状态目录：' + cluster.state_dir + '）',
        '原版本：' + cluster.kube_version + ' · 组件范围：' + cluster.components,
        '影响节点：' + (cluster.nodes || []).map((n) => n.name + '(' + n.internal_address + ')').join('、'),
        '配置限制：不可修改基础配置（节点、角色、IP、CIDR、存储与仓库模式均沿用原集群），仅可调整下方目标 K8s 版本与离线资源路径。'
      ],
      clusterName: cluster.cluster_name,
      submitText: '确认执行 redeploy',
      buttonStyle: 'primary',
      currentVersion: cluster.kube_version,
      currentArtifact: cluster.artifact_file,
      needHarbor: needHarbor,
      harborLabel: isExtAuth ? ('外部仓库密码（账号 ' + cluster.registry_username + '，必填）') : 'Harbor admin 密码',
      harborPlaceholder: isExtAuth ? '必填外部仓库密码（仅内存）' : '默认 Harbor@123456',
      harborDefault: isExtAuth ? '' : defaultHarborPassword(),
      sshNodes: sshNodes,
      sshRequired: cluster.ssh_auth_mode === 'password'
    });
    if (!confirmed) return;
    if (isExtAuth && !confirmed.credentials.harbor) {
      notice('外部仓库已配置账号，重新部署必须填写仓库密码。', 'error');
      return;
    }
    if (cluster.ssh_auth_mode === 'password') {
      const missing = sshNodes.filter((n) => !confirmed.credentials['node:' + n.name]);
      if (missing.length) { notice('密码模式下重新部署必须填写全部节点 SSH 密码。', 'error'); return; }
    }
    setBusy(true);
    try {
      const payload = {
        request_id: randomUuid(),
        cluster_name: cluster.cluster_name,
        state_dir: cluster.state_dir,
        confirm_cluster: confirmed.confirm_cluster,
        credentials: confirmed.credentials,
        debug: debugEnabled()
      };
      if (confirmed.kube_version) payload.kube_version = confirmed.kube_version;
      if (confirmed.artifact_file) payload.artifact_file = confirmed.artifact_file;
      const job = await api('/api/execution/redeploy-cluster', 'POST', payload);
      state.job = job; state.offset = 0; state.log = '';
      setWorkspace('deploy'); goStep(3);
      await refreshJobs(); await refreshClusters();
      notice('集群重新部署 (redeploy) 任务已提交；请在当前控制台查看实时日志。', 'success');
    } catch (error) {
      notice('提交重新部署失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  function formatCleanupButtonLabel(services) {
    const list = Array.isArray(services) ? services : [];
    if (list.includes('harbor')) return '清理本工具残留 Harbor/Docker (' + list.join(' + ') + ')';
    if (list.length === 1 && list[0] === 'podman') return '卸载 Podman 并清理默认 CNI';
    if (list.includes('podman')) return '受控清理运行时 / 卸载 Podman (' + list.join(' + ') + ')';
    return '受控清理空闲运行时 (' + list.join(' + ') + ')';
  }
  function computeDuplicateMachineIdTargets(nodes, globalErrors) {
    const hasMidDup = (globalErrors || []).some((e) => e && e.code === 'duplicate_node_identity' && e.field === 'machine_id');
    if (!hasMidDup) return [];
    const groups = new Map();
    (nodes || []).forEach((n) => {
      if (!n || !n.name || n.status === 'failed') return;
      const mid = String(n.machine_id || '').trim();
      if (!mid) return;
      if (!groups.has(mid)) groups.set(mid, []);
      groups.get(mid).push(n.name);
    });
    const targets = [];
    groups.forEach((names) => {
      if (names.length > 1) {
        names.slice(1).forEach((name) => {
          if (targets.indexOf(name) < 0) targets.push(name);
        });
      }
    });
    if (!targets.length) {
      const err = (globalErrors || []).find((e) => e && e.code === 'duplicate_node_identity' && e.field === 'machine_id');
      if (err && Array.isArray(err.nodes) && err.nodes.length > 1) {
        return err.nodes.slice(1);
      }
    }
    return targets;
  }
  async function triggerBatchRemediation(opts) {
    if (!state.capability) return;
    const doPodman = Boolean(opts && opts.uninstallPodman && opts.podmanNodes && opts.podmanNodes.length);
    const doMid = Boolean(opts && opts.resetMachineId && opts.machineIdNodes && opts.machineIdNodes.length);
    if (!doPodman && !doMid) {
      notice('请至少勾选一项预清理操作后再执行。', 'error');
      return;
    }
    const cfg = pruneConfig();
    const creds = collectCredentials();
    const clusterName = (cfg && cfg.settings && cfg.settings.CLUSTER_NAME) || '';
    if (!clusterName) { notice('请先填写集群名称后再执行受控预清理。', 'error'); return; }
    const items = [];
    if (doPodman) {
      items.push('卸载预装 Podman 并清理 /etc/cni/net.d/*podman*.conf*：' + opts.podmanNodes.join('、'));
    }
    if (doMid) {
      items.push('清除并重建重复 /etc/machine-id（及 dbus machine-id）：' + opts.machineIdNodes.join('、'));
      items.push('提示：若节点使用基于 DUID 的 DHCP，重建 machine-id 可能影响后续续租 IP；BIOS product_uuid 重复仍需在虚拟化平台修改。');
    }
    items.push('保护边界：若后端核查发现节点存在 /etc/kubernetes、/var/lib/etcd、非 Podman CNI 或运行中 kubelet/etcd/harbor 将自动拒绝。');
    const confirmed = await openDestructiveDialog({
      mode: 'format',
      title: '确认执行节点预清理',
      warning: '说明：以下操作仅针对尚未部署 K8s/etcd/Harbor 的预检冲突节点，执行完成后将自动重新探测。',
      items: items,
      clusterName: clusterName,
      submitText: '确认执行预清理',
      buttonStyle: 'danger'
    });
    if (!confirmed) return;
    setBusy(true);
    try {
      const doneParts = [];
      if (doPodman) {
        for (const nodeName of opts.podmanNodes) {
          await api('/api/execution/cleanup-node-conflicts', 'POST', {
            config: cfg,
            credentials: creds,
            node_name: nodeName,
            services: ['podman'],
            confirm_cluster: confirmed.confirm_cluster
          }, 120000);
        }
        doneParts.push('已卸载 Podman 并清理默认 CNI（' + opts.podmanNodes.join('、') + '）');
      }
      if (doMid) {
        await api('/api/execution/reset-machine-id', 'POST', {
          config: cfg,
          credentials: creds,
          nodes: opts.machineIdNodes,
          confirm_cluster: confirmed.confirm_cluster
        }, 120000);
        doneParts.push('已重建 machine-id（' + opts.machineIdNodes.join('、') + '）');
      }
      notice(doneParts.join('；') + '；正在复查节点状态…', 'success');
      await probeNodes();
    } catch (error) {
      notice('节点预清理失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  async function triggerCleanupIdleRuntime(nodeName, services, refreshFn, customCfg, customCreds) {
    if (!state.capability || !services || !services.length) return;
    const cfg = customCfg || pruneConfig();
    const creds = customCreds || collectCredentials();
    const clusterName = (cfg && cfg.settings && cfg.settings.CLUSTER_NAME) || '';
    if (!clusterName) { notice('请先填写集群名称后再执行受控清理。', 'error'); return; }
    const hasPodman = services.includes('podman');
    const hasHarbor = services.includes('harbor');
    const otherServices = services.filter((s) => s !== 'podman' && s !== 'harbor');
    const dialogItems = ['目标节点：' + nodeName];
    if (hasHarbor) dialogItems.push('将停止并清理本工具上次残留的受管 Harbor 与 Docker/containerd 运行目录（保留 /data 挂载与 fstab）');
    if (otherServices.length) dialogItems.push('将停止并禁用空闲运行时：' + otherServices.join('、'));
    if (hasPodman) dialogItems.push('将停止并卸载预装 Podman，并清理 /etc/cni/net.d/*podman*.conf* 默认配置');
    dialogItems.push('保护边界：绝不清理非受管 Harbor、已有 K8s 控制面、etcd 数据或非 Podman CNI 配置。');
    const confirmed = await openDestructiveDialog({
      mode: 'format',
      title: hasHarbor ? '确认清理本工具残留 Harbor' : (hasPodman && !otherServices.length ? '确认卸载预装 Podman' : '确认受控清理空闲运行时'),
      warning: '说明：仅处理节点上无 K8s/etcd 业务数据的空闲容器运行时、预装 Podman 或本工具受管 Harbor 残留；若后端核查发现任何硬性阻断将自动拒绝。',
      items: dialogItems,
      clusterName: clusterName,
      submitText: hasHarbor ? '确认清理残留 Harbor' : (hasPodman && !otherServices.length ? '确认卸载 Podman' : '确认清理'),
      buttonStyle: 'danger'
    });
    if (!confirmed) return;
    setBusy(true);
    try {
      await api('/api/execution/cleanup-node-conflicts', 'POST', {
        config: cfg,
        credentials: creds,
        node_name: nodeName,
        services: services,
        confirm_cluster: confirmed.confirm_cluster
      }, 120000);
      notice('节点 ' + nodeName + ' 受控清理（' + services.join('、') + '）已完成；正在复查节点状态…', 'success');
      if (typeof refreshFn === 'function') await refreshFn();
    } catch (error) {
      notice('受控清理失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  function syncExpandDeviceField() {
    const modeEl = $('expand-node-data-mode');
    const holder = $('expand-node-device-holder');
    const dataHolder = $('expand-node-data-holder');
    const nativeNote = $('expand-node-native-note');
    const mode = modeEl ? modeEl.value : 'native';
    if (holder) holder.hidden = ['format', 'provision'].indexOf(mode) < 0;
    if (dataHolder) dataHolder.hidden = mode === 'native';
    if (nativeNote) nativeNote.hidden = mode !== 'native';
  }
  function buildExpandProbeRequest() {
    const name = ($('expand-node-name').value || '').trim() || 'worker-new';
    const address = ($('expand-node-address').value || '').trim();
    const internal = ($('expand-node-internal').value || '').trim() || address;
    const user = ($('expand-node-user').value || '').trim() || 'root';
    const port = Number($('expand-node-port').value || 22);
    const arch = $('expand-node-arch').value;
    const osPkg = $('expand-node-os').value;
    const dataMode = $('expand-node-data-mode').value;
    const dataPath = dataMode === 'native' ? '/data' : (($('expand-node-data').value || '').trim() || '/data');
    const device = ($('expand-node-device') ? $('expand-node-device').value : '').trim();
    const sshPw = $('expand-node-ssh-password').value || '';
    const cluster = state.expandTarget || {};
    const cfg = clone(state.defaults);
    cfg.settings.CLUSTER_NAME = cluster.cluster_name || cfg.settings.CLUSTER_NAME;
    cfg.settings.COMPONENTS = 'k8s';
    cfg.settings.SSH_AUTH_MODE = cluster.ssh_auth_mode || cfg.settings.SSH_AUTH_MODE || 'bootstrap';
    if (cluster.ssh_key) cfg.settings.SSH_KEY = cluster.ssh_key;
    cfg.settings.ARTIFACT_FILE = cluster.artifact_file || suggestionPath() || cfg.settings.ARTIFACT_FILE;
    cfg.settings.NFS_MODE = 'none';
    cfg.settings.NTP_MODE = 'external';
    cfg.settings.NTP_SERVERS = 'pool.ntp.org';
    cfg.nodes = [{
      name: name, address: address, internal_address: internal, user: user, port: port,
      arch: arch, os: osPkg, roles: ['worker'], connection: 'ssh',
      data_path: dataPath, data_mode: dataMode,
      device: ['format', 'provision'].indexOf(dataMode) >= 0 ? device : '', password_env: ''
    }];
    const creds = {};
    if (sshPw) creds['node:' + name] = sshPw;
    return {cfg: cfg, creds: creds, name: name};
  }
  async function probeExpandWorker() {
    if (!state.capability || !state.expandTarget) { notice('请先选择一个可扩容的受管集群。', 'error'); return; }
    const req = buildExpandProbeRequest();
    if (!req.cfg.nodes[0].address) { notice('请先填写新 Worker 的 SSH 连接 IPv4 地址。', 'error'); return; }
    const box = $('expand-probe-result');
    setBusy(true); $('expand-status').textContent = '正在探测新 Worker…';
    if ($('probe-expand-worker')) $('probe-expand-worker').textContent = '探测中…';
    try {
      const res = await api('/api/execution/probe-nodes', 'POST', {config: req.cfg, credentials: req.creds}, 120000);
      const item = (res.nodes || [])[0];
      if (!item) { notice('未返回新 Worker 探测结果。', 'error'); return; }
      let autoSynced = [];
      if ((item.arch === 'amd64' || item.arch === 'arm64') && $('expand-node-arch').value !== item.arch) {
        $('expand-node-arch').value = item.arch;
        if (Array.isArray(item.conflicts)) item.conflicts = item.conflicts.filter((c) => c !== '实际架构与配置不一致');
        autoSynced.push('已自动校准架构：' + item.arch);
      }
      const allowedOs = Array.from($('expand-node-os').options).map((o) => o.value);
      if (item.os_package && allowedOs.includes(item.os_package) && $('expand-node-os').value !== item.os_package) {
        $('expand-node-os').value = item.os_package;
        if (Array.isArray(item.conflicts)) item.conflicts = item.conflicts.filter((c) => !/^(实际OS|需核对麒麟)/.test(c));
        autoSynced.push('已自动校准 OS：' + item.os_package);
      }
      if ((!item.conflicts || !item.conflicts.length) && item.status === 'collected_with_conflicts') item.status = 'passed';
      const hasIssue = Boolean((item.conflicts && item.conflicts.length) || item.status === 'failed');
      state.expandProbeBlocked = hasIssue;
      if (box) {
        box.replaceChildren();
        box.className = 'inline-probe-box' + (hasIssue ? ' has-issue' : '');
        const rootText = item.root_mount && item.root_mount.avail ? (' · 根盘 / 可用 ' + item.root_mount.avail) : '';
        box.append(el('strong', '新 Worker 探测：' + (item.hostname || req.name) + ' · ' + (item.arch || '-') + ' · ' + (item.os_package || '-') + rootText));
        if (item.disks && item.disks.length) {
          const sug = el('div', null, 'disk-suggestions');
          sug.append(el('span', '候选空盘：', 'small-label'));
          item.disks.forEach((d) => {
            const btn = el('button', d.device + ' (' + d.size + ')', 'disk-chip');
            btn.type = 'button';
            btn.addEventListener('click', () => {
              $('expand-node-data-mode').value = 'provision';
              syncExpandDeviceField();
              if ($('expand-node-device')) $('expand-node-device').value = d.device;
            });
            sug.append(btn);
          });
          box.append(sug);
        }
        const mounts = (item.existing_mounts || []).map((m) => m.target + '(' + m.fstype + ', 可用 ' + m.avail + ')').join('、');
        if (mounts) box.append(el('span', '已有挂载：' + mounts));
        autoSynced.forEach((m) => box.append(el('span', '✓ ' + m, 'probe-auto-fixed')));
        (item.capacity_warnings || []).forEach((w) => box.append(el('span', '容量提示：' + w, 'probe-capacity-warn')));
        if (hasIssue) box.append(el('span', '阻断/冲突：' + ((item.conflicts && item.conflicts.length) ? item.conflicts.join('；') : (item.error_summary || '探测失败'))));
        if (item.cleanable_services && item.cleanable_services.length) {
          const cleanBtn = el('button', formatCleanupButtonLabel(item.cleanable_services), 'button danger compact cleanup-runtime-btn');
          cleanBtn.type = 'button';
          cleanBtn.addEventListener('click', () => triggerCleanupIdleRuntime(req.name, item.cleanable_services, probeExpandWorker, req.cfg, req.creds));
          const actRow = el('div', null, 'probe-inline-actions');
          actRow.append(cleanBtn);
          box.append(actRow);
        }
        box.hidden = false;
      }
      notice(item.status === 'failed' ? '新 Worker 探测失败，请检查 SSH 与网络。' : '新 Worker 探测完成。', item.status === 'failed' ? 'error' : 'success');
    } catch (error) {
      notice('探测新 Worker 失败：' + error.message, 'error');
    } finally {
      $('expand-status').textContent = '';
      if ($('probe-expand-worker')) $('probe-expand-worker').textContent = '探测新 Worker';
      setBusy(false);
    }
  }
  async function submitExpandWorkers() {
    if (!state.capability || !state.expandTarget) { notice('请先选择一个可扩容的受管集群。', 'error'); return; }
    const name = ($('expand-node-name').value || '').trim();
    const address = ($('expand-node-address').value || '').trim();
    const internal = ($('expand-node-internal').value || '').trim() || address;
    const user = ($('expand-node-user').value || '').trim() || 'root';
    const port = Number($('expand-node-port').value || 22);
    const arch = $('expand-node-arch').value;
    const osPkg = $('expand-node-os').value;
    const dataMode = $('expand-node-data-mode').value;
    const dataPath = dataMode === 'native' ? '/data' : (($('expand-node-data').value || '').trim() || '/data');
    const device = ($('expand-node-device') ? $('expand-node-device').value : '').trim();
    const sshPw = $('expand-node-ssh-password').value || '';
    const harborPw = $('expand-node-harbor-password').value || '';
    if (!name || !address) { notice('请填写新 Worker 节点名称和 IPv4 地址。', 'error'); return; }
    if (dataMode === 'format' && !device) { notice('选择 format 数据策略时必须填写整盘设备路径（如 /dev/sdb）。', 'error'); return; }
    let confirmCluster = '';
    if (['format', 'auto', 'provision'].indexOf(dataMode) >= 0) {
      const confirmed = await openDestructiveDialog({
        mode: 'format',
        title: '确认新增 Worker 磁盘初始化风险',
        warning: '高风险警告：新增 Worker 使用了 ' + dataMode + ' 策略，若命中格式化将擦除目标空盘全部数据并写入 /etc/fstab。',
        items: ['节点 ' + name + ' (' + address + ')：策略=' + dataMode + '，设备=' + (device || '自动探测单空盘') + '，挂载路径=' + dataPath],
        clusterName: state.expandTarget.cluster_name,
        submitText: '确认并提交扩容',
        buttonStyle: 'danger'
      });
      if (!confirmed) return;
      confirmCluster = confirmed.confirm_cluster;
    }
    const credentials = {};
    if (sshPw) credentials['node:' + name] = sshPw;
    const isExtAuth = state.expandTarget.registry_mode === 'external-registry' && Boolean(String(state.expandTarget.registry_username || '').trim());
    if (isExtAuth) {
      if (!harborPw) { notice('已配置外部仓库账号，扩容 Worker 必须填写仓库密码。', 'error'); return; }
      credentials.harbor = harborPw;
    } else if (state.expandTarget.components !== 'k8s' && !isExternalRegistryMode(state.expandTarget.registry_mode)) {
      credentials.harbor = harborPw || defaultHarborPassword();
    }
    const newNode = {
      name: name, address: address, internal_address: internal, user: user, port: port,
      arch: arch, os: osPkg, roles: ['worker'], connection: 'ssh',
      data_path: dataPath, data_mode: dataMode, device: ['format', 'provision'].indexOf(dataMode) >= 0 ? device : '', password_env: ''
    };
    setBusy(true); $('expand-status').textContent = '正在提交 Worker 扩容任务…';
    try {
      const payload = {
        request_id: randomUuid(),
        cluster_name: state.expandTarget.cluster_name,
        state_dir: state.expandTarget.state_dir,
        new_nodes: [newNode],
        credentials: credentials,
        debug: debugEnabled()
      };
      if (confirmCluster) payload.confirm_cluster = confirmCluster;
      const job = await api('/api/execution/expand-workers', 'POST', payload);
      $('expand-node-ssh-password').value = '';
      $('expand-node-harbor-password').value = isExtAuth ? '' : defaultHarborPassword();
      state.job = job; state.offset = 0; state.log = '';
      setWorkspace('deploy'); goStep(3);
      await refreshJobs(); await refreshClusters();
      notice('Worker 扩容任务已提交；请在当前控制台查看实时进度与台账同步。', 'success');
    } catch (error) {
      notice('提交 Worker 扩容失败：' + error.message, 'error');
    } finally { $('expand-status').textContent = ''; setBusy(false); }
  }
  function debugEnabled() {
    const toggle = $('execution-debug');
    return Boolean(toggle && toggle.checked);
  }
  function syncButtons() {
    const executable = Boolean(state.capability && !state.capability.recovery_required && masterValid() && harborRoleValid());
    const activeJob = (state.jobs || []).some((item) => ['queued', 'running', 'stop_requested'].indexOf(item.state) >= 0)
      || Boolean(state.job && ['queued', 'running', 'stop_requested'].indexOf(state.job.state) >= 0);
    const canProbe = Boolean(state.capability && state.config && state.config.nodes.length);
    if ($('probe-nodes')) $('probe-nodes').disabled = state.busy || !canProbe;
    if ($('sticky-probe-nodes')) $('sticky-probe-nodes').disabled = state.busy || !canProbe;
    if ($('refresh-clusters')) $('refresh-clusters').disabled = state.busy || !state.capability;
    if ($('probe-expand-worker')) $('probe-expand-worker').disabled = state.busy || !state.capability || activeJob || !state.expandTarget || !state.expandTarget.expandable || Boolean(state.capability && state.capability.recovery_required);
    if ($('submit-expand-workers')) {
      $('submit-expand-workers').disabled = state.busy || !state.capability || activeJob || !state.expandTarget || !state.expandTarget.expandable || Boolean(state.capability && state.capability.recovery_required) || state.expandProbeBlocked;
      $('submit-expand-workers').title = state.expandProbeBlocked ? '新 Worker 探测存在未解决阻断/冲突，请先清理或修改配置后重新探测' : '';
    }
    if ($('next-step-2')) $('next-step-2').disabled = state.busy || !masterValid() || !harborRoleValid();
    if ($('next-step-3')) $('next-step-3').disabled = state.busy || !masterValid() || !harborRoleValid() || state.validatedGeneration !== state.generation;
    if ($('start-deploy-direct')) $('start-deploy-direct').disabled = state.busy || !executable || activeJob;
    if ($('download-ledger')) $('download-ledger').disabled = state.busy || !state.capability;
    if ($('view-ledger-html')) $('view-ledger-html').disabled = state.busy || !state.capability;
    if ($('clusters-download-ledger')) $('clusters-download-ledger').disabled = state.busy || !state.capability;
    if ($('clusters-view-ledger-html')) $('clusters-view-ledger-html').disabled = state.busy || !state.capability;
    if ($('clear-recovery')) $('clear-recovery').disabled = state.busy || !state.capability || activeJob;
    const resumeTarget = findResumableJob();
    const jobRecoverable = Boolean(resumeTarget || (state.job && ['failed', 'stopped', 'interrupted'].indexOf(state.job.state) >= 0));
    const resumable = Boolean(resumeTarget);
    const useCurrentResumeConfig = !($('resume-use-current-config') && !$('resume-use-current-config').checked);
    const resumeConfigReady = !useCurrentResumeConfig || (masterValid() && harborRoleValid());
    const resumeReasons = [];
    if (Boolean(state.capability && state.capability.recovery_required)) resumeReasons.push('上次执行器异常中断，请先点击顶部「解除恢复锁」');
    if (!resumeConfigReady) resumeReasons.push('当前表单节点拓扑校验未通过（Master 须为奇数且与仓库角色匹配），请先修正或取消勾选「使用当前表单配置续跑」');
    if (activeJob) resumeReasons.push('当前已有任务运行中，请等待结束或先停止');
    if ($('resume-use-current-config')) $('resume-use-current-config').disabled = state.busy || !state.capability || activeJob || !resumable;
    if ($('resume-from-step')) $('resume-from-step').disabled = state.busy || !state.capability || activeJob || !resumable;
    if ($('resume-job')) {
      $('resume-job').disabled = state.busy || !state.capability || Boolean(state.capability && state.capability.recovery_required) || !resumeConfigReady || activeJob || !resumable;
      $('resume-job').title = resumeReasons.join('；');
    }
    const clearTarget = resumeTarget || state.job;
    if ($('clear-claim')) {
      $('clear-claim').disabled = state.busy || !state.capability || activeJob || !jobRecoverable || !(clearTarget && clearTarget.cluster_name);
      $('clear-claim').title = activeJob ? '当前已有任务运行中' : '仅当尚未安装 Harbor/K8s 组件时可清理占位；已进入安装阶段请改用「强制全量清场 (reset --all)」';
    }
    if ($('reset-nodes-stateless')) {
      $('reset-nodes-stateless').disabled = state.busy || !state.capability || activeJob || !(state.config && state.config.nodes && state.config.nodes.length);
    }
    if ($('job-recovery-reason')) {
      if (resumable && resumeReasons.length) {
        $('job-recovery-reason').textContent = '当前续跑按钮已锁定：' + resumeReasons.join('；') + '。';
        $('job-recovery-reason').hidden = false;
      } else {
        $('job-recovery-reason').textContent = '';
        $('job-recovery-reason').hidden = true;
      }
    }

    if ($('add-node')) $('add-node').disabled = state.busy || !state.config || state.config.nodes.length >= 32;
    if ($('preset-single')) $('preset-single').disabled = state.busy;
    if ($('preset-ha')) $('preset-ha').disabled = state.busy;
    if ($('preset-harbor')) $('preset-harbor').disabled = state.busy;
    if ($('preset-k8s-only')) $('preset-k8s-only').disabled = state.busy;
    if ($('use-package-artifact')) $('use-package-artifact').disabled = state.busy || !suggestionPath();
    const components = state.config && state.config.settings ? state.config.settings.COMPONENTS : 'all';
    if ($('stage-prepare')) $('stage-prepare').disabled = state.busy || !executable || activeJob;
    if ($('stage-harbor')) $('stage-harbor').disabled = state.busy || !executable || activeJob || !harborEnabled() || isExternalRegistryMode();
    if ($('stage-k8s')) $('stage-k8s').disabled = state.busy || !executable || activeJob || components === 'harbor';
    const stoppable = state.job && ['queued', 'running'].indexOf(state.job.state) >= 0;
    if ($('stop-current-job')) $('stop-current-job').disabled = state.busy || !executable || !stoppable;
  }
  function suggestionPath() {
    const item = state.suggestions && state.suggestions.artifact_file;
    return item && typeof item.value === 'string' ? item.value : '';
  }
  function findResumableJob(preferClusterName) {
    const targetCluster = preferClusterName
      || (state.job && state.job.cluster_name)
      || (state.config && state.config.settings && state.config.settings.CLUSTER_NAME)
      || '';
    return logic.findResumableJob(state.jobs, preferClusterName ? null : state.job, targetCluster);
  }
  async function startDeployDirect() {
    return submitStage('all');
  }
  async function startStage(stage) {
    return submitStage(stage);
  }
  async function submitStage(stage) {
    if (!state.capability) { notice('执行器未启用，不能直接安装。', 'error'); return; }
    const labels = {all: '一键全量安装', prepare: '前置检查与免密', harbor: '部署仓库 (Harbor)', k8s: '部署集群 (K8s)'};
    if (stage === 'harbor' && !harborEnabled()) { notice('Harbor 未启用，不能执行 Harbor 阶段。', 'error'); return; }
    if (stage === 'k8s' && state.config.settings.COMPONENTS === 'harbor') { notice('组件范围仅为 Harbor，不能执行 K8s 阶段。', 'error'); return; }
    const curCluster = (state.config && state.config.settings && state.config.settings.CLUSTER_NAME) || '';
    const existingFailed = curCluster ? findResumableJob(curCluster) : null;
    if (existingFailed) {
      let autoFrom = '';
      if (stage === 'prepare') autoFrom = 'prepare';
      else if (stage === 'harbor') autoFrom = existingFailed.prepare_succeeded ? 'harbor-install' : 'prepare';
      else if (stage === 'k8s') autoFrom = existingFailed.prepare_succeeded ? 'k8s-install' : 'prepare';
      return resumeCurrentJob({
        targetJob: existingFailed,
        overrideFromStep: autoFrom,
        overrideUseCurrent: true,
      });
    }
    if (stage !== 'prepare') {
      if (registryMode() === 'external-registry') {
        const parsedExt = logic.parseExternalRegistryUrl(state.config.settings.EXTERNAL_REGISTRY_URL || '');
        if (!parsedExt.valid) {
          goStep(1);
          notice('安装提交失败：' + parsedExt.error, 'error');
          return;
        }
        const hasExtUser = Boolean(String(state.config.settings.REGISTRY_USERNAME || '').trim());
        const extPw = state.credentials.harbor || '';
        if (hasExtUser && !extPw) {
          goStep(1);
          notice('安装提交失败：已填写外部仓库账号，请在第 1 步填写仅内存密码。', 'error');
          return;
        }
        if (!hasExtUser && extPw) {
          goStep(1);
          notice('安装提交失败：外部仓库账号为空（匿名模式），请清空仓库密码或补全账号。', 'error');
          return;
        }
      } else if (harborManaged() && !isExternalRegistryMode()) {
        const harborPw = state.credentials.harbor || defaultHarborPassword();
        if (!/^[A-Za-z0-9.!_@%+=:-]{12,128}$/.test(harborPw)) {
          goStep(1);
          notice('安装提交失败：Harbor admin 密码需 12–128 位，仅支持字母、数字及 .!_@%+=:-，请在第 1 步修改。', 'error');
          return;
        }
      }
    }
    const config = pruneConfig();
    setBusy(true); $('direct-status').textContent = '正在校验配置（' + labels[stage] + '）…';
    try {
      const validation = await api('/api/validate', 'POST', {config: config});
      if (!validation || !validation.valid) throw new Error('配置校验未通过，请先回到第 2 步修正。');
      $('direct-status').textContent = '正在生成执行摘要…';
      const preview = await api('/api/jobs/preview', 'POST', {config: config, stage: stage});
      let confirmCluster = '';
      if (preview.storage_confirmation && preview.storage_confirmation.required) {
        setBusy(false); $('direct-status').textContent = '';
        const confirmed = await openDestructiveDialog({
          mode: 'format',
          title: '确认磁盘初始化与格式化风险',
          warning: '高风险警告：以下节点配置了新建挂载/格式化（provision/format/auto）存储策略，执行 prepare 阶段将对空盘重新分区、写入 /etc/fstab 并格式化（不可逆清除数据）。',
          items: (preview.storage_confirmation.nodes || []).map((n) => (
            n.name + ' (' + n.address + ')：策略=' + n.data_mode + '，设备=' + (n.device || '自动探测单空盘') + '，挂载=' + n.data_path
          )),
          clusterName: preview.storage_confirmation.cluster_name,
          submitText: '确认风险并开始安装',
          buttonStyle: 'danger'
        });
        if (!confirmed) return;
        confirmCluster = confirmed.confirm_cluster;
        setBusy(true);
      }
      const allCredentials = collectCredentials();
      const requiredKeys = new Set((preview.required_credentials || []).map((item) => item.key));
      const credentials = {};
      Object.keys(allCredentials).forEach((key) => { if (requiredKeys.has(key)) credentials[key] = allCredentials[key]; });
      const missing = (preview.required_credentials || []).filter((item) => item.required && !credentials[item.key]);
      if (missing.length) {
        goStep(1);
        throw new Error('缺少凭据：' + missing.map((item) => item.label).join('、') + '；请填写后重试。');
      }
      $('direct-status').textContent = '正在提交后台任务…';
      const requestId = randomUuid();
      const jobPayload = {request_id: requestId, plan_id: preview.plan_id,
        config_sha256: preview.config_sha256, acknowledged: true, credentials: credentials, debug: debugEnabled(), stage: stage};
      if (confirmCluster) jobPayload.confirm_cluster = confirmCluster;
      const job = await api('/api/jobs', 'POST', jobPayload);
      state.job = job; state.offset = 0; state.log = ''; setWorkspace('deploy'); goStep(3); await refreshJobs();
      notice(labels[stage] + '任务已提交；关闭页面不会停止任务。', 'success');
    } catch (error) {
      notice('安装提交失败：' + error.message, 'error');
    } finally {
      $('direct-status').textContent = ''; setBusy(false);
    }
  }
  async function stopCurrentJob() {
    if (!state.job || ['queued', 'running'].indexOf(state.job.state) < 0) return;
    try {
      await api('/api/jobs/' + encodeURIComponent(state.job.id) + '/stop', 'POST', {});
      notice('已在阶段边界请求停止；不会回滚已完成操作。', 'success');
      await refreshJobs();
    } catch (error) { notice('停止请求失败：' + error.message, 'error'); }
  }
  function jobScope(job) {
    const s = (state.config && state.config.settings) || {};
    return {
      components: (job && job.components) || s.COMPONENTS || 'all',
      registryMode: (job && job.registry_mode) || s.REGISTRY_MODE || 'harbor'
    };
  }
  function stageApplicable(stageId, comp, regMode) {
    const harborOnlySkip = new Set(['k8s-install', 'node-images-verify', 'cluster-verify']);
    const harborStages = new Set(['harbor-install', 'harbor-projects', 'images-import']);
    if (comp === 'harbor' && harborOnlySkip.has(stageId)) return false;
    if (comp === 'k8s' && harborStages.has(stageId)) return false;
    if (regMode === 'external-registry' && (stageId === 'harbor-install' || stageId === 'harbor-projects')) return false;
    return true;
  }
  function renderStageProgress() {
    const labels = {prepare: '前置检查', harbor: 'Harbor', k8s: 'K8s'};
    const order = ['prepare', 'harbor', 'k8s'];
    const badges = {};
    document.querySelectorAll('[data-stage-badge]').forEach((badge) => { badges[badge.dataset.stageBadge] = badge; });
    const set = (stage, status, text) => {
      const badge = badges[stage]; if (!badge) return;
      badge.className = 'stage-badge ' + status; badge.textContent = labels[stage] + '：' + text;
    };
    order.forEach((stage) => set(stage, 'pending', '未开始'));
    if (!state.job) return;
    const scope = jobScope(state.job);
    const skipHarbor = scope.components === 'k8s' || scope.registryMode === 'external-registry';
    const skipK8s = scope.components === 'harbor';
    const requested = state.job.stage || 'all';
    const stateName = state.job.state;
    const active = ['queued', 'running', 'stop_requested'].indexOf(stateName) >= 0;
    const failed = ['failed', 'interrupted'].indexOf(stateName) >= 0;
    const stopped = stateName === 'stopped';
    const done = stateName === 'succeeded';
    if (requested === 'add-workers') {
      set('prepare', 'done', '复用原集群');
      set('harbor', skipHarbor ? 'skipped' : 'done', skipHarbor ? '外部仓库' : '按需补推');
      if (done) set('k8s', 'done', '扩容完成');
      else if (failed) set('k8s', 'failed', '扩容失败');
      else if (stopped) set('k8s', 'stopped', '已停止');
      else if (active) set('k8s', 'running', '扩容中');
      return;
    }
    if (requested === 'reset') {
      if (state.job.reset_all) {
        set('prepare', 'done', '保留系统盘/挂载');
        const hState = done ? 'done' : (failed ? 'failed' : (stopped ? 'stopped' : (active ? 'running' : 'pending')));
        const hText = done ? '已清理 Harbor/CRI' : (failed ? '清理失败' : (stopped ? '已停止' : (active ? '清理中' : '待清理')));
        set('harbor', skipHarbor ? 'skipped' : hState, skipHarbor ? '外部仓库' : hText);
        if (done) set('k8s', 'done', '全量清理完成');
        else if (failed) set('k8s', 'failed', '全量清理失败');
        else if (stopped) set('k8s', 'stopped', '已停止');
        else if (active) set('k8s', 'running', '全量清理中');
        return;
      }
      set('prepare', 'done', '保留底座');
      set('harbor', skipHarbor ? 'skipped' : 'done', skipHarbor ? '外部仓库' : '保留仓库');
      if (done) set('k8s', 'done', '已重置 K8s');
      else if (failed) set('k8s', 'failed', '重置失败');
      else if (stopped) set('k8s', 'stopped', '已停止');
      else if (active) set('k8s', 'running', '重置中');
      return;
    }
    if (requested === 'redeploy') {
      set('prepare', 'done', '复用基础环境');
      set('harbor', skipHarbor ? 'skipped' : 'done', skipHarbor ? '外部仓库' : '复用仓库');
      if (done) set('k8s', 'done', '重装完成');
      else if (failed) set('k8s', 'failed', '重装失败');
      else if (stopped) set('k8s', 'stopped', '已停止');
      else if (active) set('k8s', 'running', '重装中');
      return;
    }
    if (requested === 'all' || requested === 'resume') {
      const statusToken = done ? ['done', '已完成'] : (failed ? ['failed', '失败'] : (stopped ? ['stopped', '已停止'] : (active ? ['running', '运行中'] : ['pending', '未开始'])));
      set('prepare', statusToken[0], statusToken[1]);
      if (skipHarbor) set('harbor', 'skipped', '已跳过（外部仓库）');
      else set('harbor', statusToken[0], statusToken[1]);
      if (skipK8s) set('k8s', 'skipped', '已跳过（仅仓库）');
      else set('k8s', statusToken[0], statusToken[1]);
      return;
    }
    const index = order.indexOf(requested);
    order.forEach((stage, position) => {
      if (stage === 'harbor' && skipHarbor) { set('harbor', 'skipped', '已跳过'); return; }
      if (stage === 'k8s' && skipK8s) { set('k8s', 'skipped', '已跳过'); return; }
      if (position < index) set(stage, 'done', '已完成');
      else if (position > index) set(stage, 'pending', '未开始');
      else if (done) set(stage, 'done', '已完成');
      else if (failed) set(stage, 'failed', '失败');
      else if (stopped) set(stage, 'stopped', '已停止');
      else if (active) set(stage, 'running', '运行中');
    });
  }
  function renderWorkflowTimeline() {
    const host = $('workflow-stage-timeline');
    const hint = $('timeline-scope-hint');
    if (!host) return;
    host.replaceChildren();
    if (!state.job) {
      if (hint) hint.textContent = '';
      host.append(el('p', '选择任务后展示阶段进展。', 'empty-state'));
      return;
    }
    const scope = jobScope(state.job);
    if (hint) hint.textContent = scope.components + ' · ' + scope.registryMode;
    const wf = state.job.workflow_stages || {};
    RESUMABLE_STEPS.forEach((pair) => {
      const id = pair[0];
      const applicable = stageApplicable(id, scope.components, scope.registryMode);
      const rawState = wf[id];
      let cls = 'pending';
      let badgeText = '待执行';
      if (!applicable) {
        cls = 'skipped';
        badgeText = '跳过';
      } else if (rawState === 'succeeded') {
        cls = 'succeeded'; badgeText = '完成';
      } else if (rawState === 'running') {
        cls = 'running'; badgeText = '运行中';
      } else if (rawState === 'failed' || rawState === 'interrupted') {
        cls = 'failed'; badgeText = '失败';
      } else if (state.job.state === 'succeeded') {
        cls = 'succeeded'; badgeText = '完成';
      }
      const item = el('div', null, 'wf-step ' + cls);
      item.append(el('span', pair[1], 'wf-step-name'), el('span', badgeText, 'wf-step-state'));
      host.append(item);
    });
  }
  function classifyLogLine(line) {
    if (/(\[ERROR\]|error:|FAILED!|FATAL|退出码 [1-9]|状态=failed)/i.test(line)) return 'log-error';
    if (/(\[WARN\]|WARNING|警告)/i.test(line)) return 'log-warn';
    if (/(\[OK\]|\[完成\]|\[检查完成\].*passed|succeeded)/i.test(line)) return 'log-ok';
    if (/^(\[阶段|\[进行中\]|交付结果：)/.test(line)) return 'log-stage';
    if (/\[DEBUG\]/i.test(line)) return 'log-debug';
    return '';
  }
  function renderLogLines() {
    const box = $('job-log');
    if (!box) return;
    const text = (state.log || '').slice(-200000);
    const lines = text ? text.split(/\r?\n/) : [];
    const frag = document.createDocumentFragment();
    let shown = 0;
    lines.forEach((line) => {
      const cls = classifyLogLine(line);
      if (state.logFilter === 'issues' && cls !== 'log-error' && cls !== 'log-warn' && cls !== 'log-stage') return;
      frag.append(el('div', line || ' ', 'log-line' + (cls ? ' ' + cls : '')));
      shown += 1;
    });
    if (!shown) {
      frag.append(el('div', state.logFilter === 'issues' ? '（当前日志中暂无异常/警告或阶段标记行）' : '等待任务日志输出…', 'log-line log-debug'));
    }
    box.replaceChildren(frag);
    box.classList.toggle('expanded', state.logExpanded);
    if (state.logAutoScroll) box.scrollTop = box.scrollHeight;
  }
  function renderTroubleshootingGuide() {
    const host = $('job-troubleshoot-box');
    if (!host) return;
    const guide = logic.buildTroubleshootingGuide(state.job, state.log);
    if (!guide) {
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    host.hidden = false;
    host.className = 'job-troubleshoot-box' + (state.job && state.job.state === 'stopped' ? ' is-stopped' : '');
    host.replaceChildren();

    const head = el('div', null, 'troubleshoot-head');
    const titleWrap = el('div', null, 'troubleshoot-title-wrap');
    titleWrap.append(el('strong', guide.title), el('span', '阶段：' + guide.stageLabel, 'status-chip invalid'));
    const quickBtn = el('button', '仅看异常与阶段', 'button quiet compact');
    quickBtn.type = 'button';
    quickBtn.addEventListener('click', () => {
      state.logFilter = 'issues';
      document.querySelectorAll('.log-filter-btn').forEach((b) => b.classList.toggle('active', b.dataset.logFilter === 'issues'));
      renderLogLines();
      if ($('job-log')) $('job-log').scrollIntoView({behavior: 'smooth', block: 'nearest'});
    });
    head.append(titleWrap, quickBtn);

    const children = [head];
    const directBox = el('div', null, 'troubleshoot-direct');
    directBox.append(el('strong', '直接报错原因与日志定位', 'troubleshoot-col-title'));
    if (guide.directErrors && guide.directErrors.length) {
      const errList = el('ul', null, 'troubleshoot-error-lines');
      guide.directErrors.forEach((line) => errList.append(el('li', line)));
      directBox.append(errList);
    } else {
      directBox.append(el('div', '请点击右上角「仅看异常与阶段」或复制下方日志命令查看详细报错。', 'small-label'));
    }
    if (guide.directHints && guide.directHints.length) {
      guide.directHints.forEach((hint) => directBox.append(el('div', '修复提示：' + hint, 'troubleshoot-hint-line')));
    }
    if (guide.inspectCommand) {
      const cmdRow = el('div', null, 'troubleshoot-cmd-row');
      cmdRow.append(el('span', '查看完整日志：', 'small-label'), el('code', guide.inspectCommand, 'cli-takeover-cmd'));
      const copyCmdBtn = el('button', '复制查看命令', 'button secondary compact');
      copyCmdBtn.type = 'button';
      copyCmdBtn.addEventListener('click', async () => {
        try {
          await copyTextToClipboard(guide.inspectCommand);
          notice('已复制日志查看命令到剪贴板。', 'success');
        } catch (error) {
          notice('复制命令失败：' + error.message, 'error');
        }
      });
      cmdRow.append(copyCmdBtn);
      if (guide.inspectPath && state.capability) {
        const viewLogBtn = el('button', '展开完整日志 (120行)', 'button primary compact');
        viewLogBtn.type = 'button';
        const autoSummaryBox = el('div', null, 'inline-probe-box has-issue');
        autoSummaryBox.hidden = true;
        const logViewer = el('div', null, 'inline-probe-box');
        logViewer.hidden = true;
        const cacheKey = (state.job && state.job.id ? state.job.id : '') + ':' + guide.inspectPath;
        const renderLogSummary = (res) => {
          const files = Array.isArray(res && res.files) ? res.files : [];
          const picked = files.find((f) => f && f.summary) || files[0];
          if (picked && picked.summary) {
            autoSummaryBox.replaceChildren();
            autoSummaryBox.append(el('strong', '最后报错日志摘要（' + picked.name + '）：'));
            const pre = el('pre', picked.summary, 'log-output');
            pre.style.maxHeight = '220px';
            pre.style.overflow = 'auto';
            autoSummaryBox.append(pre);
            autoSummaryBox.hidden = false;
          } else if (guide.fallbackTailLines && guide.fallbackTailLines.length) {
            autoSummaryBox.replaceChildren();
            autoSummaryBox.append(el('strong', '主日志最后关键输出（已自动过滤 SSH Banner）：'));
            const pre = el('pre', guide.fallbackTailLines.join('\n'), 'log-output');
            pre.style.maxHeight = '220px';
            pre.style.overflow = 'auto';
            autoSummaryBox.append(pre);
            autoSummaryBox.hidden = false;
          }
        };
        const renderFullLogs = (res) => {
          logViewer.replaceChildren();
          const files = Array.isArray(res && res.files) ? res.files : [];
          if (!files.length) {
            if (guide.fallbackTailLines && guide.fallbackTailLines.length) {
              logViewer.append(el('strong', '无独立子日志文件，以下为主日志末尾输出：'));
              const pre = el('pre', guide.fallbackTailLines.join('\n'), 'log-output');
              pre.style.maxHeight = '260px';
              pre.style.overflow = 'auto';
              logViewer.append(pre);
            } else {
              logViewer.append(el('span', '该目录下暂无 .log 文件：' + (res && res.path || guide.inspectPath)));
            }
          } else {
            files.forEach((f) => {
              logViewer.append(el('strong', f.name + '（' + f.size + ' 字节，最近 120 行）'));
              const pre = el('pre', f.content || '(空文件)', 'log-output');
              pre.style.maxHeight = '260px';
              pre.style.overflow = 'auto';
              logViewer.append(pre);
            });
          }
        };
        state.inspectLogCache = state.inspectLogCache || {};
        if (state.inspectLogCache[cacheKey]) {
          renderLogSummary(state.inspectLogCache[cacheKey]);
        } else if (state.job && state.job.state === 'failed') {
          state.inspectLogCache[cacheKey] = { loading: true };
          api('/api/execution/inspect-log', 'POST', { path: guide.inspectPath, lines: 120 }, 15000)
            .then((res) => {
              state.inspectLogCache[cacheKey] = res;
              renderLogSummary(res);
            })
            .catch(() => { delete state.inspectLogCache[cacheKey]; });
        }
        viewLogBtn.addEventListener('click', async () => {
          if (!logViewer.hidden) {
            logViewer.hidden = true;
            viewLogBtn.textContent = '展开完整日志 (120行)';
            return;
          }
          viewLogBtn.disabled = true;
          viewLogBtn.textContent = '读取中…';
          try {
            const cached = state.inspectLogCache[cacheKey];
            const res = (cached && !cached.loading)
              ? cached
              : await api('/api/execution/inspect-log', 'POST', { path: guide.inspectPath, lines: 120 }, 15000);
            state.inspectLogCache[cacheKey] = res;
            renderLogSummary(res);
            renderFullLogs(res);
            logViewer.hidden = false;
            viewLogBtn.textContent = '收起完整日志';
          } catch (error) {
            notice('在线读取日志失败：' + error.message, 'error');
            viewLogBtn.textContent = '展开完整日志 (120行)';
          } finally {
            viewLogBtn.disabled = false;
          }
        });
        cmdRow.append(viewLogBtn);
        directBox.append(autoSummaryBox, cmdRow, logViewer);
      } else {
        directBox.append(cmdRow);
      }
    }
    children.push(directBox);
    host.append.apply(host, children);
  }
  async function refreshJobs() {
    if (!state.capability) return;
    try {
      const response = await api('/api/jobs');
      state.jobs = response.jobs || [];
      const previous = state.job ? state.job.id : null;
      if (state.job) state.job = state.jobs.find((item) => item.id === state.job.id) || state.job;
      else state.job = state.jobs.find((item) => ['queued', 'running', 'stop_requested'].indexOf(item.state) >= 0) || state.jobs[0] || null;
      if (state.job && state.job.id !== previous) { state.offset = 0; state.log = ''; }
      renderJobs();
      if (state.job) await readJob(state.job.id);
      schedulePoll();
    } catch (error) {
      if ($('job-observation')) $('job-observation').textContent = '读取任务失败：' + error.message;
    }
  }
  function schedulePoll() {
    clearTimeout(state.poll);
    if (!state.job || !state.capability) return;
    if (['queued', 'running', 'stop_requested'].indexOf(state.job.state) >= 0) {
      state.poll = setTimeout(refreshJobs, 2500);
    }
  }
  function renderJobs() {
    const area = $('job-list'); if (!area) return;
    area.replaceChildren();
    if (!state.jobs.length) {
      area.append(el('p', '尚无任务。', 'empty-state'));
      $('job-detail').hidden = true;
      if ($('job-detail-empty')) $('job-detail-empty').hidden = false;
      renderStageProgress(); renderWorkflowTimeline(); syncButtons();
      return;
    }
    const stageLabelMap = {'add-workers': '扩容 Worker', reset: '重置 K8s 集群', redeploy: '重新部署 K8s', resume: '断点续跑', all: '全量交付'};
    const stageLabelFor = (j) => (j && j.stage === 'reset' && j.reset_all) ? '全量清理 (reset --all)' : (stageLabelMap[j && j.stage] || (j && j.stage) || 'all');
    state.jobs.slice(0, 10).forEach((job) => {
      const button = el('button', '', 'job-item' + (state.job && state.job.id === job.id ? ' active' : ''));
      button.type = 'button';
      const top = el('div', null, 'job-item-top');
      top.append(el('strong', (job.cluster_name || 'cluster') + ' · ' + stageLabelFor(job)));
      const stChipCls = job.state === 'succeeded' ? 'valid' : (['failed', 'interrupted'].indexOf(job.state) >= 0 ? 'invalid' : 'neutral');
      top.append(el('span', job.state, 'status-chip ' + stChipCls));
      button.append(top, el('small', (job.components || 'all') + ' · ' + String(job.id).slice(0, 8)));
      button.addEventListener('click', () => { state.job = job; state.offset = 0; state.log = ''; renderJobs(); readJob(job.id); });
      area.append(button);
    });
    $('job-detail').hidden = !state.job;
    if ($('job-detail-empty')) $('job-detail-empty').hidden = Boolean(state.job);
    if (state.job) {
      const stageLabel = stageLabelFor(state.job);
      $('job-heading').textContent = (state.job.cluster_name ? state.job.cluster_name + ' · ' : '') + '任务 ' + state.job.state + ' · ' + stageLabel;
      const locParts = [];
      if (state.job.runs_dir) locParts.push('运行日志：' + state.job.runs_dir);
      if (state.job.ledger_dir) locParts.push('最新台账：' + state.job.ledger_dir);
      const locSuffix = locParts.length ? (' · ' + locParts.join(' · ')) : '';
      $('job-summary').textContent = 'ID：' + state.job.id + ' · 创建：' + state.job.created_at + ' · ' + (state.job.message || '') + locSuffix;
      const recBox = $('job-recovery-actions');
      if (recBox) {
        const resumeTarget = findResumableJob();
        const resumable = Boolean(resumeTarget);
        recBox.hidden = !resumable;
        const fromSel = $('resume-from-step');
        if (fromSel && resumable) {
          if (state.resumeJobId !== resumeTarget.id || !fromSel.options.length) {
            state.resumeJobId = resumeTarget.id;
            fromSel.replaceChildren();
            const autoOpt = el('option', '自动从首个未完成阶段继续');
            autoOpt.value = '';
            fromSel.append(autoOpt);
            const stagesMap = resumeTarget.workflow_stages || {};
            RESUMABLE_STEPS.forEach((pair) => {
              const st = stagesMap[pair[0]];
              const suffix = st ? (' [' + st + ']') : '';
              const opt = el('option', pair[1] + suffix);
              opt.value = pair[0];
              fromSel.append(opt);
            });
            const defStep = resumeTarget.failed_stage || '';
            if (defStep) fromSel.value = defStep;
          }
        }
        updateResumeCliHint();
      }
      $('job-observation').textContent = state.job.updated_at ? '最近更新：' + state.job.updated_at : '';
    }
    renderStageProgress(); renderWorkflowTimeline(); renderTroubleshootingGuide(); renderLogLines(); syncButtons();
  }
  function updateResumeCliHint() {
    const cmdEl = $('job-cli-cmd');
    const resumeTarget = findResumableJob();
    if (!cmdEl || !resumeTarget) return;
    if (!resumeTarget.config_path) { cmdEl.textContent = ''; return; }
    const fromStep = $('resume-from-step') ? $('resume-from-step').value : '';
    const force = Boolean($('resume-use-current-config') && $('resume-use-current-config').checked);
    let cmd = 'sudo bash ' + (resumeTarget.cli_resume_command || '').replace(/^sudo bash /, '');
    if (cmd.indexOf(' --env ') < 0) {
      cmdEl.textContent = resumeTarget.cli_resume_command || '';
      return;
    }
    cmd = cmd.replace(/\s+--from-step\s+\S+/g, '').replace(/\s+--force-resume\b/g, '');
    if (fromStep) cmd += ' --from-step ' + fromStep;
    if (force) cmd += ' --force-resume';
    cmdEl.textContent = cmd;
  }
  async function readJob(identifier) {
    try {
      const job = await api('/api/jobs/' + encodeURIComponent(identifier));
      if (state.job && state.job.id === identifier) state.job = job;
      const response = await api('/api/jobs/' + encodeURIComponent(identifier) + '/logs?offset=' + state.offset);
      state.log += response.text || ''; state.offset = response.next_offset || state.offset;
      renderJobs(); schedulePoll();
    } catch (error) {
      if ($('job-observation')) $('job-observation').textContent = '日志读取失败：' + error.message;
    }
  }
  async function downloadLedger() {
    try {
      const response = await fetch('/api/ledger', {credentials: 'omit'});
      if (!response.ok) throw new Error('台账尚未生成或执行器不可用。');
      const blob = await response.blob(); const disposition = response.headers.get('Content-Disposition') || '';
      const match = /filename="([A-Za-z0-9._-]+)"/.exec(disposition);
      const name = match ? match[1] : 'environment-ledger.xlsx';
      const url = URL.createObjectURL(blob); const link = document.createElement('a');
      link.href = url; link.download = name; document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      notice('台账已下载。', 'success');
    } catch (error) { notice('台账下载失败：' + error.message, 'error'); }
  }
  async function viewLedgerHtml() {
    try {
      const response = await fetch('/api/ledger/html', {credentials: 'omit'});
      if (!response.ok) throw new Error('HTML 台账尚未生成或执行器不可用。');
      const html = await response.text();
      const blob = new Blob([html], {type: 'text/html;charset=utf-8'});
      const url = URL.createObjectURL(blob);
      window.open(url, '_blank', 'noopener,noreferrer');
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (error) { notice('查看 HTML 报告失败：' + error.message, 'error'); }
  }
  async function resumeCurrentJob(opts) {
    const options = (opts && typeof opts === 'object' && !opts.preventDefault) ? opts : {};
    const targetJob = options.targetJob || findResumableJob();
    if (!state.capability || !targetJob) return;
    const useCurrentConfig = (options.overrideUseCurrent !== undefined)
      ? Boolean(options.overrideUseCurrent)
      : Boolean($('resume-use-current-config') && $('resume-use-current-config').checked);
    if (useCurrentConfig) {
      if (!masterValid()) { notice(masterTopology().reason || 'Master/Etcd 节点数量必须为 1、3、5… 正奇数。', 'error'); return; }
      if (!harborRoleValid()) { notice('Harbor 节点数量与仓库模式不匹配。', 'error'); return; }
      if (registryMode() === 'external-registry') {
        const parsedExt = logic.parseExternalRegistryUrl(state.config.settings.EXTERNAL_REGISTRY_URL || '');
        if (!parsedExt.valid) {
          goStep(1);
          notice('断点续跑提交失败：' + parsedExt.error, 'error');
          return;
        }
        const hasExtUser = Boolean(String(state.config.settings.REGISTRY_USERNAME || '').trim());
        const extPw = state.credentials.harbor || '';
        if (hasExtUser && !extPw) {
          goStep(1);
          notice('断点续跑提交失败：已填写外部仓库账号，请在第 1 步填写仓库密码（仅内存）。', 'error');
          return;
        }
        if (!hasExtUser && extPw) {
          goStep(1);
          notice('断点续跑提交失败：外部仓库账号为空（匿名模式），请清空仓库密码或补全账号。', 'error');
          return;
        }
      } else if (harborManaged() && !isExternalRegistryMode()) {
        const harborPw = state.credentials.harbor || defaultHarborPassword();
        if (!/^[A-Za-z0-9.!_@%+=:-]{12,128}$/.test(harborPw)) {
          goStep(1);
          notice('断点续跑提交失败：Harbor admin 密码需 12–128 位，仅支持字母、数字及 .!_@%+=:-，请在第 1 步修改。', 'error');
          return;
        }
      }
      if (authMode() === 'password') {
        const missingPw = (state.config.nodes || []).filter((n) => n.connection === 'ssh' && n.name && !state.credentials.nodes.get(n));
        if (missingPw.length) {
          goStep(1);
          notice('断点续跑提交失败：密码认证模式下缺少节点 ' + missingPw.map((n) => n.name).join('、') + ' 的 SSH 密码，请在第 1 步填写。', 'error');
          return;
        }
      }
    }
    const fromStep = (options.overrideFromStep !== undefined)
      ? String(options.overrideFromStep || '')
      : ($('resume-from-step') ? $('resume-from-step').value : '');
    const payload = {
      request_id: randomUuid(),
      credentials: collectCredentials(),
      debug: debugEnabled(),
      force_resume: useCurrentConfig
    };
    if (fromStep) payload.from_step = fromStep;
    const hitsPrepare = !targetJob.prepare_succeeded || fromStep === 'access' || fromStep === 'prepare';
    const hasStorageDiff = (nodes) => {
      const orig = Array.isArray(targetJob.storage_nodes) ? targetJob.storage_nodes : null;
      if (!orig || !orig.length) return true;
      const cur = Array.isArray(nodes) ? nodes : [];
      if (cur.length !== orig.length) return true;
      return cur.some((n, i) => {
        const o = orig[i] || {};
        return String(n.name || '') !== String(o.name || '')
          || String(n.data_path || '') !== String(o.data_path || '')
          || String(n.data_mode || '') !== String(o.data_mode || '')
          || String(n.device || '') !== String(o.device || '');
      });
    };
    if (useCurrentConfig) {
      const pruned = pruneConfig();
      const destructive = (pruned.nodes || []).filter((n) => ['format', 'auto', 'provision'].indexOf(n.data_mode) >= 0);
      if (destructive.length && (hitsPrepare || hasStorageDiff(pruned.nodes))) {
        const confirmed = await openDestructiveDialog({
          mode: 'format',
          title: '确认续跑包含磁盘初始化风险',
          warning: '高风险警告：当前配置包含新建挂载/格式化（provision/format/auto）存储策略且需执行或变更存储初始化，将清除目标空盘全部数据并写入 /etc/fstab。',
          items: destructive.map((n) => n.name + ' (' + n.address + ')：策略=' + n.data_mode + '，设备=' + (n.device || '自动探测单空盘') + '，挂载=' + n.data_path),
          clusterName: pruned.settings.CLUSTER_NAME,
          submitText: '确认风险并续跑',
          buttonStyle: 'danger'
        });
        if (!confirmed) return;
        payload.confirm_cluster = confirmed.confirm_cluster;
      } else if (!window.confirm('确认沿用当前表单配置' + (fromStep ? ('从 ' + fromStep + ' 阶段') : '从上次未完成阶段') + '继续执行（resume）？（prepare 已完成且磁盘与挂载配置未变更）')) {
        return;
      }
      payload.config = pruned;
    } else if (targetJob.allow_format && targetJob.cluster_name && hitsPrepare) {
      const confirmed = await openDestructiveDialog({
        mode: 'format',
        title: '确认续跑包含磁盘初始化风险',
        warning: '高风险警告：该任务原配置包含新建挂载/格式化（provision/format/auto）存储策略，若命中 prepare 阶段将清除目标空盘全部数据并写入 /etc/fstab。',
        items: ['集群：' + targetJob.cluster_name, '起始阶段：' + (fromStep || '上次未完成阶段')],
        clusterName: targetJob.cluster_name,
        submitText: '确认风险并续跑',
        buttonStyle: 'danger'
      });
      if (!confirmed) return;
      payload.confirm_cluster = confirmed.confirm_cluster;
    } else if (!window.confirm('确认基于该任务原配置' + (fromStep ? ('从 ' + fromStep + ' 阶段') : '从上次未完成阶段') + '重新执行（resume）？')) {
      return;
    }
    setBusy(true); $('direct-status').textContent = '正在提交断点续跑任务…';
    try {
      const job = await api('/api/jobs/' + encodeURIComponent(targetJob.id) + '/resume', 'POST', payload);
      state.job = job; state.offset = 0; state.log = ''; setWorkspace('deploy'); goStep(3); await refreshJobs();
      notice('已提交断点续跑 (resume) 任务；关闭页面不会停止任务。', 'success');
    } catch (error) {
      notice('断点续跑提交失败：' + error.message, 'error');
    } finally { $('direct-status').textContent = ''; setBusy(false); }
  }
  async function triggerStatelessResetNodes() {
    if (!state.capability || !state.config || !state.config.nodes || !state.config.nodes.length) return;
    const cfg = pruneConfig();
    const clusterName = (cfg && cfg.settings && cfg.settings.CLUSTER_NAME) || '';
    if (!clusterName) { notice('请先填写集群名称后再执行全量清场。', 'error'); return; }
    const nodeSummary = (cfg.nodes || []).map((n) => n.name + ' (' + n.address + ')').join('、');
    const confirmed = await openDestructiveDialog({
      mode: 'format',
      title: '确认强制全量清场 (reset --all --stateless)',
      warning: '高危操作：不依赖本地 runtime 回执，直接按当前表单节点矩阵调用 KubeKey 原生清理剧本清空 K8s、etcd（含数据）、Harbor（含数据）、Docker/containerd 及 /etc/hosts 集群标记。',
      items: [
        '目标集群：' + clusterName,
        '目标节点：' + nodeSummary,
        '保留项：/data 盘挂载与 /etc/fstab、chrony/NFS 配置、离线资产 assets/。'
      ],
      clusterName: clusterName,
      submitText: '确认强制全量清场',
      buttonStyle: 'danger'
    });
    if (!confirmed) return;
    setBusy(true);
    try {
      const job = await api('/api/execution/reset-nodes', 'POST', {
        request_id: randomUuid(),
        config: cfg,
        credentials: collectCredentials(),
        confirm_cluster: confirmed.confirm_cluster,
        debug: debugEnabled()
      }, 30000);
      state.job = job; state.offset = 0; state.log = ''; setWorkspace('deploy'); goStep(3); await refreshJobs();
      notice('已提交强制全量清场任务；清场完成后可直接重新「一键全量安装」。', 'success');
    } catch (error) {
      notice('提交强制全量清场失败：' + error.message, 'error');
    } finally { setBusy(false); }
  }
  async function clearClaim() {
    const target = findResumableJob() || state.job;
    if (!state.capability || !target || !target.cluster_name) return;
    const clusterName = target.cluster_name;
    if (!window.confirm('确认清理集群“' + clusterName + '”的失败占位记录并允许重新安装？（不会卸载节点上已有内容）')) return;
    setBusy(true); $('direct-status').textContent = '正在清理失败占位…';
    try {
      const response = await api('/api/execution/clear-claim', 'POST', {cluster_name: clusterName});
      await refreshExecution();
      const msg = (response && (response.cleared_claim || response.cleared_prepare_started))
        ? '已清理集群“' + clusterName + '”的失败占位；可重新发起安装。'
        : '集群“' + clusterName + '”当前已无占位记录，可直接重新发起安装。';
      notice(msg, 'success');
    } catch (error) {
      notice('清理失败占位失败：' + error.message, 'error');
    } finally { $('direct-status').textContent = ''; setBusy(false); }
  }
  function setWorkspace(name) {
    state.workspace = name === 'clusters' ? 'clusters' : 'deploy';
    if ($('workspace-deploy')) $('workspace-deploy').hidden = state.workspace !== 'deploy';
    if ($('workspace-clusters')) $('workspace-clusters').hidden = state.workspace !== 'clusters';
    document.querySelectorAll('.workspace-tab').forEach((tab) => {
      const active = tab.dataset.workspace === state.workspace;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-pressed', String(active));
    });
    if (state.workspace === 'clusters' && state.capability) refreshClusters();
  }
  function goStep(step) {
    state.step = step;
    setWorkspace('deploy');
    document.querySelectorAll('.wizard-step').forEach((section) => { section.hidden = Number(section.dataset.step) !== step; });
    document.querySelectorAll('.step-link').forEach((button) => button.classList.toggle('active', Number(button.dataset.stepTarget) === step));
    if (step === 2 && state.validatedGeneration !== state.generation && !state.busy && masterValid() && harborRoleValid()) {
      validateCurrent('plan');
    }
    if (step === 3) refreshExecution();
  }
  function registerEvents() {
    document.querySelectorAll('.workspace-tab').forEach((tab) => tab.addEventListener('click', () => setWorkspace(tab.dataset.workspace)));
    document.querySelectorAll('.step-link').forEach((button) => button.addEventListener('click', () => goStep(Number(button.dataset.stepTarget))));
    $('open-help').addEventListener('click', () => $('help-dialog').showModal());
    $('close-help').addEventListener('click', () => $('help-dialog').close());
    $('close-help-bottom').addEventListener('click', () => $('help-dialog').close());
    $('preset-single').addEventListener('click', () => applyPreset('single'));
    $('preset-ha').addEventListener('click', () => applyPreset('ha'));
    if ($('preset-harbor')) $('preset-harbor').addEventListener('click', () => applyPreset('harbor'));
    if ($('preset-k8s-only')) $('preset-k8s-only').addEventListener('click', () => applyPreset('k8s-only'));
    $('use-package-artifact').addEventListener('click', () => {
      const path = suggestionPath();
      if (!path) { notice('未检测到可用的离线资产目录（./assets 或同级 ../assets）。', 'error'); return; }
      state.config.settings.ARTIFACT_FILE = path; state.config.settings.ARTIFACT_SHA256 = ''; state.config.settings.DEPS_MODE = 'bundle';
      changed(); renderSettings(); notice('已填入离线资产目录下的制品目录（assets/artifact/kubekey）；校验摘要将在执行前自动匹配。', 'success');
    });
    $('export-env').addEventListener('click', exportEnv);
    $('import-env').addEventListener('click', () => $('import-env-file').click());
    $('import-env-file').addEventListener('change', () => importEnv($('import-env-file').files[0]));
    $('view-form').addEventListener('click', () => setConfigView(false));
    $('view-env').addEventListener('click', () => setConfigView(true));
    $('add-node').addEventListener('click', () => {
      if (!state.config || state.config.nodes.length >= 32) return;
      const node = {}; state.schema.node_fields.forEach((field) => { node[field.key] = clone(field.default === undefined ? '' : field.default); });
      let index = 1; while (state.config.nodes.some((row) => row.name === 'node' + index)) index += 1;
      node.name = 'node' + index; node.address = ''; node.internal_address = ''; node.roles = ['worker'];
      node.connection = 'ssh'; node.user = 'root'; node.port = 22; node.data_mode = 'native'; node.device = ''; node.password_env = 'NODE' + index + '_PASSWORD';
      state.config.nodes.push(node); changed(); renderNodes();
    });
    $('toggle-password-visibility').addEventListener('click', () => { state.showPasswords = !state.showPasswords; renderNodes(); renderCredentials(); });
    $('probe-nodes').addEventListener('click', probeNodes);
    if ($('sticky-probe-nodes')) $('sticky-probe-nodes').addEventListener('click', probeNodes);
    $('refresh-clusters').addEventListener('click', refreshClusters);
    if ($('expand-node-data-mode')) $('expand-node-data-mode').addEventListener('change', syncExpandDeviceField);
    syncExpandDeviceField();
    if ($('probe-expand-worker')) $('probe-expand-worker').addEventListener('click', probeExpandWorker);
    $('submit-expand-workers').addEventListener('click', submitExpandWorkers);
    $('validate-config').addEventListener('click', () => validateCurrent('validate'));
    $('show-plan').addEventListener('click', () => validateCurrent('plan'));
    $('next-step-2').addEventListener('click', () => goStep(2));
    $('back-step-1').addEventListener('click', () => goStep(1));
    $('next-step-3').addEventListener('click', () => goStep(3));
    $('back-step-2').addEventListener('click', () => goStep(2));
    $('start-deploy-direct').addEventListener('click', startDeployDirect);
    $('stage-prepare').addEventListener('click', () => startStage('prepare'));
    $('stage-harbor').addEventListener('click', () => startStage('harbor'));
    $('stage-k8s').addEventListener('click', () => startStage('k8s'));
    $('stop-current-job').addEventListener('click', stopCurrentJob);
    $('download-ledger').addEventListener('click', downloadLedger);
    if ($('view-ledger-html')) $('view-ledger-html').addEventListener('click', viewLedgerHtml);
    if ($('clusters-download-ledger')) $('clusters-download-ledger').addEventListener('click', downloadLedger);
    if ($('clusters-view-ledger-html')) $('clusters-view-ledger-html').addEventListener('click', viewLedgerHtml);
    if ($('clear-recovery')) $('clear-recovery').addEventListener('click', clearRecovery);
    if ($('resume-job')) $('resume-job').addEventListener('click', resumeCurrentJob);
    if ($('resume-from-step')) $('resume-from-step').addEventListener('change', () => { updateResumeCliHint(); syncButtons(); });
    if ($('resume-use-current-config')) $('resume-use-current-config').addEventListener('change', () => { updateResumeCliHint(); syncButtons(); });
    if ($('clear-claim')) $('clear-claim').addEventListener('click', clearClaim);
    if ($('reset-nodes-stateless')) $('reset-nodes-stateless').addEventListener('click', triggerStatelessResetNodes);
    ['expand-node-name', 'expand-node-address', 'expand-node-internal', 'expand-node-user', 'expand-node-port', 'expand-node-arch', 'expand-node-os', 'expand-node-data-mode', 'expand-node-data', 'expand-node-device'].forEach((fid) => {
      const fEl = $(fid);
      if (fEl) {
        fEl.addEventListener(fEl.tagName === 'SELECT' ? 'change' : 'input', () => {
          if (state.expandProbeBlocked) { state.expandProbeBlocked = false; syncButtons(); }
        });
      }
    });
    document.querySelectorAll('.log-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.logFilter = btn.dataset.logFilter || 'all';
        document.querySelectorAll('.log-filter-btn').forEach((b) => b.classList.toggle('active', b === btn));
        renderLogLines();
      });
    });
    if ($('log-auto-scroll')) $('log-auto-scroll').addEventListener('change', (e) => {
      state.logAutoScroll = e.target.checked;
      if (state.logAutoScroll && $('job-log')) $('job-log').scrollTop = $('job-log').scrollHeight;
    });
    if ($('log-expand')) $('log-expand').addEventListener('click', () => {
      state.logExpanded = !state.logExpanded;
      $('log-expand').textContent = state.logExpanded ? '还原日志' : '放大日志';
      $('log-expand').setAttribute('aria-pressed', String(state.logExpanded));
      if ($('job-log')) $('job-log').classList.toggle('expanded', state.logExpanded);
    });
    if ($('log-copy')) $('log-copy').addEventListener('click', async () => {
      try {
        await copyTextToClipboard(state.log || '');
        notice('已复制当前任务日志到剪贴板。', 'success');
      } catch (error) { notice('复制日志失败：' + error.message, 'error'); }
    });
    document.addEventListener('click', (ev) => {
      if (!ev.target || !ev.target.closest('.help-tip')) closeAllHelpTips(null);
    });
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') closeAllHelpTips(null);
    });
    window.addEventListener('beforeunload', (event) => { if (state.dirty) { event.preventDefault(); event.returnValue = ''; } });
  }
  function hydrateExpandNodeOsSelect() {
    const selEl = $('expand-node-os');
    const osField = ((state.schema && state.schema.node_fields) || []).find((f) => f.key === 'os');
    if (!selEl || !osField || !Array.isArray(osField.enum) || !osField.enum.length) return;
    const prev = selEl.value;
    selEl.innerHTML = '';
    osField.enum.forEach((choice) => {
      const option = el('option', optionLabel(osField, choice));
      option.value = String(choice);
      option.title = optionHelp(osField, choice);
      selEl.append(option);
    });
    if (prev && osField.enum.includes(prev)) selEl.value = prev;
    else if (osField.default && osField.enum.includes(osField.default)) selEl.value = osField.default;
  }
  async function start() {
    setBusy(true);
    try {
      const response = await api('/api/schema');
      state.schema = response.schema; state.defaults = response.default_config; state.suggestions = response.suggestions || {};
      registerEvents(); hydrateExpandNodeOsSelect(); hydrateStaticHelpTips(); loadConfig(state.defaults); applyPreset('ha', false);
      await refreshExecution();
      $('wizard').hidden = false; goStep(1);
    } catch (error) {
      $('connection-panel').hidden = false; $('connection-message').textContent = '无法打开工作台：' + error.message;
    } finally { setBusy(false); }
  }
  start();
})();
