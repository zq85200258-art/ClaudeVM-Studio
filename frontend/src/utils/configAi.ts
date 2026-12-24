import { THINKING_EFFORTS, type ConfigValidationResult, type EditableConfig } from '../types/api';

const FORBIDDEN_SECRET_TOKENS = [
  'password',
  'passwd',
  'secret',
  'token',
  'apikey',
  'privatekey',
  'passphrase',
  'bearer',
  'cookie',
  'authorization',
];

const SENSITIVE_ARG_RE =
  /(?:^[ \t]*(?:--?[a-z0-9_-]*(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|passphrase|auth)[a-z0-9_-]*(?:=|$)|-(?:p|k|t)(?:\s*$|=)|-(?:enc|encodedcommand|e)\s*$)|:\/\/[^/\s:@]+:[^/\s@]+@)/i;

function isForbiddenSecretKey(key: string): boolean {
  const norm = key.toLowerCase().replace(/[^a-z0-9]/g, '');
  if (!norm || norm === 'credentialref') return false;
  return FORBIDDEN_SECRET_TOKENS.some((tok) => norm.includes(tok));
}

function hasNonEmptyValue(v: unknown): boolean {
  if (v === null || v === undefined) return false;
  if (typeof v === 'string') return v.trim().length > 0;
  if (typeof v === 'number' || typeof v === 'boolean') return true;
  if (Array.isArray(v)) return v.length > 0;
  if (typeof v === 'object') return Object.keys(v as Record<string, unknown>).length > 0;
  return false;
}

const IPV4_RE =
  /^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;

function isExitIp(value: string): boolean {
  if (IPV4_RE.test(value)) return true;
  if (!value.includes(':') || !/^[0-9a-f:.]+$/i.test(value)) return false;
  try {
    return new URL('https://[' + value + ']/').hostname.startsWith('[');
  } catch {
    return false;
  }
}

export function buildAiConfigPrompt(current: EditableConfig): string {
  const skeleton = {
    schema_version: '1.1',
    profile_name: current.profile_name || '我的隔离工作台',
    vm: {
      vm_name: '<你的 Hyper-V 虚拟机名称>',
      computer_name: '',
      credential_ref: '<本机加密凭据 XML 路径，绝不要填明文密码>',
      rdp: {
        host: '127.0.0.1',
        port: 13389,
        redirect_clipboard: true,
        redirect_drives: false,
        dynamic_resize: current.vm.rdp.dynamic_resize,
        fixed_resolution: current.vm.rdp.fixed_resolution,
      },
    },
    network: {
      gateway_name: '<网关显示名，如 VM-Gateway>',
      gateway_task_name: '<Windows 计划任务名，可选>',
      gateway_status_path: '<网关 status.json 本地路径，可选>',
      expected_exit_ip: '<预期出口 IPv4 或 IPv6，如 203.0.113.10>',
      expected_country: 'US',
      trace_url: '',
      probe_ports: [
        { id: 'socks', label: '本地网关 SOCKS', host: '127.0.0.1', port: 1080 },
        { id: 'vm_relay', label: '虚拟机隔离转发', host: '172.16.0.1', port: 8080 },
        { id: 'rdp_relay', label: '本地 RDP 转发', host: '127.0.0.1', port: 13389 },
      ],
    },
    bridge: {
      enabled: true,
      root_dir: '<bridge 根目录本地路径>',
      daemon_task_name: '<桥接守护计划任务名>',
      default_model: 'opus',
      default_effort: current.bridge.default_effort,
      config_path: current.bridge.config_path,
      plan: {
        label: 'Claude Pro',
        has_five_hour_limit: true,
        has_weekly_limit: true,
        has_weekly_opus_limit: false,
      },
    },
    companion_services: [
      {
        id: 'companion-1',
        name: '<可选伴随服务名>',
        description: '<一句话说明>',
        enabled: true,
        probe_host: '127.0.0.1',
        probe_port: 0,
        inspect_command: [],
        start_command: [],
        stop_command: [],
      },
    ],
  };

  return [
    '请帮我生成 ClaudeVM Studio 当前工作区的配置（1.1 格式）。',
    '如果你有本机只读权限，请先探测我的 Hyper-V 虚拟机名、本地网关端口/计划任务、预期出口 IP 和桥接目录；如果没有权限，请根据我接下来的描述填写。',
    '',
    '【硬性要求】',
    '1. 只输出一段合法 JSON（可直接用 ```json 代码块包裹），不要包含注释或尾随逗号。',
    '2. 严禁写入任何明文密码、SSH 私钥、API Key、代理 Token（credential_ref 只填加密文件路径）。',
    '3. companion_services 的 *_command 可执行命令不可通过 AI/界面导入修改，请保持 []（如需配置请在本地手动编辑 config.local.json）；vm.computer_name 为宿主机 Hyper-V 主机名，本机请留空 ""。',
    '4. 如果我的 Claude 账号没有 5 小时限制，请把 bridge.plan.has_five_hour_limit 设为 false。',
    '5. 如果只想更新网络和伴随服务，也可以只输出 network 和 companion_services 两个字段。',
    '6. Windows 路径反斜杠请正确转义为 \\\\。',
    '',
    '【目标 JSON 模板】',
    '```json',
    JSON.stringify(skeleton, null, 2),
    '```',
  ].join('\n');
}

export function extractJsonText(raw: string): string {
  const trimmed = raw.trim();
  const fenced = trimmed.match(/```(?:json|JSON)?\s*([\s\S]*?)```/);
  if (fenced && fenced[1]) {
    return fenced[1].trim();
  }
  const firstBrace = trimmed.indexOf('{');
  const lastBrace = trimmed.lastIndexOf('}');
  if (firstBrace !== -1 && lastBrace > firstBrace) {
    return trimmed.slice(firstBrace, lastBrace + 1);
  }
  return trimmed;
}

function scanSecretKeys(node: unknown, path: string, found: string[]): void {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    node.forEach((item, idx) => scanSecretKeys(item, `${path}[${idx}]`, found));
    return;
  }
  for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
    const curPath = path ? `${path}.${k}` : k;
    if (isForbiddenSecretKey(k) && hasNonEmptyValue(v)) {
      found.push(curPath);
    }
    if ((k === 'inspect_command' || k === 'start_command' || k === 'stop_command') && Array.isArray(v)) {
      v.forEach((arg, idx) => {
        if (typeof arg === 'string' && SENSITIVE_ARG_RE.test(arg)) {
          found.push(`${curPath}[${idx}]`);
        }
      });
    }
    if (typeof v === 'object' && v !== null) {
      scanSecretKeys(v, curPath, found);
    }
  }
}

export function hasPlaintextConfigFields(value: unknown): boolean {
  const fields: string[] = [];
  scanSecretKeys(value, '', fields);
  return fields.length > 0;
}

export function validateAiConfigText(raw: string): ConfigValidationResult {
  if (!raw.trim()) {
    return { valid: false, errors: ['请先粘贴 AI 生成的 JSON 内容，或导入 .json 文件。'], warnings: [] };
  }

  let parsedObj: unknown;
  try {
    parsedObj = JSON.parse(extractJsonText(raw));
  } catch (err) {
    return {
      valid: false,
      errors: [`JSON 解析失败：${err instanceof Error ? err.message : '格式错误'}（请检查是否有多余逗号或未转义的 \\）`],
      warnings: [],
    };
  }

  if (!parsedObj || typeof parsedObj !== 'object' || Array.isArray(parsedObj)) {
    return { valid: false, errors: ['根节点必须是 JSON 对象（{ ... }）。'], warnings: [] };
  }

  const obj = parsedObj as Partial<EditableConfig>;
  const errors: string[] = [];
  const warnings: string[] = [];

  const secretHits: string[] = [];
  scanSecretKeys(obj, '', secretHits);
  if (secretHits.length > 0) {
    errors.push(`安全拦截：检测到疑似明文密钥字段（${secretHits.join(', ')}），请移除后再导入。`);
  }

  const hasKnownRoot = Boolean(obj.network || obj.vm || obj.bridge || obj.companion_services || obj.profile_name);
  if (!hasKnownRoot) {
    errors.push('未识别到 network / vm / bridge / companion_services 任一有效配置段。');
  }

  if (obj.network && typeof obj.network === 'object' && !Array.isArray(obj.network)) {
    const net = obj.network;
    if (net.expected_exit_ip !== undefined && net.expected_exit_ip !== '') {
      if (typeof net.expected_exit_ip !== 'string') {
        errors.push('network.expected_exit_ip 必须是字符串。');
      } else if (!isExitIp(net.expected_exit_ip.trim())) {
        if (net.expected_exit_ip.includes('<')) {
          errors.push('network.expected_exit_ip 仍是占位符，请填写 IPv4、IPv6 或留空。');
        } else {
          errors.push(`network.expected_exit_ip 不是合法 IPv4 或 IPv6：${net.expected_exit_ip}`);
        }
      }
    }
    if (net.expected_country !== undefined && net.expected_country !== '') {
      if (typeof net.expected_country !== 'string') {
        errors.push('network.expected_country 必须是 2 位国家码字符串。');
      } else if (!/^[A-Z]{2}$/i.test(net.expected_country.trim())) {
        warnings.push(`network.expected_country 建议使用 2 位国家码（如 US），当前为 "${net.expected_country}"。`);
      }
    }
    if (typeof net.trace_url === 'string' && net.trace_url.trim() && !/^https:\/\//i.test(net.trace_url.trim())) {
      errors.push('network.trace_url 必须使用 https://（或留空）。');
    }
    if (Array.isArray(net.probe_ports)) {
      net.probe_ports.forEach((p, idx) => {
        const portNum = Number(p?.port);
        if (!p || typeof p.host !== 'string' || !p.host.trim() || !Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
          errors.push(`probe_ports[${idx}] 端口或主机地址无效（端口需在 1–65535）。`);
        }
      });
    }
  } else if (obj.network !== undefined) {
    errors.push('network 必须是 JSON 对象。');
  }

  if (obj.vm !== undefined && (typeof obj.vm !== 'object' || obj.vm === null || Array.isArray(obj.vm))) {
    errors.push('vm 必须是 JSON 对象。');
  } else if (typeof obj.vm?.vm_name === 'string' && obj.vm.vm_name.includes('<')) {
    errors.push('vm.vm_name 仍是尖括号占位符，请替换为真实虚拟机名称。');
  }

  if (obj.bridge?.default_effort !== undefined && !THINKING_EFFORTS.includes(obj.bridge.default_effort)) {
    errors.push('bridge.default_effort 必须使用有效的思考强度。');
  }
  if (obj.vm?.rdp?.dynamic_resize === false && obj.vm.rdp.fixed_resolution !== undefined &&
      !['1920x1080', '1600x900'].includes(obj.vm.rdp.fixed_resolution)) {
    errors.push('固定 RDP 分辨率须使用 1920x1080 或 1600x900。');
  }

  let commandCount = 0;
  if (Array.isArray(obj.companion_services)) {
    obj.companion_services.forEach((svc, idx) => {
      if (!svc || typeof svc.id !== 'string' || !svc.id.trim() || typeof svc.name !== 'string' || !svc.name.trim()) {
        errors.push(`companion_services[${idx}] 缺少有效的 id 或 name。`);
      }
      if (svc?.probe_port !== undefined && svc.probe_port !== 0) {
        const p = Number(svc.probe_port);
        if (!Number.isInteger(p) || p < 1 || p > 65535) {
          errors.push(`companion_services[${idx}].probe_port 端口无效。`);
        }
      }
      for (const cmdKey of ['inspect_command', 'start_command', 'stop_command'] as const) {
        const arr = svc?.[cmdKey];
        if (Array.isArray(arr) && arr.length > 0) {
          commandCount += 1;
        }
      }
    });
    if (commandCount > 0) {
      warnings.push(`检测到 ${commandCount} 组伴随服务命令（*_command）：出于安全策略，新增或修改命令需在本地手动编辑 config.local.json。`);
    }
  } else if (obj.companion_services !== undefined) {
    errors.push('companion_services 必须是数组。');
  }

  const countryText = typeof obj.network?.expected_country === 'string' && obj.network.expected_country.trim()
    ? obj.network.expected_country.trim().toUpperCase()
    : '--';
  const rdpHost = typeof obj.vm?.rdp?.host === 'string' ? obj.vm.rdp.host.trim() : '';
  const rdpPort = obj.vm?.rdp?.port;
  const rdpTarget = rdpHost ? `${rdpHost}${rdpPort ? `:${rdpPort}` : ''}` : undefined;
  const credentialRef = typeof obj.vm?.credential_ref === 'string' && obj.vm.credential_ref.trim()
    ? obj.vm.credential_ref.trim()
    : undefined;

  const summary = {
    profileName: typeof obj.profile_name === 'string' && obj.profile_name.trim() ? obj.profile_name : '保持当前名称',
    gatewayName: typeof obj.network?.gateway_name === 'string' && obj.network.gateway_name.trim() ? obj.network.gateway_name : '未变更',
    expectedExit:
      typeof obj.network?.expected_exit_ip === 'string' && obj.network.expected_exit_ip.trim()
        ? `${obj.network.expected_exit_ip.trim()} (${countryText})`
        : '未变更',
    portCount: Array.isArray(obj.network?.probe_ports) ? obj.network.probe_ports.length : 0,
    serviceCount: Array.isArray(obj.companion_services) ? obj.companion_services.length : 0,
    hasVmSection: Boolean(obj.vm),
    hasBridgeSection: Boolean(obj.bridge),
    rdpTarget,
    credentialRef,
    commandCount,
  };

  return {
    valid: errors.length === 0,
    errors,
    warnings,
    parsed: obj,
    summary,
  };
}

export function formatResetCountdown(iso: string | null, officialSynced = false): string {
  if (!iso) return officialSynced ? '已同步 · 暂无重置倒计时' : '未同步重置时间';
  const diffMs = new Date(iso).getTime() - Date.now();
  if (Number.isNaN(diffMs)) return officialSynced ? '已同步 · 暂无重置倒计时' : '未同步重置时间';
  if (diffMs <= 0) return '即将重置';
  const totalMin = Math.floor(diffMs / 60000);
  const days = Math.floor(totalMin / 1440);
  const hours = Math.floor((totalMin % 1440) / 60);
  const mins = totalMin % 60;
  if (days > 0) return `${days} 天 ${hours} 小时后重置`;
  if (hours > 0) return `${hours} 小时 ${mins} 分钟后重置`;
  return `${mins} 分钟后重置`;
}

export function formatSampleAge(iso: string | null | undefined): string {
  if (!iso) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (Number.isNaN(diffSec)) return '';
  if (diffSec < 60) return '刚刚同步';
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins} 分钟前同步`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} 小时 ${mins % 60} 分钟前同步`;
  return `${Math.floor(hours / 24)} 天前同步`;
}

export function isSampleStale(iso: string | null | undefined, thresholdMinutes = 15): boolean {
  if (!iso) return false;
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return false;
  return Date.now() - ts > thresholdMinutes * 60 * 1000;
}

export function formatQuotaSourceKind(kind: string | null | undefined): string {
  switch (kind) {
    case 'claude_desktop_history':
      return 'Desktop 缓存';
    case 'claude_code_stream':
      return 'CLI 实时流';
    case 'claude_code_statusline':
      return 'CLI 状态栏';
    case 'claude_local_cache':
      return '本地缓存';
    case 'oauth_api':
      return 'OAuth 接口';
    case 'mixed':
      return '多源合并';
    default:
      return '';
  }
}

export function translateVmState(state: string): string {
  switch (state) {
    case 'Running':
      return '运行中';
    case 'Off':
      return '已关机';
    case 'Starting':
      return '启动中';
    case 'Stopping':
      return '关机中';
    case 'Paused':
      return '已暂停';
    case 'Saved':
      return '已休眠';
    default:
      return '状态未知';
  }
}

export function translateGatewayState(state: string): string {
  switch (state) {
    case 'online':
      return '在线';
    case 'degraded':
      return '波动';
    case 'offline':
      return '离线';
    default:
      return '未知';
  }
}

export function translateRdpStatus(state: string): string {
  switch (state) {
    case 'connected':
      return '已连接 · 画面自适应';
    case 'connecting':
      return '正在建立连接…';
    case 'error':
      return '连接异常 · 可重试';
    default:
      return '待连接';
  }
}

export function formatUptime(sec: number): string {
  if (!sec || sec <= 0) return '未开机';
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

export function formatElapsedCompact(sec: number): string {
  const safe = Number.isFinite(sec) ? Math.max(0, sec) : 0;
  if (safe < 60) return `${safe.toFixed(1)}s`;
  if (safe < 3600) return `${Math.floor(safe / 60)}m ${Math.floor(safe % 60)}s`;
  return `${Math.floor(safe / 3600)}h ${Math.floor((safe % 3600) / 60)}m`;
}

export function translateBridgeError(err: string): string {
  if (!err) return '';
  switch (err) {
    case 'Guest health probe timed out.':
      return '客机满载或繁忙，最近一次 VMBus 健康探针响应超时';
    case 'Guest health probe failed.':
      return '最近一次客机 VMBus 健康探针检测失败';
    case 'Guest egress route verification failed.':
      return '客机出站网关路由或出口核验未通过';
    case 'Gateway is manually paused.':
      return '出站网关处于手动暂停状态';
    case 'VMBus credential load failed.':
      return 'VMBus 客机凭据加载失败，请核对加密凭据文件';
    case 'Last job was rejected by the security airlock.':
      return '最近一次桥接任务被零中文 / 密钥安全死闸拦截';
    case 'Last queued job failed.':
      return '最近一次队列任务在客机内执行或校验失败';
    case 'Last queued job timed out.':
      return '最近一次队列任务执行超时';
    case 'API connection interrupted; partial output preserved.':
      return '云端连接连续中断，已自动止损并保留已产出草稿与文件';
    case 'Job stopped by operator; partial output preserved.':
      return '任务已按指令平滑停止，已产出草稿与文件已保留';
    case 'The bridge reported an error.':
    default:
      return '守护进程记录到异常（请检查桥接日志）';
  }
}
