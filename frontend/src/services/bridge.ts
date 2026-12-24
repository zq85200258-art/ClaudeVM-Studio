import { DEFAULT_CPUS, DEFAULT_FIXED_MB, DEFAULT_GPU_PCT, dynamicLock } from '../utils/compute';
import { hasPlaintextConfigFields } from '../utils/configAi';
import { ISOLATION_CHECKS } from '../types/api';
import type {
  ApiEnvelope,
  AppearanceSettings,
  BridgeLiveJob,
  BridgeSnapshot,
  CockpitSnapshot,
  ComputePresetRequest,
  GpuProbe,
  VmPowerAction,
  VmPowerRequest,
  VmSnapshot,
  WorkspaceActionOptions,
  EditableConfig,
  ProfileCatalog,
  IsolationAudit,
  ProfileDefinition,
  PlanSettingsPayload,
  RdpLayoutPayload,
  RdpLayoutResult,
  RevisionedSnapshot,
  SnapshotCursor,
  SnapshotDelta,
  SnapshotSection,
  TransportKind,
  UiAppearancePayload,
} from '../types/api';

declare global {
  interface Window {
    chrome?: { webview?: EventTarget };
    pywebview?: {
      api?: Record<string, (payload?: unknown) => Promise<ApiEnvelope<unknown>>>;
    };
  }
}

const DEV_HTTP_BASE = import.meta.env.VITE_BACKEND_URL || 'http://127.0.0.1:18790';
const PYWEBVIEW_READY_TIMEOUT_MS = 10_000;
const SNAPSHOT_TIMEOUT_MS = 15_000;
const HTTP_BACKEND_REJECT_MESSAGE = 'HTTP 后端连接或鉴权失败，已拒绝回退至模拟模式';

class HttpStatusError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function withPromiseTimeout<T>(promise: Promise<T>, timeoutMs: number, message: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => {
      reject(new Error(message));
    }, timeoutMs);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (error: unknown) => {
        window.clearTimeout(timer);
        reject(error);
      }
    );
  });
}

function withExpectedEpoch(
  payload: Record<string, unknown>,
  expectedSnapshotEpoch?: string
): Record<string, unknown> {
  return expectedSnapshotEpoch !== undefined
    ? { ...payload, expected_snapshot_epoch: expectedSnapshotEpoch }
    : payload;
}

export const SNAPSHOT_SECTIONS = [
  'mode', 'profile_name', 'vm', 'network', 'bridge', 'companion_services', 'config_summary',
] as const satisfies readonly SnapshotSection[];

export function snapshotCursor({ snapshot_epoch, snapshot_rev, revisions }: SnapshotCursor): SnapshotCursor {
  return { snapshot_epoch, snapshot_rev, revisions };
}

function clockSeconds(anchor: string | null, fallback: number, now: number, direction: number): number {
  const stamp = anchor ? Date.parse(anchor) : NaN;
  if (Number.isFinite(stamp)) return Math.max(0, (now - stamp) * direction / 1000);
  return Number.isFinite(fallback) ? Math.max(0, fallback) : 0;
}

export function elapsedSeconds(anchor: string | null, fallback: number, now: number): number {
  return clockSeconds(anchor, fallback, now, 1);
}

export function remainingSeconds(anchor: string | null, fallback: number, now: number): number {
  return Math.ceil(clockSeconds(anchor, fallback, now, -1));
}

function nowIso(): string {
  return new Date().toISOString();
}

function futureIso(hours: number): string {
  return new Date(Date.now() + hours * 3600 * 1000).toISOString();
}

function createInitialMockConfig(): EditableConfig {
  return {
    schema_version: '1.1',
    profile_name: '默认隔离工作台（预览）',
    vm: {
      provider: 'hyperv',
      vm_name: 'Claude-Sandbox-VM',
      vm_id: '',
      computer_name: '',
      credential_ref: '',
      rdp: {
        host: '127.0.0.1',
        port: 13389,
        redirect_clipboard: true,
        redirect_drives: false,
        allowed_drive_letter: '',
        redirect_timezone: false,
        redirect_audio_capture: false,
        dynamic_resize: true,
        fixed_resolution: '1920x1080',
        dpi_scale_percent: 100,
      },
      cpu_presets: [...DEFAULT_CPUS],
      fixed_memory_presets_mb: [...DEFAULT_FIXED_MB],
      gpu_vram_presets_pct: [...DEFAULT_GPU_PCT],
      memory_presets_mb: [
        { id: 'light', label: '轻量 (4–8 GB)', min_mb: 4096, startup_mb: 4096, max_mb: 8192 },
        { id: 'balanced', label: '均衡 (4–12 GB)', min_mb: 4096, startup_mb: 4096, max_mb: 12288 },
        { id: 'heavy', label: '高配 (8–16 GB)', min_mb: 8192, startup_mb: 8192, max_mb: 16384 },
      ],
    },
    network: {
      gateway_name: 'VM-Gateway',
      gateway_task_name: 'VM-Gateway-Task',
      gateway_status_path: 'state/gateway-status.json',
      expected_exit_ip: '203.0.113.42',
      expected_country: 'US',
      trace_url: '',
      probe_ports: [
        { id: 'socks', label: '本地网关 SOCKS', host: '127.0.0.1', port: 1080 },
        { id: 'vm_relay', label: '虚拟机隔离转发', host: '192.0.2.2', port: 8080 },
        { id: 'rdp_relay', label: '本地 RDP 转发', host: '127.0.0.1', port: 13389 },
      ],
    },
    bridge: {
      enabled: true,
      root_dir: '',
      status_file: 'state/status.json',
      call_history_file: 'state/call_history.json',
      circuit_breaker_file: 'state/circuit_breaker.json',
      sessions_file: 'state/sessions.json',
      daemon_task_name: 'ClaudeVM-Bridge',
      default_model: 'opus',
      default_effort: 'auto',
      config_path: '',
      plan: {
        label: 'Claude Pro',
        has_five_hour_limit: true,
        has_weekly_limit: true,
        has_weekly_opus_limit: false,
        cooldown_sec: 25,
      },
    },
    companion_services: [
      {
        id: 'companion-egress',
        name: '伴随固定出口服务',
        description: '可选本地伴随服务插槽（可在 config.local.json 中自由替换）',
        enabled: true,
        probe_host: '127.0.0.1',
        probe_port: 0,
        inspect_command: [],
        start_command: [],
        stop_command: [],
      },
    ],
    ui: {
      theme: 'light',
      color_style: 'apple',
      glass_opacity: 46,
      blur_px: 28,
      glow_intensity: 40,
      rim_intensity: 48,
      language: 'zh-CN',
      poll_interval_ms: 5000,
    },
  };
}

export function formatJobTime(sec: number): string {
  const safe = Number.isFinite(sec) ? Math.max(0, Math.floor(sec)) : 0;
  return String(Math.floor(safe / 60)).padStart(2, '0') + ':' + String(safe % 60).padStart(2, '0');
}

export function pendingBridgeJob(bridge: BridgeSnapshot): BridgeLiveJob {
  return {
    active: true,
    job_id: bridge.active_job_id || '',
    stage: bridge.active_job_stage || 'running',
    phase: bridge.active_job_stage === 'preparing' ? 'starting' : 'thinking',
    mode: '',
    project_slug: '',
    model: bridge.default_model,
    effort: bridge.default_effort,
    started_at: null,
    updated_at: null,
    finished_at: null,
    elapsed_ms: 0,
    session_id: null,
    turns_seen: 0,
    stream_frames_seen: 0,
    last_stream_at: null,
    thinking_blocks_seen: 0,
    active_tool: '',
    active_tool_target: '',
    tool_stream_bytes: 0,
    partial_chars: 0,
    api_retry_count: 0,
    cancel_requested: false,
    live_preview_kind: 'thinking',
    live_preview_text: '',
    workspace_files: [],
    recent_events: [],
    terminal_state: '',
    error: '',
  };
}

function createInitialMock(cfg: EditableConfig): CockpitSnapshot {
  const started = Date.now() - 142_000;
  const at = (ms: number) => new Date(started + ms).toISOString();
  const presets = cfg.vm.memory_presets_mb;
  const memory = presets.find((preset) => preset.id === 'balanced') ?? presets[0];
  return {
    mode: 'mock',
    profile_name: cfg.profile_name,
    vm: {
      name: '工作站',
      state: 'Running',
      uptime_sec: 5420,
      uptime_started_at: futureIso(-5420 / 3600),
      cpu_count: 4,
      dynamic_memory: Boolean(memory),
      gpu_partition: {
        state: 'detached', adapter_count: 0, gpu_name: null, host_vram_mb: null, quota_mode: 'none',
        vram_quota_pct: null, vram_quota_mb: null, shared_pool_note: null, probe: null,
        driver_sync: { synced: false, needs_resync: false, last_stage: null, guest_driver_version: null, host_driver_version: null },
      },
      memory_startup_mb: memory?.startup_mb ?? 0,
      memory_assigned_mb: memory?.startup_mb ?? 0,
      memory_demand_mb: 2048,
      memory_min_mb: memory?.min_mb ?? 0,
      memory_max_mb: memory?.max_mb ?? 0,
      host_ram_free_mb: 16384,
      host_ram_total_mb: 32768,
      rdp_state: 'disconnected',
      rdp_resolution: '1440x900',
      rdp_status_text: '待连接',
      policies: {
        clipboard_enabled: cfg.vm.rdp.redirect_clipboard,
        drives_blocked: !cfg.vm.rdp.redirect_drives,
        timezone_redirection_blocked: !cfg.vm.rdp.redirect_timezone,
        audio_capture_blocked: !cfg.vm.rdp.redirect_audio_capture,
      },
    },
    network: {
      gateway_name: cfg.network.gateway_name,
      gateway_state: 'online',
      expected_exit_ip: cfg.network.expected_exit_ip,
      expected_country: cfg.network.expected_country,
      actual_exit_ip: cfg.network.expected_exit_ip,
      actual_country: cfg.network.expected_country,
      colo: 'LAX',
      exit_verified: true,
      latency_ms: 36,
      last_checked_at: nowIso(),
      ports: cfg.network.probe_ports.map((p) => ({ ...p, open: true })),
    },
    bridge: {
      enabled: cfg.bridge.enabled,
      daemon_healthy: true,
      daemon_stale: false,
      heartbeat_age_sec: 2.1,
      heartbeat_at: futureIso(-2.1 / 3600),
      guest_claude_installed: true,
      guest_claude_logged_in: true,
      default_model: cfg.bridge.default_model,
      default_effort: cfg.bridge.default_effort,
      effort_source: 'studio',
      effort_revision: null,
      guest_exit_ip: cfg.network.expected_exit_ip,
      last_error: '',
      queues: { queued: 0, running: 0, completed: 11 },
      live_job: {
        active: false,
        job_id: 'job-20260415-093012-a1b2c3d4',
        stage: 'finished',
        mode: 'code',
        project_slug: 'architecture-review',
        model: cfg.bridge.default_model,
        resolved_model: cfg.bridge.default_model === 'opus' ? 'claude-opus-5-6' : null,
        effort: cfg.bridge.default_effort,
        started_at: at(0),
        updated_at: at(142_000),
        finished_at: at(142_000),
        elapsed_ms: 142_000,
        session_id: '00000000-0000-4000-8000-000000000001',
        phase: 'completed',
        turns_seen: 3,
        stream_frames_seen: 648,
        last_stream_at: at(140_000),
        thinking_blocks_seen: 3,
        active_tool: '',
        active_tool_target: '',
        tool_stream_bytes: 0,
        partial_chars: 1280,
        api_retry_count: 0,
        cancel_requested: false,
        live_preview_kind: 'text',
        live_preview_text: [
          '架构评审摘要',
          '视图层负责展示快照和收集操作，桥接层统一校验工作区与任务 ID。',
          '切换工作区时应丢弃旧请求的响应，避免覆盖新会话。',
          '建议为断流重试、部分写入和停止后回传补充集成测试。',
        ].join('\n'),
        workspace_files: [
          { path: 'docs/architecture-notes.md', size_bytes: 6528, updated_at: at(84_000) },
          { path: 'docs/boundary-checklist.md', size_bytes: 2816, updated_at: at(126_000) },
        ],
        recent_events: [
          { at_ms: 0, kind: 'start', summary: '开始检查模块依赖' },
          { at_ms: 84_000, kind: 'write', summary: '写入架构评审记录' },
          { at_ms: 126_000, kind: 'write', summary: '保存接口边界检查清单' },
          { at_ms: 142_000, kind: 'completed', summary: '已校验并回传 2 个文件' },
        ],
        terminal_state: 'completed',
        error: '',
      },
      quota: {
        plan_label: cfg.bridge.plan.label,
        source: 'official_sync',
        source_kind: 'claude_desktop_history',
        sampled_at: nowIso(),
        five_hour: {
          enabled: cfg.bridge.plan.has_five_hour_limit,
          used_percent: 24,
          calls_count: 5,
          resets_at: futureIso(3.4),
        },
        weekly: {
          enabled: cfg.bridge.plan.has_weekly_limit,
          used_percent: 16,
          opus_enabled: cfg.bridge.plan.has_weekly_opus_limit,
          opus_used_percent: cfg.bridge.plan.has_weekly_opus_limit ? 12 : null,
          calls_count: 23,
          resets_at: futureIso(92),
        },
        local_guard: {
          cooldown_min_sec: 0,
          cooldown_max_sec: 35,
          cooldown_remaining_sec: 0,
          cooldown_until: null,
        },
      },
      circuit_breaker: {
        tripped: false,
        reason: '',
        until: null,
      },
      sessions: [
        {
          slug: 'architecture-review',
          session_id: '00000000-0000-4000-8000-000000000001',
          updated_at: nowIso(),
        },
      ],
    },
    companion_services: cfg.companion_services.map((s) => ({
      id: s.id,
      name: s.name,
      description: s.description,
      enabled: s.enabled,
      running: s.enabled,
      healthy: s.enabled,
      summary: s.enabled ? `固定出口 · ${cfg.network.expected_exit_ip} (${cfg.network.expected_country})` : '未启用',
      last_checked_at: nowIso(),
    })),
    config_summary: {
      config_path: 'config.example.json（Mock 预览）',
      theme: cfg.ui.theme,
      language: cfg.ui.language,
      poll_interval_ms: cfg.ui.poll_interval_ms,
      cpu_presets: cfg.vm.cpu_presets ?? [...DEFAULT_CPUS],
      gpu_vram_presets_pct: cfg.vm.gpu_vram_presets_pct ?? [...DEFAULT_GPU_PCT],
      fixed_memory_presets_mb: cfg.vm.fixed_memory_presets_mb ?? [...DEFAULT_FIXED_MB],
      memory_presets_mb: cfg.vm.memory_presets_mb,
    },
  };
}

export interface SnapshotResponse<T> {
  generation: number;
  transport: TransportKind;
  data: T;
}

function requireData<T>(envelope: ApiEnvelope<T>, message: string): T {
  if (envelope.ok && envelope.data !== null) return envelope.data;
  throw new Error(envelope.error?.message || message);
}

const VM_IDENTITY = ['provider', 'vm_id', 'vm_name', 'computer_name'] as const;
const PROFILE_ID = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;
const DEVICE_ID = /^(con|prn|aux|nul|com[0-9]|lpt[0-9])$/;
const EFFORTS = ['auto', 'low', 'medium', 'high', 'xhigh', 'max'];

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function mergeMock<T>(base: T, patch: unknown, template: unknown = base): T {
  if (Array.isArray(template)) {
    if (!Array.isArray(patch)) throw new Error('配置字段必须是数组');
    const sample: unknown = template.length ? template[0] : '';
    return patch.map((row) => mergeMock(sample, row)) as T;
  }
  if (object(template)) {
    if (!object(patch) || Object.keys(patch).some((key) => !Object.hasOwn(template, key))) {
      throw new Error('配置对象含无效字段');
    }
    const merged: Record<string, unknown> = { ...(object(base) ? base : template) };
    for (const [key, value] of Object.entries(patch)) {
      merged[key] = mergeMock(merged[key], value, template[key]);
    }
    return merged as T;
  }
  if (typeof patch !== typeof template || (typeof patch === 'number' && !Number.isFinite(patch))) {
    throw new Error('配置字段类型无效');
  }
  return patch as T;
}

function canonicalMockHost(value: string): string {
  const host = value.trim().replace(/^\[|\]$/g, '').replace(/\.$/, '').toLowerCase();
  if (!host.includes(':')) return host;
  try {
    const canonical = new URL('http://[' + host + ']').hostname.slice(1, -1);
    const mapped = /^::ffff:([0-9a-f]+):([0-9a-f]+)$/.exec(canonical);
    if (!mapped) return canonical;
    return mapped.slice(1).flatMap((word) => {
      const number = parseInt(word, 16);
      return [number >> 8, number & 255];
    }).join('.');
  } catch {
    return host;
  }
}

function canonicalMockPath(value: string): string {
  const parts: string[] = [];
  for (const part of value.replaceAll('\\', '/').toLowerCase().split('/')) {
    if (part === '..' && parts.length && parts.at(-1) !== '..' && !parts.at(-1)?.endsWith(':')) parts.pop();
    else if (part && part !== '.') parts.push(part);
  }
  return parts.join('/');
}

function mockCollision(profiles: Iterable<ProfileDefinition>): string | undefined {
  const occupied = new Map<string, Set<string>>();
  const listeners = new Map<string, { host: string; port: number }[]>();
  const lockedDirs: string[] = [];
  for (const { vm, identity, network, bridge, account_label } of profiles) {
    const keys = [
      ['虚拟机 ID', vm.vm_id || identity.vm_id],
      ['虚拟机名称', vm.vm_name],
      ['静态 MAC', identity.static_mac.replace(/[:-]/g, '')],
      ['客机计算机名', identity.guest_computer_name],
      ['客机用户', identity.guest_username],
      ['账号标签', account_label],
      ['凭据路径', canonicalMockPath(vm.credential_ref)],
      ['出口 IP', canonicalMockHost(network.expected_exit_ip)],
      ...(bridge.enabled ? [
        ['桥接根目录', canonicalMockPath(bridge.root_dir)],
        ['桥接任务', bridge.daemon_task_name.replace(/^\\+/, '')],
      ] : []),
    ];
    for (const [field, value] of keys) {
      if (!value) continue;
      const aliases = occupied.get(field) ?? new Set<string>();
      const canonical = value.toLowerCase();
      if (aliases.has(canonical)) return '工作区使用了相同的' + field;
      aliases.add(canonical);
      occupied.set(field, aliases);
    }
    for (const [kind, endpoint] of [
      ['RDP', vm.rdp], ['SOCKS', network.probe_ports.find(({ id }) => id === 'socks')],
    ] as const) {
      if (!endpoint) continue;
      const host = canonicalMockHost(endpoint.host);
      const entries = listeners.get(kind) ?? [];
      if (entries.some(({ host: other, port }) => {
        if (port !== endpoint.port) return false;
        if (host === other || host === '::' || other === '::') return true;
        if (host === 'localhost' || other === 'localhost') {
          return [host, other].every((value) => ['localhost', '127.0.0.1', '::1', '0.0.0.0'].includes(value));
        }
        return (host === '0.0.0.0' || other === '0.0.0.0') && !host.includes(':') && !other.includes(':');
      })) return kind + ' 监听地址与其他工作区重叠';
      entries.push({ host, port: endpoint.port });
      listeners.set(kind, entries);
    }
    const locked = canonicalMockPath(bridge.locked_dir);
    if (bridge.enabled && locked) {
      if (lockedDirs.some((other) => locked === other || locked.startsWith(other + '/') || other.startsWith(locked + '/'))) {
        return '桥接受保护目录重叠';
      }
      lockedDirs.push(locked);
    }
  }
}

function mockProfileError(profile: ProfileDefinition): string | undefined {
  const { vm, identity, network, bridge } = profile;
  const validPresets = (values: number[], valid: (n: number) => boolean) =>
    values.length > 0 && new Set(values).size === values.length
    && values.every((n) => Number.isSafeInteger(n) && n > 0 && valid(n));
  if (!validPresets(vm.gpu_vram_presets_pct ?? DEFAULT_GPU_PCT, (n) => n <= 100)) {
    return '显存配额须为 1 到 100 之间不重复的整数';
  }
  if (!validPresets(vm.cpu_presets ?? DEFAULT_CPUS, (n) => n <= 128)
    || !validPresets(vm.fixed_memory_presets_mb ?? DEFAULT_FIXED_MB, (n) => n % 1024 === 0)) {
    return '算力档位须为不重复的正整数，处理器最多 128 核，固定内存须为整 GB';
  }
  if (!profile.profile_name.trim()) return '请输入工作区名称';
  if (vm.provider !== 'hyperv' || (vm.vm_id && identity.vm_id && vm.vm_id.toLowerCase() !== identity.vm_id.toLowerCase())) {
    return '虚拟机绑定无效';
  }
  if (network.expected_country && !/^[a-z]{2}$/i.test(network.expected_country)) return '出口国家代码无效';
  if (network.expected_exit_ip.includes('%')) return '出口 IP 不支持接口范围';
  for (const { host, port } of [vm.rdp, ...network.probe_ports]) {
    if (!host || host !== host.trim() || host.includes('%') || !Number.isInteger(port) || port < 1 || port > 65535) {
      return '监听地址或端口无效';
    }
  }
  if (vm.rdp.redirect_drives || vm.rdp.redirect_timezone || vm.rdp.redirect_audio_capture || vm.rdp.allowed_drive_letter) {
    return '远程桌面重定向设置无效';
  }
  if (!EFFORTS.includes(bridge.default_effort) || typeof bridge.default_model !== 'string'
    || !/^(?:(?:opus|sonnet)|(?:claude-)?(?:opus|sonnet)-[4-9](?:-[0-9]{1,2})?(?:-20[2-9][0-9](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))?)(?:\[1m\])?$/.test(bridge.default_model)) {
    return '桥接模型或思考强度无效';
  }
}

class StudioBridgeClient {
  private mockConfig: EditableConfig = createInitialMockConfig();
  private mockProfiles = new Map<string, ProfileDefinition>();
  private mockActiveProfile = 'default';
  private mockCatalogRevision = 0;
  private mockState: CockpitSnapshot = createInitialMock(this.mockConfig);
  private mockCursor: SnapshotCursor = {
    snapshot_epoch: `mock-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    snapshot_rev: 0,
    revisions: { mode: 0, profile_name: 0, vm: 0, network: 0, bridge: 0, companion_services: 0, config_summary: 0 },
  };
  private mockSemantics = this.mockSectionValues();
  private mockActiveAuditId: string | null = null;
  private transport: TransportKind | null = null;
  private generation = 0;
  private startup: Promise<SnapshotResponse<RevisionedSnapshot>> | null = null;

  getTransportGeneration(): number {
    if (window.pywebview?.api?.get_snapshot) this.bind('pywebview');
    return this.generation;
  }

  private bind(transport: TransportKind): void {
    if (this.transport === transport) return;
    if (this.transport !== null) this.startup = null;
    this.transport = transport;
    this.generation += 1;
  }

  private async callHttp<T>(
    path: string,
    body?: unknown,
    signal?: AbortSignal,
    timeoutMs?: number
  ): Promise<ApiEnvelope<T>> {
    const controller = timeoutMs !== undefined ? new AbortController() : null;
    const timer = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
    const onExternalAbort = () => controller?.abort();
    if (signal && controller) {
      if (signal.aborted) controller.abort();
      else signal.addEventListener('abort', onExternalAbort, { once: true });
    }
    try {
      const response = await fetch(`${DEV_HTTP_BASE}/api/v1/${path}`, {
        method: body === undefined ? 'GET' : 'POST',
        headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller ? controller.signal : signal,
      });
      let parsed: ApiEnvelope<T> | null = null;
      try {
        parsed = (await response.json()) as ApiEnvelope<T>;
      } catch {
        parsed = null;
      }
      if (!response.ok) {
        throw new HttpStatusError(
          response.status,
          parsed?.error?.message || `HTTP ${response.status}`
        );
      }
      if (!parsed) throw new Error('后端响应格式无效');
      return parsed;
    } catch (err) {
      if (controller?.signal.aborted && !signal?.aborted) {
        throw new Error('读取状态超时');
      }
      throw err;
    } finally {
      if (timer !== null) window.clearTimeout(timer);
      if (signal && controller) signal.removeEventListener('abort', onExternalAbort);
    }
  }

  private async callDesktop<T>(method: string, payload?: unknown, timeoutMs?: number): Promise<ApiEnvelope<T>> {
    const call = window.pywebview?.api?.[method];
    if (!call) throw new Error('桌面接口尚未就绪');
    const pending = (payload === undefined ? call() : call(payload)) as Promise<ApiEnvelope<T>>;
    return timeoutMs !== undefined
      ? await withPromiseTimeout(pending, timeoutMs, '读取桌面状态超时')
      : await pending;
  }

  getSnapshot(): Promise<SnapshotResponse<RevisionedSnapshot>> {
    this.getTransportGeneration();
    if (this.startup) return this.startup;
    const request = withPromiseTimeout(
      this.readInitialSnapshot(),
      SNAPSHOT_TIMEOUT_MS,
      '读取状态快照超时'
    );
    this.startup = request;
    const clear = () => {
      if (this.startup === request) this.startup = null;
    };
    void request.then(clear, clear);
    return request;
  }

  private async readInitialSnapshot(): Promise<SnapshotResponse<RevisionedSnapshot>> {
    this.getTransportGeneration();
    if (!this.transport && (window.location.hash === '#studio-desktop' || window.chrome?.webview)) {
      if (!window.pywebview?.api?.get_snapshot) {
        await new Promise<void>((resolve, reject) => {
          let settled = false;
          const finish = (err?: Error) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timer);
            window.removeEventListener('pywebviewready', onReady);
            if (err) reject(err);
            else resolve();
          };
          const onReady = () => finish();
          const timer = window.setTimeout(
            () => finish(new Error('等待桌面接口就绪超时')),
            PYWEBVIEW_READY_TIMEOUT_MS
          );
          if (window.pywebview?.api?.get_snapshot) {
            finish();
            return;
          }
          window.addEventListener('pywebviewready', onReady, { once: true });
        });
      }
      this.getTransportGeneration();
      if (!this.transport) throw new Error('桌面接口尚未就绪');
    }

    const httpRequested =
      Boolean(import.meta.env.VITE_BACKEND_URL) ||
      new URLSearchParams(window.location.search).get('backend') === 'http';
    if (!this.transport && httpRequested) {
      const controller = new AbortController();
      const timer = window.setTimeout(() => controller.abort(), SNAPSHOT_TIMEOUT_MS);
      try {
        const response = await this.callHttp<RevisionedSnapshot>('snapshot', undefined, controller.signal);
        this.getTransportGeneration();
        if (this.transport === 'pywebview') {
          const data = requireData(
            await this.callDesktop<RevisionedSnapshot>('get_snapshot', undefined, SNAPSHOT_TIMEOUT_MS),
            '读取状态快照失败'
          );
          return { generation: this.generation, transport: 'pywebview', data };
        }
        if (response.ok && response.data) {
          this.bind('http');
          return { generation: this.generation, transport: 'http', data: response.data };
        }
        throw new Error(HTTP_BACKEND_REJECT_MESSAGE);
      } catch {
        this.getTransportGeneration();
        if ((this.transport as TransportKind | null) === 'pywebview') {
          const data = requireData(
            await this.callDesktop<RevisionedSnapshot>('get_snapshot', undefined, SNAPSHOT_TIMEOUT_MS),
            '读取状态快照失败'
          );
          return { generation: this.generation, transport: 'pywebview', data };
        }
        throw new Error(HTTP_BACKEND_REJECT_MESSAGE);
      } finally {
        window.clearTimeout(timer);
      }
    }

    if (!this.transport) this.bind('mock');
    const generation = this.generation;
    const transport = this.transport ?? 'mock';
    const data = transport === 'mock'
      ? this.fullMockSnapshot()
      : requireData(
        transport === 'http'
          ? await this.callHttp<RevisionedSnapshot>('snapshot', undefined, undefined, SNAPSHOT_TIMEOUT_MS)
          : await this.callDesktop<RevisionedSnapshot>('get_snapshot', undefined, SNAPSHOT_TIMEOUT_MS),
        '读取状态快照失败',
      );
    return { generation, transport, data };
  }

  async getSnapshotDelta(cursor: SnapshotCursor, expectedGeneration: number): Promise<SnapshotResponse<SnapshotDelta>> {
    const generation = this.getTransportGeneration();
    const transport = this.transport;
    if (!transport || generation !== expectedGeneration) {
      const response = await this.getSnapshot();
      return { ...response, data: { full: true, snapshot: response.data } };
    }
    const data = transport === 'mock'
      ? this.mockDelta(cursor)
      : requireData(
        transport === 'http'
          ? await this.callHttp<SnapshotDelta>('snapshot', cursor, undefined, SNAPSHOT_TIMEOUT_MS)
          : await this.callDesktop<SnapshotDelta>('get_snapshot_delta', cursor, SNAPSHOT_TIMEOUT_MS),
        '读取状态更新失败',
      );
    return { generation, transport, data };
  }

  async getConfig(): Promise<EditableConfig> {
    this.getTransportGeneration();
    if (this.transport === 'pywebview') {
      return requireData(await this.callDesktop<EditableConfig>('get_config'), '读取配置失败');
    }
    if (this.transport === 'http') {
      return requireData(await this.callHttp<EditableConfig>('config'), '读取配置失败');
    }
    return structuredClone(this.mockConfig);
  }

  async saveConfig(patch: Partial<EditableConfig>, epoch: string): Promise<ApiEnvelope<EditableConfig>> {
    return this.callAction<EditableConfig>('save_config', { ...patch, expected_snapshot_epoch: epoch });
  }

  async getProfileCatalog(profileId?: string): Promise<ProfileCatalog> {
    const payload = profileId ? { profile_id: profileId } : {};
    return requireData(await this.callAction<ProfileCatalog>('profile_list', payload), '读取工作区失败');
  }

  async runIsolationAudit(
    profileId: string,
    revision: number,
    auditId?: string
  ): Promise<ApiEnvelope<IsolationAudit>> {
    return this.callAction<IsolationAudit>('studio_run_audit', {
      profile_id: profileId,
      catalog_revision: revision,
      ...(auditId !== undefined ? { audit_id: auditId } : {}),
    });
  }

  async runAudit(
    profileId: string,
    revision: number,
    auditId?: string
  ): Promise<ApiEnvelope<IsolationAudit>> {
    return this.runIsolationAudit(profileId, revision, auditId);
  }

  async cancelIsolationAudit(auditId?: string): Promise<ApiEnvelope<{ cancelled: boolean }>> {
    return this.callAction<{ cancelled: boolean }>(
      'studio_cancel_audit',
      auditId !== undefined ? { audit_id: auditId } : {}
    );
  }

  async cancelAudit(auditId?: string): Promise<ApiEnvelope<{ cancelled: boolean }>> {
    return this.cancelIsolationAudit(auditId);
  }

  async verifyNetwork(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<CockpitSnapshot['network']>> {
    return this.callAction<CockpitSnapshot['network']>(
      'network_verify',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async connectDesktop(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<{ status: string; message?: string }>> {
    return this.callAction<{ status: string; message?: string }>(
      'vm_connect',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async disconnectDesktop(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<{ status: string }>> {
    return this.callAction<{ status: string }>(
      'vm_disconnect',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async vmPower(
    action: VmPowerAction,
    expectedSnapshotEpoch?: string,
    force: boolean = false
  ): Promise<ApiEnvelope<CockpitSnapshot['vm']>> {
    const request: VmPowerRequest = force === false ? { action } : { action, force };
    return this.callAction<CockpitSnapshot['vm']>('vm_power', withExpectedEpoch({ ...request }, expectedSnapshotEpoch));
  }

  async vmProbeGpu(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<GpuProbe>> {
    return this.callAction<GpuProbe>('vm_probe_gpu', withExpectedEpoch({}, expectedSnapshotEpoch));
  }

  async applyComputePreset(payload: ComputePresetRequest, options: WorkspaceActionOptions = {}) {
    return this.vmApplyComputePreset(payload, options);
  }

  async vmApplyComputePreset(
    payload: ComputePresetRequest,
    options: WorkspaceActionOptions = {}
  ): Promise<ApiEnvelope<VmSnapshot>> {
    return this.callAction<VmSnapshot>(
      'vm_apply_compute_preset',
      withExpectedEpoch({ ...payload }, options.expectedSnapshotEpoch)
    );
  }

  async applyMemoryPreset(
    presetId: string,
    allowRestart: boolean,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['vm']>> {
    return this.callAction<CockpitSnapshot['vm']>(
      'vm_apply_memory_preset',
      withExpectedEpoch({ preset_id: presetId, allow_restart: allowRestart }, expectedSnapshotEpoch)
    );
  }

  async toggleClipboard(
    enabled: boolean,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['vm']['policies']>> {
    return this.callAction<CockpitSnapshot['vm']['policies']>(
      'vm_toggle_clipboard',
      withExpectedEpoch({ enabled }, expectedSnapshotEpoch)
    );
  }

  async restartGateway(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<CockpitSnapshot['network']>> {
    return this.callAction<CockpitSnapshot['network']>(
      'network_restart_gateway',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async serviceAction(
    id: string,
    action: 'inspect' | 'start' | 'stop',
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['companion_services'][number] | null>> {
    return this.callAction<CockpitSnapshot['companion_services'][number] | null>(
      'service_action',
      withExpectedEpoch({ id, action }, expectedSnapshotEpoch)
    );
  }

  async restartBridgeDaemon(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_restart_daemon',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async resetBridgeSession(
    slug: string,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_reset_session',
      withExpectedEpoch({ slug }, expectedSnapshotEpoch)
    );
  }

  async resetCircuitBreaker(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_reset_breaker',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async refreshBridgeQuota(expectedSnapshotEpoch?: string): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_refresh_quota',
      withExpectedEpoch({}, expectedSnapshotEpoch)
    );
  }

  async updatePlanSettings(
    payload: PlanSettingsPayload,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_update_plan_settings',
      withExpectedEpoch(payload as unknown as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  private invokeAction<T>(name: string, payload?: Record<string, unknown>): Promise<ApiEnvelope<T>> {
    return this.callAction<T>(name, payload);
  }

  async cancelBridgeJob(
    jobId?: string | null,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    const base: Record<string, unknown> =
      typeof jobId === 'string' && jobId.trim() ? { job_id: jobId.trim() } : {};
    return this.invokeAction<CockpitSnapshot['bridge']>(
      'bridge_cancel_job',
      withExpectedEpoch(base, expectedSnapshotEpoch)
    );
  }

  /* ---- Live UI appearance sync (native Liquid Glass tray menu) ---- */

  /**
   * Push the active appearance to the desktop backend so the native tray menu
   * matches the Studio theme. No-op in pure-browser mock mode; never throws.
   */
  async syncUiAppearance(settings: AppearanceSettings): Promise<void> {
    this.getTransportGeneration();
    if (this.transport !== 'pywebview' && this.transport !== 'http') return;
    const clampInt = (value: number, min: number, max: number, fallback: number) =>
      Number.isFinite(value) ? Math.min(max, Math.max(min, Math.round(value))) : fallback;
    const payload: UiAppearancePayload = {
      theme: settings.theme === 'dark' ? 'dark' : 'light',
      color_style: (['apple', 'cool', 'warm', 'neutral'] as const).includes(settings.colorStyle)
        ? settings.colorStyle
        : 'apple',
      glass_opacity: clampInt(settings.glassOpacity, 18, 94, 46),
      blur_px: clampInt(settings.blurPx, 0, 48, 28),
      glow_intensity: clampInt(settings.glowIntensity, 0, 100, 40),
      rim_intensity: clampInt(settings.rimIntensity, 0, 100, 48),
    };
    try {
      await this.callAction<UiAppearancePayload>('ui_set_appearance', { ...payload });
    } catch {
      // Appearance sync is best-effort chrome state; never surface errors while dragging sliders.
    }
  }

  async callAction<T = unknown>(name: string, payload?: Record<string, unknown>): Promise<ApiEnvelope<T>> {
    try {
      if (!this.transport) await this.getSnapshot();
      const generation = this.getTransportGeneration();
      if (this.transport === 'pywebview') return await this.callDesktop<T>(name, payload ?? {});
      if (this.transport === 'http') return await this.callHttp<T>(`actions/${name}`, payload ?? {});

      // Keep the preview's loading state visible.
      if (name !== 'update_rdp_layout') await new Promise((r) => window.setTimeout(r, 240));
      if (generation !== this.getTransportGeneration()) throw new Error('连接已切换，请重试');
      const response = this.handleMockAction<T>(name, payload ?? {});
      this.commitMock();
      return response;
    } catch {
      return {
        ok: false,
        data: null,
        error: { code: 'TRANSPORT_ERROR', message: '连接失败，请检查工作区状态后重试。' },
        timestamp: nowIso(),
      };
    }
  }

  async setWindowFullscreen(fullscreen: boolean, dark: boolean, epoch: string): Promise<ApiEnvelope<{ fullscreen: boolean }>> {
    return this.callAction<{ fullscreen: boolean }>('window_fullscreen', {
      fullscreen,
      dark,
      expected_snapshot_epoch: epoch,
    });
  }

  async updateRdpLayout(payload: RdpLayoutPayload): Promise<RdpLayoutResult> {
    const env = await this.callAction<RdpLayoutResult>(
      'update_rdp_layout',
      payload as unknown as Record<string, unknown>
    );
    if (env.ok && env.data) return this.transport === 'mock' && payload.require_hidden_ack
      ? { ...env.data, hidden_ack: true } : env.data;
    if (payload.require_hidden_ack || this.transport !== 'mock') {
      throw new Error(env.error?.message || '远程桌面布局更新失败');
    }
    return {
      attached: this.mockState.vm.rdp_state === 'connected',
      connection_state: this.mockState.vm.rdp_state === 'connected' ? 1 : 0,
      status_text: this.mockState.vm.rdp_status_text,
      resolution: `${Math.round(payload.width)}x${Math.round(payload.height)}`,
    };
  }

  private mockSectionValues(): string[] {
    const { vm, bridge } = this.mockState;
    const guard = bridge.quota.local_guard;
    const values = {
      ...this.mockState,
      vm: { ...vm, uptime_sec: 0 },
      bridge: {
        ...bridge,
        heartbeat_age_sec: 0,
        quota: {
          ...bridge.quota,
          local_guard: { ...guard, cooldown_remaining_sec: guard.cooldown_remaining_sec > 0 },
        },
      },
    };
    return SNAPSHOT_SECTIONS.map((section) => JSON.stringify(values[section]));
  }

  private commitMock(): void {
    const now = Date.now();
    const { vm, bridge } = this.mockState;
    const { quota, circuit_breaker: breaker } = bridge;
    const guard = quota.local_guard;
    vm.uptime_sec = Math.floor(elapsedSeconds(vm.uptime_started_at, vm.uptime_sec, now));
    const age = elapsedSeconds(bridge.heartbeat_at, bridge.heartbeat_age_sec, now);
    bridge.heartbeat_age_sec = Math.round(age * 10) / 10;
    bridge.daemon_stale = bridge.enabled && (bridge.heartbeat_at === null || age > 60);
    bridge.daemon_healthy = bridge.enabled && !bridge.daemon_stale;
    guard.cooldown_remaining_sec = remainingSeconds(guard.cooldown_until, guard.cooldown_remaining_sec, now);

    if (breaker.until && Date.parse(breaker.until) <= now) {
      bridge.circuit_breaker = { tripped: false, reason: '', until: null };
    }
    if (quota.five_hour.resets_at && Date.parse(quota.five_hour.resets_at) < now) {
      quota.five_hour.used_percent = quota.five_hour.resets_at = null;
    }
    if (quota.weekly.resets_at && Date.parse(quota.weekly.resets_at) < now) {
      quota.weekly.used_percent = quota.weekly.opus_used_percent = quota.weekly.resets_at = null;
    }
    if (quota.source === 'official_sync' && quota.five_hour.used_percent === null
      && quota.weekly.used_percent === null && quota.weekly.opus_used_percent === null) {
      quota.source = 'local_counter';
      quota.sampled_at = quota.source_kind = null;
    }

    const values = this.mockSectionValues();
    let changed = false;
    SNAPSHOT_SECTIONS.forEach((section, i) => {
      if (values[i] !== this.mockSemantics[i]) {
        this.mockCursor.revisions[section] += 1;
        changed = true;
      }
    });
    this.mockSemantics = values;
    if (changed) this.mockCursor.snapshot_rev += 1;
  }

  private stampedMockSnapshot(): RevisionedSnapshot {
    return structuredClone({ ...this.mockState, ...this.mockCursor });
  }

  private fullMockSnapshot(): RevisionedSnapshot {
    this.commitMock();
    return this.stampedMockSnapshot();
  }

  private mockDelta(cursor: SnapshotCursor): SnapshotDelta {
    this.commitMock();
    const current = this.mockCursor;
    const valid = (rev: number, maximum: number) => Number.isSafeInteger(rev) && rev >= 0 && rev <= maximum;
    if (!cursor || Object.keys(cursor).length !== 3 || cursor.snapshot_epoch !== current.snapshot_epoch
      || !valid(cursor.snapshot_rev, current.snapshot_rev) || !cursor.revisions
      || Object.keys(cursor.revisions).length !== SNAPSHOT_SECTIONS.length
      || !SNAPSHOT_SECTIONS.every((key) => valid(cursor.revisions[key], current.revisions[key]))) {
      return { full: true, snapshot: this.stampedMockSnapshot() };
    }
    const revisions = SNAPSHOT_SECTIONS.map((key) => cursor.revisions[key]);
    const differences = SNAPSHOT_SECTIONS.map((key) => current.revisions[key] - cursor.revisions[key]);
    const total = (values: number[]) => values.reduce((sum, value) => sum + value, 0);
    const elapsed = current.snapshot_rev - cursor.snapshot_rev;
    if (cursor.snapshot_rev < Math.max(...revisions) || cursor.snapshot_rev > total(revisions)
      || elapsed < Math.max(...differences) || elapsed > total(differences)) {
      return { full: true, snapshot: this.stampedMockSnapshot() };
    }
    const changed = Object.fromEntries(SNAPSHOT_SECTIONS
      .filter((key) => current.revisions[key] !== cursor.revisions[key])
      .map((key) => [key, this.mockState[key]]));
    return structuredClone({ full: false, ...current, changed });
  }

  private applyConfigToMockSnapshot(patch: Partial<EditableConfig>): void {
    if (patch.profile_name) {
      this.mockConfig.profile_name = patch.profile_name;
      this.mockState.profile_name = patch.profile_name;
    }
    if (patch.vm) {
      this.mockConfig.vm = {
        ...this.mockConfig.vm,
        ...patch.vm,
        rdp: { ...this.mockConfig.vm.rdp, ...(patch.vm.rdp ?? {}) },
      };
      this.mockState.config_summary.gpu_vram_presets_pct = this.mockConfig.vm.gpu_vram_presets_pct ?? [...DEFAULT_GPU_PCT];
      this.mockState.config_summary.cpu_presets = this.mockConfig.vm.cpu_presets ?? [...DEFAULT_CPUS];
      this.mockState.config_summary.fixed_memory_presets_mb = this.mockConfig.vm.fixed_memory_presets_mb ?? [...DEFAULT_FIXED_MB];
      this.mockState.config_summary.memory_presets_mb = this.mockConfig.vm.memory_presets_mb;
      this.mockState.vm.policies.clipboard_enabled = this.mockConfig.vm.rdp.redirect_clipboard;
    }
    if (patch.network) {
      this.mockConfig.network = {
        ...this.mockConfig.network,
        ...patch.network,
        probe_ports: patch.network.probe_ports ?? this.mockConfig.network.probe_ports,
      };
      this.mockState.network.gateway_name = this.mockConfig.network.gateway_name;
      this.mockState.network.expected_exit_ip = this.mockConfig.network.expected_exit_ip;
      this.mockState.network.expected_country = this.mockConfig.network.expected_country.toUpperCase();
      if (this.mockConfig.network.expected_exit_ip) {
        this.mockState.network.actual_exit_ip = this.mockConfig.network.expected_exit_ip;
        this.mockState.bridge.guest_exit_ip = this.mockConfig.network.expected_exit_ip;
      }
      this.mockState.network.actual_country = this.mockState.network.expected_country;
      this.mockState.network.ports = this.mockConfig.network.probe_ports.map((p) => ({
        ...p,
        open: true,
      }));
      this.mockState.network.last_checked_at = nowIso();
    }
    if (patch.bridge) {
      this.mockConfig.bridge = {
        ...this.mockConfig.bridge,
        ...patch.bridge,
        plan: { ...this.mockConfig.bridge.plan, ...(patch.bridge.plan ?? {}) },
      };
      this.mockState.bridge.enabled = this.mockConfig.bridge.enabled;
      this.mockState.bridge.default_model = this.mockConfig.bridge.default_model || 'opus';
      this.mockState.bridge.default_effort = this.mockConfig.bridge.default_effort;
      this.mockState.bridge.quota.plan_label = this.mockConfig.bridge.plan.label;
      this.mockState.bridge.quota.five_hour.enabled = this.mockConfig.bridge.plan.has_five_hour_limit;
      this.mockState.bridge.quota.weekly.enabled = this.mockConfig.bridge.plan.has_weekly_limit;
      this.mockState.bridge.quota.weekly.opus_enabled = this.mockConfig.bridge.plan.has_weekly_opus_limit;
    }
    if (Array.isArray(patch.companion_services)) {
      this.mockConfig.companion_services = patch.companion_services;
      this.mockState.companion_services = patch.companion_services.map((s) => ({
        id: s.id,
        name: s.name,
        description: s.description || '',
        enabled: s.enabled,
        running: s.enabled,
        healthy: s.enabled,
        summary: s.enabled
          ? `固定出口 · ${this.mockState.network.actual_exit_ip || '--'} (${this.mockState.network.actual_country})`
          : '已停用',
        last_checked_at: nowIso(),
      }));
    }
    if (patch.ui) {
      this.mockConfig.ui = { ...this.mockConfig.ui, ...patch.ui };
      const { theme, language, poll_interval_ms } = this.mockConfig.ui;
      Object.assign(this.mockState.config_summary, { theme, language, poll_interval_ms });
    }
    this.mockState.config_summary.config_path = 'config.local.json（Mock 内存已保存）';
  }

  private projectedMockProfile(): ProfileDefinition {
    const { profile_name, vm, network, bridge } = structuredClone(this.mockConfig);
    const previous = this.mockProfiles.get(this.mockActiveProfile);
    return {
      id: this.mockActiveProfile, profile_name, vm, network, bridge: { ...bridge, locked_dir: previous?.bridge.locked_dir ?? '' },
      account_label: previous?.account_label ?? '',
      identity: previous?.identity ?? { vm_id: vm.vm_id, static_mac: '', guest_computer_name: '',
        guest_username: '', expected_timezone_id: '' },
    };
  }

  private mockProfileTemplate(): ProfileDefinition {
    const { profile_name, vm, network, bridge } = createInitialMockConfig();
    return {
      id: '', profile_name, vm, network, bridge: { ...bridge, locked_dir: '' }, account_label: '',
      identity: { vm_id: '', guest_username: '', guest_computer_name: '', static_mac: '', expected_timezone_id: '' },
    };
  }

  private prepareMockConfig(patch: Record<string, unknown>) {
    if (hasPlaintextConfigFields(patch)) throw new Error('请使用凭据文件引用');
    const config = mergeMock(this.mockConfig, patch, createInitialMockConfig());
    if (config.schema_version !== '1.1') throw new Error('配置版本无效');
    for (const service of config.companion_services) {
      const current = this.mockConfig.companion_services.find(({ id }) => id === service.id);
      for (const field of ['inspect_command', 'start_command', 'stop_command'] as const) {
        if (service[field].length && JSON.stringify(service[field]) !== JSON.stringify(current?.[field])) {
          throw new Error('请在本机配置文件中编辑可执行命令');
        }
      }
    }
    const previous = this.projectedMockProfile();
    const profile = { ...previous, profile_name: config.profile_name, vm: config.vm, network: config.network,
      bridge: { ...config.bridge, locked_dir: previous.bridge.locked_dir } };
    const profiles = new Map(this.mockProfiles).set(profile.id, profile);
    const error = mockProfileError(profile) || (this.mockCatalogRevision ? mockCollision(profiles.values()) : undefined);
    if (error) throw new Error(error);
    return { config, profile, previous };
  }

  private selectMockProfile(profile: ProfileDefinition): void {
    const { profile_name, vm, network, bridge: { locked_dir: _, ...bridge } } = structuredClone(profile);
    this.mockConfig = { ...this.mockConfig, profile_name, vm, network, bridge };
    this.mockState = createInitialMock(this.mockConfig);
    this.mockState.vm.rdp_state = 'disconnected';
    this.mockState.vm.rdp_resolution = '';
    this.mockState.vm.rdp_status_text = '待连接';
    Object.assign(this.mockState.vm, { state: 'Off', uptime_sec: 0, uptime_started_at: null,
      memory_assigned_mb: 0, memory_demand_mb: 0 });
    Object.assign(this.mockState.network, { gateway_state: 'unknown', actual_exit_ip: '', actual_country: '',
      colo: '', exit_verified: false, latency_ms: 0, last_checked_at: '',
      ports: this.mockConfig.network.probe_ports.map((port) => ({ ...port, open: false })) });
    this.mockState.bridge.sessions = [];
    this.mockState.bridge.live_job = null;
    this.mockCursor = {
      snapshot_epoch: globalThis.crypto?.randomUUID?.() ?? String(Date.now()),
      snapshot_rev: 0,
      revisions: Object.fromEntries(SNAPSHOT_SECTIONS.map((section) => [section, 0])) as SnapshotCursor['revisions'],
    };
    this.mockSemantics = this.mockSectionValues();
  }

  private mockCatalog(detail?: ProfileDefinition): ProfileCatalog {
    const profiles = this.mockCatalogRevision ? [...this.mockProfiles.values()] : [this.projectedMockProfile()];
    return {
      schema_version: this.mockCatalogRevision ? '2.0' : '1.1',
      active_profile_id: this.mockActiveProfile,
      catalog_revision: this.mockCatalogRevision,
      profiles: profiles.map(({ id, profile_name, account_label }) => ({ id, profile_name, account_label })),
      warnings: [],
      ...(detail ? { profile: detail } : {}),
    };
  }

  private mockBinding(profile: ProfileDefinition): string {
    const { vm, network, bridge, identity, account_label } = structuredClone(profile);
    const { memory_presets_mb: _, cpu_presets: _cpu, fixed_memory_presets_mb: _fixed, gpu_vram_presets_pct: _gpu, rdp: { host, port }, ...target } = vm;
    const { plan: __, default_model: ___, default_effort: ____, ...binding } = bridge;
    const { gateway_name: _____, probe_ports, ...route } = network;
    return JSON.stringify({ vm: { ...target, rdp: { host, port } },
      network: { ...route, probe_ports: probe_ports.map(({ id, host: listener, port: number }) => [id, listener, number]) },
      bridge: binding, identity, account_label });
  }

  private handleMockAction<T>(name: string, payload: Record<string, unknown>): ApiEnvelope<T> {
    const ok = <D,>(data: D): ApiEnvelope<T> => ({
      ok: true,
      data: structuredClone(data) as unknown as T,
      error: null,
      timestamp: nowIso(),
    });

    const fail = (code: string, message: string): ApiEnvelope<T> => ({
      ok: false, data: null, error: { code, message }, timestamp: nowIso(),
    });

    if (name === 'vm_apply_compute_preset' || name === 'vm_probe_gpu') {
      const allowed = name === 'vm_probe_gpu' ? ['expected_snapshot_epoch']
        : ['cpu_count', 'fixed_memory_mb', 'gpu_vram_percent', 'allow_restart', 'expected_snapshot_epoch'];
      const epoch = payload.expected_snapshot_epoch;
      if (Object.keys(payload).some((key) => !allowed.includes(key))
        || (epoch !== undefined && (typeof epoch !== 'string' || !epoch.trim()))) {
        return fail('INVALID_PAYLOAD', '请选择有效的算力档位');
      }
    }

    const fencedActions = [
      'save_config',
      'window_fullscreen',
      'update_rdp_layout',
      'vm_connect',
      'vm_disconnect',
      'vm_power',
      'vm_probe_gpu',
      'vm_apply_compute_preset',
      'vm_apply_memory_preset',
      'vm_toggle_clipboard',
      'network_verify',
      'network_restart_gateway',
      'service_action',
      'bridge_cancel_job',
      'bridge_restart_daemon',
      'bridge_reset_session',
      'bridge_reset_breaker',
      'bridge_refresh_quota',
      'bridge_update_plan_settings',
    ];
    if (fencedActions.includes(name)) {
      if (this.mockCatalogRevision && payload.expected_snapshot_epoch !== this.mockCursor.snapshot_epoch) {
        return fail('PROFILE_CHANGED', '当前工作区已切换，请刷新后重试');
      }
      if (
        payload.expected_snapshot_epoch !== undefined &&
        payload.expected_snapshot_epoch !== this.mockCursor.snapshot_epoch
      ) {
        return fail('PROFILE_CHANGED', '当前工作区已切换，请刷新后重试');
      }
    }

    switch (name) {
      case 'studio_run_audit': {
        const key = payload.profile_id;
        const rawAuditId = payload.audit_id;
        if (typeof key !== 'string' || !/^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/.test(key)
          || /^(con|prn|aux|nul|com[0-9]|lpt[0-9])$/.test(key)
          || typeof payload.catalog_revision !== 'number' || !Number.isSafeInteger(payload.catalog_revision)
          || payload.catalog_revision < 0
          || (rawAuditId !== undefined && (typeof rawAuditId !== 'string' || !/^[A-Za-z0-9_-]{8,64}$/.test(rawAuditId)))
        ) {
          return fail('INVALID_PAYLOAD', '审计请求无效');
        }
        if (payload.catalog_revision !== this.mockCatalogRevision) return fail('PROFILE_CHANGED', '工作区目录已变化');
        if (key !== this.mockActiveProfile && !this.mockProfiles.has(key)) return fail('NOT_FOUND', '工作区不存在');
        const resolvedAuditId =
          typeof rawAuditId === 'string'
            ? rawAuditId
            : globalThis.crypto?.randomUUID?.() ?? `audit_${Date.now()}`;
        this.mockActiveAuditId = resolvedAuditId;
        this.mockActiveAuditId = null;
        return ok({
          audit_id: resolvedAuditId,
          checks: ISOLATION_CHECKS.map((check) => ({
            check, status: 'skip', code: 'DEMO', summary: '演示模式下没有可检查的实际工作区。',
          })),
        });
      }
      case 'studio_cancel_audit': {
        const rawAuditId = payload.audit_id;
        if (rawAuditId !== undefined && (typeof rawAuditId !== 'string' || !/^[A-Za-z0-9_-]{8,64}$/.test(rawAuditId))) {
          return fail('INVALID_PAYLOAD', '审计 ID 无效');
        }
        if (this.mockCatalogRevision && typeof rawAuditId !== 'string') {
          return fail('CONFIG_INVALID', '缺少审计 ID');
        }
        if (!this.mockActiveAuditId || (typeof rawAuditId === 'string' && rawAuditId !== this.mockActiveAuditId)) {
          return ok({ cancelled: false });
        }
        this.mockActiveAuditId = null;
        return ok({ cancelled: true });
      }
      case 'profile_list': {
        const key = payload.profile_id;
        const profile = key === this.mockActiveProfile ? this.projectedMockProfile() : this.mockProfiles.get(String(key));
        if (key !== undefined && !profile) return fail('NOT_FOUND', '工作区不存在');
        return ok(this.mockCatalog(key === undefined ? undefined : profile));
      }
      case 'profile_create':
      case 'profile_update':
      case 'profile_remove':
      case 'switch_profile': {
        if (payload.catalog_revision !== this.mockCatalogRevision) return fail('PROFILE_CHANGED', '工作区目录已变化');
        const id = typeof payload.profile_id === 'string' ? payload.profile_id : '';
        const migrate = name === 'profile_create' && payload.migrate === true;
        if (!migrate && (!PROFILE_ID.test(id) || DEVICE_ID.test(id))) return fail('INVALID_PAYLOAD', '工作区 ID 无效');
        const active = this.projectedMockProfile();
        const profiles = new Map(this.mockProfiles).set(active.id, active);
        const previous = profiles.get(id);
        const legacy = this.mockCatalogRevision === 0;
        if (name === 'switch_profile') {
          if (!previous) return fail('NOT_FOUND', '工作区不存在');
          if (id !== this.mockActiveProfile) {
            this.mockProfiles = profiles;
            this.mockActiveProfile = id;
            this.selectMockProfile(previous);
          }
          return ok(this.fullMockSnapshot());
        }
        if (migrate) {
          if (payload.legacy_profile !== undefined) return fail('CONFIG_INVALID', '仅在创建工作区时登记旧工作区');
          if (legacy) {
            this.mockProfiles = profiles;
            this.mockCatalogRevision = 1;
            this.selectMockProfile(active);
          }
          return ok(this.mockCatalog());
        }
        if ((name === 'profile_update' || name === 'profile_remove') && !previous) {
          return fail('NOT_FOUND', '工作区不存在');
        }
        if (name === 'profile_remove') {
          if (legacy || id === this.mockActiveProfile || profiles.size === 1) {
            return fail('CONFIG_INVALID', '请选择非当前工作区');
          }
          profiles.delete(id);
          this.mockProfiles = profiles;
          this.mockCatalogRevision += 1;
          return ok(this.mockCatalog());
        }
        if (name === 'profile_create' && previous) return fail('CONFIG_INVALID', '工作区 ID 已存在');
        const patch = payload.profile;
        if (!object(patch)) return fail('INVALID_PAYLOAD', '请输入配置对象');
        if (hasPlaintextConfigFields(patch)) return fail('CONFIG_INVALID', '请使用凭据文件引用');
        if (name === 'profile_update' && legacy) return fail('CONFIG_INVALID', '请先启用多工作区');

        const template = this.mockProfileTemplate();
        const base = previous ?? { ...template, id, profile_name: id,
          vm: { ...template.vm, vm_name: '' }, bridge: { ...template.bridge, enabled: false } };
        let updated: ProfileDefinition;
        try {
          if (payload.legacy_profile !== undefined) {
            const pins = payload.legacy_profile;
            if (!legacy || name !== 'profile_create' || !object(pins) || hasPlaintextConfigFields(pins)
              || Object.keys(pins).some((key) => !['account_label', 'identity', 'bridge'].includes(key))
              || ('bridge' in pins && (!object(pins.bridge) || Object.keys(pins.bridge).some((key) => key !== 'locked_dir')))) {
              return fail('CONFIG_INVALID', '旧工作区只接受账号、身份和受保护目录绑定');
            }
            const enrolled = mergeMock(active, pins, template);
            if (!enrolled.vm.vm_id) enrolled.vm.vm_id = enrolled.identity.vm_id;
            if (!enrolled.identity.vm_id) enrolled.identity.vm_id = enrolled.vm.vm_id;
            const error = mockProfileError(enrolled);
            if (error) return fail('CONFIG_INVALID', error);
            profiles.set(enrolled.id, enrolled);
          }
          updated = mergeMock(base, patch, template);
          if (updated.id !== id) return fail('CONFIG_INVALID', '工作区 ID 不能修改');
          const vmIdPatched = object(patch.vm) && 'vm_id' in patch.vm;
          const pinPatched = object(patch.identity) && 'vm_id' in patch.identity;
          if (vmIdPatched && !pinPatched) updated.identity.vm_id = updated.vm.vm_id;
          if (pinPatched && !vmIdPatched) updated.vm.vm_id = updated.identity.vm_id;
        } catch (error) {
          return fail('CONFIG_INVALID', error instanceof Error ? error.message : '配置无效');
        }
        const identityChanged = previous && (
          JSON.stringify(previous.identity) !== JSON.stringify(updated.identity)
          || VM_IDENTITY.some((key) => previous.vm[key] !== updated.vm[key])
        );
        if (identityChanged && payload.confirm_binding !== true) {
          return fail('CONFIRM_BINDING_REQUIRED', '请确认身份绑定变更');
        }
        if (identityChanged && id === this.mockActiveProfile && ['connected', 'connecting'].includes(this.mockState.vm.rdp_state)) {
          return fail('CONFIG_INVALID', '请先断开当前远程桌面');
        }
        profiles.set(id, updated);
        const error = mockProfileError(updated) || mockCollision(profiles.values());
        if (error) return fail('CONFIG_INVALID', error);
        const bindingChanged = !previous || this.mockBinding(previous) !== this.mockBinding(updated);
        if (bindingChanged) this.mockCatalogRevision += 1;
        this.mockProfiles = profiles;
        if (legacy) {
          this.selectMockProfile(profiles.get(active.id) ?? active);
        } else if (id === this.mockActiveProfile) {
          if (bindingChanged) this.selectMockProfile(updated);
          else {
            const { locked_dir: _, ...bridge } = updated.bridge;
            this.applyConfigToMockSnapshot({ profile_name: updated.profile_name, vm: updated.vm,
              network: updated.network, bridge });
          }
        }
        return ok(this.mockCatalog());
      }
      case 'validate_config': {
        try {
          this.prepareMockConfig(payload);
          return ok({ valid: true, errors: [], warnings: [] });
        } catch (error) {
          return ok({ valid: false, errors: [error instanceof Error ? error.message : '配置无效'], warnings: [] });
        }
      }
      case 'save_config': {
        const { expected_snapshot_epoch: _, ...patch } = payload;
        const vm = patch.vm;
        const currentVm = this.mockConfig.vm;
        if (this.mockCatalogRevision && object(vm)
          && VM_IDENTITY.some((key) => key in vm && vm[key] !== currentVm[key])) {
          return fail('CONFIRM_BINDING_REQUIRED', '请在工作区编辑器中确认身份变更');
        }
        try {
          const { config, previous, profile } = this.prepareMockConfig(patch);
          this.applyConfigToMockSnapshot(config);
          if (this.mockCatalogRevision) {
            this.mockProfiles.set(profile.id, profile);
            if (this.mockBinding(previous) !== this.mockBinding(profile)) {
              this.mockCatalogRevision += 1;
              this.selectMockProfile(profile);
            }
          }
          return ok(this.mockConfig);
        } catch (error) {
          return fail('CONFIG_INVALID', error instanceof Error ? error.message : '配置无效');
        }
      }

      case 'bridge_update_plan_settings': {
        const plan = payload as unknown as PlanSettingsPayload;
        if ('default_effort' in plan) {
          if (typeof plan.default_effort !== 'string' || !EFFORTS.includes(plan.default_effort)) {
            return fail('INVALID_PAYLOAD', '思考强度无效');
          }
          this.mockConfig.bridge.default_effort = plan.default_effort;
          this.mockState.bridge.default_effort = plan.default_effort;
          return ok(this.mockState.bridge);
        }
        if (typeof plan.plan_label !== 'string' || !plan.plan_label.trim()
          || [plan.has_five_hour_limit, plan.has_weekly_limit, plan.has_weekly_opus_limit].some((value) => typeof value !== 'boolean')) {
          return fail('INVALID_PAYLOAD', '套餐设置无效');
        }
        this.mockConfig.bridge.plan.label = plan.plan_label;
        this.mockConfig.bridge.plan.has_five_hour_limit = Boolean(plan.has_five_hour_limit);
        this.mockConfig.bridge.plan.has_weekly_limit = Boolean(plan.has_weekly_limit);
        this.mockConfig.bridge.plan.has_weekly_opus_limit = Boolean(plan.has_weekly_opus_limit);
        this.mockState.bridge.quota.plan_label = this.mockConfig.bridge.plan.label;
        this.mockState.bridge.quota.five_hour.enabled = this.mockConfig.bridge.plan.has_five_hour_limit;
        this.mockState.bridge.quota.weekly.enabled = this.mockConfig.bridge.plan.has_weekly_limit;
        this.mockState.bridge.quota.weekly.opus_enabled = this.mockConfig.bridge.plan.has_weekly_opus_limit;
        return ok(structuredClone(this.mockState.bridge));
      }

      case 'vm_connect':
        if (this.mockState.vm.state !== 'Running') this.mockState.vm.uptime_started_at = nowIso();
        this.mockState.vm.state = 'Running';
        if (this.mockState.vm.memory_assigned_mb === 0) {
          this.mockState.vm.memory_assigned_mb = this.mockState.vm.memory_startup_mb;
          this.mockState.vm.memory_demand_mb = 2048;
        }
        this.mockState.vm.rdp_state = 'connected';
        this.mockState.vm.rdp_status_text = '已连接 · 画面自适应';
        return ok({ status: 'connected', message: '已连接预览桌面' });

      case 'vm_disconnect':
        this.mockState.vm.rdp_state = 'disconnected';
        this.mockState.vm.rdp_status_text = '待连接';
        return ok({ status: 'disconnected' });

      case 'vm_probe_gpu': {
        const { vm } = this.mockState;
        const summary = vm.state !== 'Running' ? 'VM_OFF' : vm.gpu_partition.state === 'attached' ? 'READY' : 'UNATTACHED';
        const check = summary === 'READY' ? 'pass' : 'skip';
        vm.gpu_partition.probe = {
          probed_at: nowIso(), summary_code: summary,
          checks: { pnp: check, dx12: check, cuda: check, nvenc: check, vulkan: check, opengl: check },
        };
        return ok(vm.gpu_partition.probe);
      }
      case 'vm_power': {
        const action = payload.action;
        if (action !== 'start' && action !== 'stop' && action !== 'restart') return fail('INVALID_PAYLOAD', '电源操作无效');
        if (('force' in payload && typeof payload.force !== 'boolean') || (payload.force && action === 'start')) {
          return fail('INVALID_PAYLOAD', '电源操作参数无效');
        }
        const { bridge } = this.mockState;
        if (bridge.enabled && action !== 'start') {
          if (!payload.force && (bridge.live_job?.active || bridge.active_job_id || bridge.queues.queued || bridge.queues.running)) {
            return fail('ACTION_BUSY', '桥接任务正在进行，请先到「Claude 桥接」选择「停止并保稿」，完成后再试。');
          }
          if (payload.force) {
            bridge.queues.queued = bridge.queues.running = 0;
            bridge.active_job_id = bridge.active_job_stage = null;
            if (bridge.live_job?.active) {
              Object.assign(bridge.live_job, { active: false, stage: 'finished', phase: 'cancelled',
                terminal_state: 'cancelled', cancel_requested: true, finished_at: nowIso() });
            }
          }
        }
        if (action !== 'start' || this.mockState.vm.state !== 'Running') this.mockState.vm.gpu_partition.probe = null;
        if (action === 'stop') {
          this.mockState.vm.state = 'Off';
          this.mockState.vm.rdp_state = 'disconnected';
          this.mockState.vm.rdp_status_text = '虚拟机已关机';
          this.mockState.vm.memory_assigned_mb = 0;
          this.mockState.vm.memory_demand_mb = 0;
          this.mockState.vm.uptime_sec = 0;
          this.mockState.vm.uptime_started_at = null;
        } else if (action === 'restart' || this.mockState.vm.state !== 'Running') {
          this.mockState.vm.state = 'Running';
          this.mockState.vm.memory_assigned_mb = this.mockState.vm.memory_startup_mb;
          this.mockState.vm.memory_demand_mb = 2048;
          this.mockState.vm.rdp_status_text = '待连接';
          this.mockState.vm.uptime_sec = 0;
          this.mockState.vm.uptime_started_at = nowIso();
          this.mockState.vm.rdp_state = 'disconnected';
        }
        return ok(this.mockState.vm);
      }

      case 'vm_apply_compute_preset':
      case 'vm_apply_memory_preset': {
        const { vm, config_summary: presets } = this.mockState;
        const { cpu_count: cpu, fixed_memory_mb: fixed, gpu_vram_percent: pct, allow_restart = false } = payload;
        const legacy = name === 'vm_apply_memory_preset';
        const preset = legacy ? presets.memory_presets_mb.find((p) => p.id === payload.preset_id) : undefined;
        if (typeof allow_restart !== 'boolean'
          || (legacy ? typeof payload.preset_id !== 'string' || !payload.preset_id || cpu !== undefined || fixed !== undefined
            : cpu === undefined && fixed === undefined && pct === undefined)
          || (pct !== undefined && (legacy || typeof pct !== 'number' || !Number.isInteger(pct) || !presets.gpu_vram_presets_pct.includes(pct)))
          || (cpu !== undefined && (typeof cpu !== 'number' || !Number.isInteger(cpu) || !presets.cpu_presets.includes(cpu)))
          || (fixed !== undefined && (typeof fixed !== 'number' || !Number.isInteger(fixed) || !presets.fixed_memory_presets_mb.includes(fixed)))) {
          return fail('INVALID_PAYLOAD', '请选择有效的算力档位');
        }
        if (pct !== undefined && vm.gpu_partition.state !== 'attached') return fail('GPU_NOT_ATTACHED', '请先开启显卡直通');
        if (legacy && !preset) {
          return fail('NOT_FOUND', '未找到指定档位');
        }
        const lock = preset && dynamicLock(vm);
        if (lock) return fail(lock.code, lock.message);
        if (vm.state !== 'Running' && vm.state !== 'Off') {
          return fail('VM_STATE_UNSUPPORTED', '请在运行中或关机时应用配置');
        }
        const running = vm.state === 'Running';
        if (running && !allow_restart) return fail('CONFIRM_RESTART_REQUIRED', '请确认重启虚拟机');
        const startup = preset?.startup_mb ?? fixed ?? vm.memory_startup_mb;
        if (pct !== undefined) {
          const gpu = vm.gpu_partition;
          gpu.quota_mode = 'capped';
          gpu.vram_quota_pct = pct;
          gpu.vram_quota_mb = gpu.host_vram_mb ? Math.round(gpu.host_vram_mb * pct / 100) : null;
        }
        if (running) vm.gpu_partition.probe = null;
        if (cpu !== undefined) vm.cpu_count = cpu;
        if (preset || fixed !== undefined) {
          vm.dynamic_memory = Boolean(preset);
          vm.memory_startup_mb = startup;
          vm.memory_min_mb = preset?.min_mb ?? startup;
          vm.memory_max_mb = preset?.max_mb ?? startup;
        }
        vm.memory_assigned_mb = running ? startup : 0;
        if (running) {
          vm.uptime_sec = 0;
          vm.uptime_started_at = nowIso();
          vm.rdp_attached = false;
          vm.rdp_state = 'disconnected';
          vm.rdp_status_text = '待连接';
          vm.rdp_resolution = '';
        }
        return ok(vm);
      }

      case 'vm_toggle_clipboard':
        if (typeof payload.enabled !== 'boolean') return fail('INVALID_PAYLOAD', '剪贴板设置无效');
        this.mockConfig.vm.rdp.redirect_clipboard = Boolean(payload.enabled);
        this.mockState.vm.policies.clipboard_enabled = Boolean(payload.enabled);
        return ok(this.mockState.vm.policies);

      case 'network_verify':
      case 'network_restart_gateway':
        this.mockState.network.gateway_state = 'online';
        this.mockState.network.actual_exit_ip = this.mockConfig.network.expected_exit_ip;
        this.mockState.network.actual_country = this.mockConfig.network.expected_country.toUpperCase();
        this.mockState.network.exit_verified = Boolean(this.mockState.network.actual_exit_ip);
        this.mockState.network.ports = this.mockState.network.ports.map((port) => ({ ...port, open: true }));
        this.mockState.network.latency_ms = 30 + Math.floor(Math.random() * 19);
        this.mockState.network.last_checked_at = nowIso();
        return ok(this.mockState.network);

      case 'service_action': {
        if (typeof payload.id !== 'string' || typeof payload.action !== 'string'
          || !['inspect', 'start', 'stop'].includes(payload.action)) return fail('INVALID_PAYLOAD', '服务操作无效');
        const svc = this.mockState.companion_services.find((s) => s.id === payload.id);
        if (svc) {
          if (payload.action === 'stop') {
            svc.running = false;
            svc.healthy = false;
            svc.summary = '已停止';
          } else {
            svc.running = true;
            svc.healthy = true;
            svc.summary = `固定出口 · ${this.mockState.network.actual_exit_ip} (${this.mockState.network.actual_country})`;
          }
          svc.last_checked_at = nowIso();
        }
        return ok(svc ?? null);
      }

      case 'bridge_cancel_job': {
        const id = payload.job_id;
        if (id !== undefined && id !== null &&
          (typeof id !== 'string' || !/^job-\d{8}-\d{6}-[0-9a-f]{8}$/.test(id))) {
          return fail('INVALID_PAYLOAD', '任务 ID 格式无效');
        }
        const bridge = this.mockState.bridge;
        const live = bridge.live_job;
        const activeId = (live?.active ? live.job_id : null) || bridge.active_job_id || null;
        if (!activeId || (typeof id === 'string' && id !== activeId)) {
          return fail('NO_ACTIVE_JOB', '当前没有正在执行的桥接任务。');
        }
        const job = live?.active ? live : pendingBridgeJob(bridge);
        job.cancel_requested = true;
        job.updated_at = nowIso();
        job.recent_events = [...job.recent_events.slice(-11), {
          at_ms: job.elapsed_ms, kind: 'cancel', summary: '收到平滑停止请求，正在安全回收产物',
        }];
        bridge.live_job = job;
        return ok(bridge);
      }

      case 'bridge_reset_breaker':
        this.mockState.bridge.circuit_breaker = { tripped: false, reason: '', until: null };
        return ok(this.mockState.bridge);

      case 'bridge_reset_session':
        if (typeof payload.slug !== 'string' || !payload.slug) return fail('INVALID_PAYLOAD', '会话名称无效');
        if (payload.slug === '*') {
          this.mockState.bridge.sessions = [];
        } else {
          this.mockState.bridge.sessions = this.mockState.bridge.sessions.filter((s) => s.slug !== payload.slug);
        }
        return ok(this.mockState.bridge);

      case 'bridge_restart_daemon':
        this.mockState.bridge.daemon_healthy = this.mockState.bridge.enabled;
        this.mockState.bridge.daemon_stale = false;
        this.mockState.bridge.heartbeat_at = nowIso();
        this.mockState.bridge.heartbeat_age_sec = 0;
        return ok(this.mockState.bridge);

      case 'bridge_refresh_quota':
        if (this.mockState.bridge.quota.source === 'official_sync') {
          this.mockState.bridge.quota.sampled_at = nowIso();
        }
        return ok(structuredClone(this.mockState.bridge));

      case 'window_fullscreen':
        return ok({ fullscreen: Boolean(payload.fullscreen) });

      case 'update_rdp_layout':
        return ok({
          attached: this.mockState.vm.rdp_state === 'connected',
          connection_state: this.mockState.vm.rdp_state === 'connected' ? 1 : 0,
          status_text: this.mockState.vm.rdp_status_text,
          resolution: `${Math.round(Number(payload.width || 1280))}x${Math.round(Number(payload.height || 720))}`,
        });

      default:
        return {
          ok: false,
          data: null,
          error: { code: 'NOT_FOUND', message: `未知操作：${name}` },
          timestamp: nowIso(),
        };
    }
  }
}

export const bridgeClient = new StudioBridgeClient();

export function cancelBridgeJob(
  jobId?: string | null,
  expectedSnapshotEpoch?: string
): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
  return bridgeClient.cancelBridgeJob(jobId, expectedSnapshotEpoch);
}
