import { DEFAULT_CPUS, DEFAULT_FIXED_MB, dynamicLock } from '../utils/compute';
import { hasPlaintextConfigFields } from '../utils/configAi';
import { ISOLATION_CHECKS } from '../types/api';
import type {
  ApiEnvelope,
  AppearanceSettings,
  CockpitSnapshot,
  ComputePresetRequest,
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
  WorkspaceApplyPayload,
  WorkspaceApplyResult,
  WorkspaceBindPayload,
  WorkspaceBindResult,
  WorkspaceBrowseResult,
  WorkspaceDiffFile,
  WorkspaceDiffResult,
  WorkspaceDiscardPayload,
  WorkspaceDiscardResult,
  WorkspaceListResult,
  WorkspacePollResult,
  WorkspaceProject,
  WorkspaceRunPayload,
  WorkspaceRunResult,
  WorkspaceRunState,
  WorkspaceScanResult,
  WorkspaceScanViolation,
  WorkspaceStreamEvent,
  WorkspaceUnbindResult,
  WorkspaceUpdatePayload,
  WorkspaceUpdateResult,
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
        { id: 'vm_relay', label: '虚拟机隔离转发', host: '172.16.0.1', port: 8080 },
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

function createInitialMock(cfg: EditableConfig): CockpitSnapshot {
  const presets = cfg.vm.memory_presets_mb;
  const memory = presets.find((preset) => preset.id === 'balanced') ?? presets[0];
  return {
    mode: 'mock',
    profile_name: cfg.profile_name,
    vm: {
      name: cfg.vm.vm_name,
      state: 'Running',
      uptime_sec: 5420,
      uptime_started_at: futureIso(-5420 / 3600),
      cpu_count: 4,
      dynamic_memory: Boolean(memory),
      gpu_partition: { state: 'detached', adapter_count: 0 },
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
  if (!EFFORTS.includes(bridge.default_effort) || !['opus', 'sonnet'].includes(bridge.default_model)) {
    return '桥接模型或思考强度无效';
  }
}

/* ==========================================================================
   Pure-browser AF_HYPERV Workspace simulator (Mock transport only)
   ========================================================================== */

const MOCK_WORKSPACE_FENCED = [
  'workspace_bind',
  'workspace_update',
  'workspace_unbind',
  'workspace_scan',
  'workspace_run',
  'workspace_cancel',
  'workspace_apply',
  'workspace_discard',
];

type MockResult = { ok: true; data: unknown } | { ok: false; code: string; message: string };

interface MockTreeFile {
  path: string;
  bytes: number;
  nonAsciiLine?: number;
  nonAsciiSample?: string;
  secretLine?: number;
}

interface MockScriptStep {
  at: number;
  kind: WorkspaceStreamEvent['kind'];
  title: string;
  text: string;
  meta?: Record<string, unknown>;
}

interface MockRunRecord {
  run: WorkspaceRunState;
  startedMs: number;
  script: MockScriptStep[];
  cursor: number;
  events: WorkspaceStreamEvent[];
  syncDoneAt: number;
}

const MOCK_BUILTIN_IGNORES: Record<string, number> = {
  '.git/': 214,
  'node_modules/': 1873,
  '.env*': 2,
  'dist/': 18,
  '*.pem / *.key': 1,
};

function mockId(prefix: string): string {
  const raw = globalThis.crypto?.randomUUID?.() ?? `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}${raw.replace(/-/g, '').slice(0, 12)}`;
}

function mockUuid(): string {
  return globalThis.crypto?.randomUUID?.()
    ?? `${Math.random().toString(16).slice(2, 10)}-0000-4000-8000-${Date.now().toString(16).padStart(12, '0').slice(-12)}`;
}

function mockSha(): string {
  let out = '';
  while (out.length < 64) out += Math.floor(Math.random() * 0xffffffff).toString(16).padStart(8, '0');
  return out.slice(0, 64);
}

function mockSlug(value: string): string {
  return value
    .normalize('NFKD')
    .replace(/[^\x20-\x7e]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48);
}

function mockGlobMatch(pattern: string, path: string): boolean {
  const p = pattern.trim().replaceAll('\\', '/').replace(/^\.?\/+/, '');
  if (!p) return false;
  if (p.endsWith('/')) {
    const dir = p;
    return path.startsWith(dir) || path.includes(`/${dir}`);
  }
  const escape = (s: string) => s.replace(/[.+?^${}()|[\]\\]/g, '\\$&');
  const source = p
    .split('**')
    .map((part) => part.split('*').map(escape).join('[^/]*'))
    .join('.*');
  const re = new RegExp(`^${source}$`);
  const base = path.split('/').pop() ?? path;
  return re.test(path) || (!p.includes('/') && re.test(base)) || path.startsWith(`${p}/`);
}

function diffStats(diff: string): { additions: number; deletions: number } {
  let additions = 0;
  let deletions = 0;
  for (const line of diff.split('\n')) {
    if (line.startsWith('+++') || line.startsWith('---')) continue;
    if (line.startsWith('+')) additions += 1;
    else if (line.startsWith('-')) deletions += 1;
  }
  return { additions, deletions };
}

function buildMockTree(demo: boolean): MockTreeFile[] {
  const files: MockTreeFile[] = [
    { path: 'package.json', bytes: 1_842 },
    { path: 'package-lock.json', bytes: 212_480 },
    { path: 'README.md', bytes: 6_412 },
    { path: 'tsconfig.json', bytes: 688 },
    { path: 'vite.config.ts', bytes: 412 },
    { path: 'index.html', bytes: 534 },
    { path: 'src/main.tsx', bytes: 1_204 },
    { path: 'src/App.tsx', bytes: 8_930 },
    { path: 'src/components/TaskList.tsx', bytes: 4_812 },
    { path: 'src/components/TaskItem.tsx', bytes: 2_366 },
    { path: 'src/components/Timer.tsx', bytes: 3_120 },
    { path: 'src/utils/time.ts', bytes: 1_418 },
    { path: 'src/utils/format.ts', bytes: 986 },
    { path: 'src/legacy/oldTime.js', bytes: 214 },
    { path: 'src/i18n/en-US.ts', bytes: 2_044 },
    ...(demo
      ? [
          { path: 'src/i18n/zh-CN.ts', bytes: 2_312, nonAsciiLine: 7, nonAsciiSample: '工作台' },
          { path: 'docs/使用说明.md', bytes: 4_120, nonAsciiLine: 1, nonAsciiSample: '# 使用说明' },
          { path: 'scripts/deploy.ps1', bytes: 1_986, secretLine: 12 },
        ]
      : [{ path: 'scripts/deploy.ps1', bytes: 1_402 }]),
    { path: 'src/styles/app.css', bytes: 7_902 },
    { path: 'docs/architecture.md', bytes: 9_310 },
    { path: 'public/favicon.svg', bytes: 1_102 },
    { path: 'tests/time.spec.ts', bytes: 1_506 },
    { path: 'logs/dev-server.log', bytes: 48_210 },
  ];
  for (let i = 1; i <= 24; i += 1) {
    files.push({ path: `src/features/feature-${String(i).padStart(2, '0')}/index.ts`, bytes: 1_200 + ((i * 937) % 4_800) });
  }
  return files;
}

const MOCK_DIFF_TIME = `diff --git a/src/utils/time.ts b/src/utils/time.ts
index 3f2a9c1..b81e0d4 100644
--- a/src/utils/time.ts
+++ b/src/utils/time.ts
@@ -1,14 +1,24 @@
-export function formatDuration(ms: number): string {
-  const s = Math.floor(ms / 1000);
-  return \`\${Math.floor(s / 60)}:\${s % 60}\`;
-}
+const pad = (value: number) => String(value).padStart(2, '0');
+
+/**
+ * Format a millisecond duration as H:MM:SS or M:SS with zero padding.
+ * Negative or non-finite input collapses to 0:00.
+ */
+export function formatDuration(ms: number): string {
+  if (!Number.isFinite(ms) || ms <= 0) return '0:00';
+  const total = Math.floor(ms / 1000);
+  const hours = Math.floor(total / 3600);
+  const minutes = Math.floor((total % 3600) / 60);
+  const seconds = total % 60;
+  return hours > 0 ? \`\${hours}:\${pad(minutes)}:\${pad(seconds)}\` : \`\${minutes}:\${pad(seconds)}\`;
+}
 
 export function startOfDay(date: Date): Date {
   const copy = new Date(date);
   copy.setHours(0, 0, 0, 0);
   return copy;
 }
@@ -22,6 +32,10 @@ export function isSameDay(a: Date, b: Date): boolean {
   return startOfDay(a).getTime() === startOfDay(b).getTime();
 }
+
+export function clampProgress(value: number): number {
+  return Math.min(1, Math.max(0, value));
+}
`;

const MOCK_DIFF_TEST = `diff --git a/src/utils/time.test.ts b/src/utils/time.test.ts
new file mode 100644
index 0000000..9c4e2aa
--- /dev/null
+++ b/src/utils/time.test.ts
@@ -0,0 +1,19 @@
+import { describe, expect, it } from 'vitest';
+import { clampProgress, formatDuration } from './time';
+
+describe('formatDuration', () => {
+  it('pads seconds', () => {
+    expect(formatDuration(65_000)).toBe('1:05');
+  });
+  it('switches to hours', () => {
+    expect(formatDuration(3_725_000)).toBe('1:02:05');
+  });
+  it('guards invalid input', () => {
+    expect(formatDuration(Number.NaN)).toBe('0:00');
+  });
+});
+
+describe('clampProgress', () => {
+  it('clamps to [0, 1]', () => expect([clampProgress(-1), clampProgress(2)]).toEqual([0, 1]));
+});
+
`;

const MOCK_DIFF_README = `diff --git a/README.md b/README.md
index a91be03..4c07d1f 100644
--- a/README.md
+++ b/README.md
@@ -12,7 +12,9 @@ npm run dev
 ## Utilities
 
-- \`formatDuration(ms)\` formats a duration as \`m:ss\`.
+- \`formatDuration(ms)\` formats a duration as \`m:ss\` or \`h:mm:ss\` with zero padding.
+- \`clampProgress(value)\` clamps a progress ratio into \`[0, 1]\`.
+
 ## Testing
 
 Run \`npm test\` to execute the Vitest suite.
`;

const MOCK_DIFF_LEGACY = `diff --git a/src/legacy/oldTime.js b/src/legacy/oldTime.js
deleted file mode 100644
index 7a1c0e2..0000000
--- a/src/legacy/oldTime.js
+++ /dev/null
@@ -1,5 +0,0 @@
-// Deprecated: superseded by src/utils/time.ts
-module.exports.formatDuration = function (ms) {
-  var s = Math.floor(ms / 1000);
-  return Math.floor(s / 60) + ':' + (s % 60);
-};
`;

function buildMockDiffFiles(): WorkspaceDiffFile[] {
  const rows: Array<Pick<WorkspaceDiffFile, 'path' | 'op' | 'unified_diff'> & { conflict?: string }> = [
    { path: 'src/utils/time.ts', op: 'modified', unified_diff: MOCK_DIFF_TIME },
    { path: 'src/utils/time.test.ts', op: 'added', unified_diff: MOCK_DIFF_TEST },
    {
      path: 'README.md',
      op: 'modified',
      unified_diff: MOCK_DIFF_README,
      conflict: '宿主机 README.md 在任务执行期间被修改（基线 SHA-256 与当前文件不一致），直接合入会覆盖你的本地改动。',
    },
    { path: 'src/legacy/oldTime.js', op: 'deleted', unified_diff: MOCK_DIFF_LEGACY },
  ];
  return rows.map((row) => ({
    path: row.path,
    op: row.op,
    conflict: Boolean(row.conflict),
    conflict_reason: row.conflict ?? '',
    stats: diffStats(row.unified_diff),
    unified_diff: row.unified_diff,
    base_sha256: row.op === 'added' ? '' : mockSha(),
    new_sha256: row.op === 'deleted' ? '' : mockSha(),
  }));
}

/**
 * v2.2.0 `--include-partial-messages` simulation: each assistant `text` step is
 * streamed as small `text_delta` chunks (split on code points, so surrogate
 * pairs never break) followed by the finalized block flagged `from_final`.
 * Later steps are shifted so the stream never interleaves with other events.
 */
function expandTextDeltas(steps: MockScriptStep[]): MockScriptStep[] {
  const out: MockScriptStep[] = [];
  let shift = 0;
  for (const step of steps) {
    const at = step.at + shift;
    if (step.kind !== 'text' || !step.text) {
      out.push({ ...step, at });
      continue;
    }
    const points = Array.from(step.text);
    let cursor = 0;
    let t = at;
    let index = 0;
    while (cursor < points.length) {
      const size = 3 + ((index * 7) % 6);
      out.push({ at: t, kind: 'text_delta', title: 'delta', text: points.slice(cursor, cursor + size).join(''), meta: {} });
      cursor += size;
      t += 38;
      index += 1;
    }
    out.push({ ...step, at: t + 60, meta: { ...step.meta, from_final: true } });
    shift += t + 60 - at;
  }
  return out;
}

class MockWorkspaceSim {
  private projects: WorkspaceProject[] = [];
  private demoProjectId = 'ws-claudevm-demo';
  private demoTree = buildMockTree(true);
  private plainTree = buildMockTree(false);
  private diffs = new Map<string, { run_id: string; files: Map<string, WorkspaceDiffFile> }>();
  private runs = new Map<string, MockRunRecord>();
  private latestRunId: string | null = null;
  private browseCount = 0;

  constructor() {
    const id = this.demoProjectId;
    this.projects.push({
      id,
      name: 'claudevm-demo-app',
      slug: 'claudevm-demo-app',
      host_path: 'D:\\Projects\\claudevm-demo-app',
      isolation_mode: 'git_worktree',
      shadow_path: 'C:\\ClaudeVM\\workspaces\\claudevm-demo-app\\worktree',
      branch_name: 'claudevm/claudevm-demo-app',
      strict_ascii: false,
      // The demo keeps its seeded credential-like script out of the airlock by default;
      // remove this pattern in 「规则设置」 to see the secret gate block a run.
      ignore_patterns: ['logs/', '*.log', 'scripts/deploy.ps1'],
      last_synced_at: new Date(Date.now() - 2 * 3600 * 1000).toISOString(),
      last_session_id: '5f3c9a7e-2b14-4d8e-9a61-0c7d2e4b8f13',
      pending_changes_count: 0,
    });
  }

  handle(name: string, payload: Record<string, unknown>): MockResult {
    const ok = (data: unknown): MockResult => ({ ok: true, data });
    const fail = (code: string, message: string): MockResult => ({ ok: false, code, message });
    const projectId = typeof payload.project_id === 'string' ? payload.project_id : '';
    const project = this.projects.find((p) => p.id === projectId);

    switch (name) {
      case 'workspace_list': {
        this.advanceAll();
        const active = this.latestRunId ? this.runs.get(this.latestRunId) : undefined;
        const live = active && (active.run.status === 'syncing' || active.run.status === 'running') ? active.run : null;
        return ok({
          transport_mode: 'mock',
          agent_built: true,
          agent_reachable: true,
          projects: this.projects,
          active_run: live,
        } satisfies WorkspaceListResult);
      }

      case 'workspace_browse_dir': {
        this.browseCount += 1;
        const picks = ['D:\\Work\\nas-dashboard', 'E:\\Code\\miku-stage-visualizer', 'D:\\Work\\ha-dehumidifier-bridge'];
        return ok({ path: picks[(this.browseCount - 1) % picks.length], cancelled: false } satisfies WorkspaceBrowseResult);
      }

      case 'workspace_bind': {
        const hostPath = typeof payload.host_path === 'string' ? payload.host_path.trim() : '';
        if (!hostPath) return fail('INVALID_PAYLOAD', '请填写宿主机项目目录');
        if (/^(?:\\\\|\/\/)/.test(hostPath)) return fail('CONFIG_INVALID', '不支持 UNC / 网络共享路径，请选择本地磁盘上的目录');
        if (!/^[A-Za-z]:[\\/]/.test(hostPath)) return fail('CONFIG_INVALID', '请填写本地绝对路径（如 D:\\Projects\\my-app）');
        const normalized = hostPath.replace(/[\\/]+$/, '').toLowerCase();
        if (this.projects.some((p) => p.host_path.replace(/[\\/]+$/, '').toLowerCase() === normalized)) {
          return fail('CONFIG_INVALID', '该目录已绑定为工作台项目');
        }
        const folder = hostPath.replace(/[\\/]+$/, '').split(/[\\/]/).pop() ?? 'project';
        const displayName = typeof payload.name === 'string' && payload.name.trim() ? payload.name.trim() : folder;
        let slug = mockSlug(typeof payload.slug === 'string' && payload.slug.trim() ? payload.slug : displayName)
          || mockSlug(folder) || `project-${this.projects.length + 1}`;
        while (this.projects.some((p) => p.slug === slug)) slug = `${slug}-${Math.floor(Math.random() * 90 + 10)}`;
        const gitLike = /(projects|code|repo|src|git)/i.test(hostPath);
        const strict = payload.strict_ascii !== false;
        const ignores = Array.isArray(payload.ignore_patterns)
          ? payload.ignore_patterns.filter((v): v is string => typeof v === 'string' && v.trim() !== '').map((v) => v.trim())
          : [];
        const created: WorkspaceProject = {
          id: mockId('ws-'),
          name: displayName,
          slug,
          host_path: hostPath,
          isolation_mode: gitLike ? 'git_worktree' : 'shadow_copy',
          shadow_path: `C:\\ClaudeVM\\workspaces\\${slug}\\${gitLike ? 'worktree' : 'shadow'}`,
          branch_name: gitLike ? `claudevm/${slug}` : '',
          strict_ascii: strict,
          ignore_patterns: ignores,
          last_synced_at: null,
          last_session_id: null,
          pending_changes_count: 0,
        };
        this.projects.push(created);
        return ok({ project: created, projects: this.projects } satisfies WorkspaceBindResult);
      }

      case 'workspace_update': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        if (payload.strict_ascii !== undefined) {
          if (typeof payload.strict_ascii !== 'boolean') return fail('INVALID_PAYLOAD', '严格 ASCII 设置无效');
          project.strict_ascii = payload.strict_ascii;
        }
        if (payload.ignore_patterns !== undefined) {
          if (!Array.isArray(payload.ignore_patterns)) return fail('INVALID_PAYLOAD', '忽略规则必须是数组');
          project.ignore_patterns = payload.ignore_patterns
            .filter((v): v is string => typeof v === 'string' && v.trim() !== '')
            .map((v) => v.trim());
        }
        if (typeof payload.name === 'string' && payload.name.trim()) project.name = payload.name.trim();
        return ok({ project } satisfies WorkspaceUpdateResult);
      }

      case 'workspace_unbind': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        this.advanceAll();
        const busy = [...this.runs.values()].some(
          (r) => r.run.project_id === project.id && (r.run.status === 'syncing' || r.run.status === 'running')
        );
        if (busy) return fail('ACTION_BUSY', '该项目仍有任务在执行，请先中止任务再解绑');
        this.projects = this.projects.filter((p) => p.id !== project.id);
        this.diffs.delete(project.id);
        return ok({ removed: true, projects: this.projects } satisfies WorkspaceUnbindResult);
      }

      case 'workspace_scan': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        return ok(this.scan(project));
      }

      case 'workspace_run': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        const prompt = typeof payload.prompt === 'string' ? payload.prompt.trim() : '';
        if (!prompt) return fail('INVALID_PAYLOAD', '请输入任务指令');
        this.advanceAll();
        const busy = [...this.runs.values()].some((r) => r.run.status === 'syncing' || r.run.status === 'running');
        if (busy) return fail('ACTION_BUSY', '已有任务正在执行，请等待完成或先中止');
        if (project.strict_ascii && /[^\x00-\x7f]/.test(prompt)) {
          return fail(
            'WORKSPACE_GATE_BLOCKED',
            '严格纯 ASCII 空气闸门已开启：任务指令包含非 ASCII 字符，请改用英文指令，或在「规则设置」中关闭严格模式'
          );
        }
        const scan = this.scan(project);
        const blocks = scan.violations.filter((v) => v.severity === 'block');
        if (blocks.length) {
          return fail(
            'WORKSPACE_GATE_BLOCKED',
            `同步前安检未通过：发现 ${blocks.length} 处拦截项，请查看安检报告后调整忽略规则或关闭严格模式`
          );
        }
        const model = payload.model === 'sonnet' ? 'sonnet' : 'opus';
        const timeoutSec = payload.timeout_sec === undefined ? 0 : payload.timeout_sec;
        if (typeof timeoutSec !== 'number' || !Number.isInteger(timeoutSec)
          || (timeoutSec !== 0 && (timeoutSec < 30 || timeoutSec > 86_400))) {
          return fail('INVALID_PAYLOAD', 'timeout_sec 须为 0（不限时）或 30–86400 秒');
        }
        const maxTurns = payload.max_turns === undefined ? 15 : payload.max_turns;
        if (typeof maxTurns !== 'number' || !Number.isInteger(maxTurns) || maxTurns < 1 || maxTurns > 500) {
          return fail('INVALID_PAYLOAD', 'max_turns 须在 1–500 之间');
        }
        const effort = typeof payload.effort === 'string' && EFFORTS.includes(payload.effort) ? payload.effort : 'auto';
        const resume = payload.resume_mode !== 'new' && Boolean(project.last_session_id);
        const sessionId = resume && project.last_session_id ? project.last_session_id : mockUuid();
        const run: WorkspaceRunState = {
          run_id: mockId('run-'),
          project_id: project.id,
          status: 'syncing',
          started_at: nowIso(),
          finished_at: null,
          model,
          effort,
          session_id: sessionId,
          synced_count: 0,
          error: '',
          pending_diff_count: 0,
        };
        const script = this.buildScript(project, scan, prompt, {
          model,
          effort,
          resume,
          sessionId,
          allowBash: payload.allow_bash === true,
          timeoutSec,
          maxTurns,
        });
        const record: MockRunRecord = {
          run, startedMs: Date.now(), script, cursor: 0, events: [],
          syncDoneAt: script.find((s) => s.meta?.phase === 'synced')?.at ?? 1300,
        };
        this.runs.set(run.run_id, record);
        this.latestRunId = run.run_id;
        this.advance(record);
        return ok({ run: record.run } satisfies WorkspaceRunResult);
      }

      case 'workspace_poll': {
        const record = this.runs.get(String(payload.run_id ?? ''));
        if (!record) return fail('NOT_FOUND', '任务不存在或已过期');
        this.advance(record);
        const after = typeof payload.after_seq === 'number' ? payload.after_seq : 0;
        return ok({ run: record.run, events: record.events.filter((e) => e.seq > after) } satisfies WorkspacePollResult);
      }

      case 'workspace_cancel': {
        const record = this.runs.get(String(payload.run_id ?? ''));
        if (!record) return fail('NOT_FOUND', '任务不存在或已过期');
        this.advance(record);
        if (record.run.status === 'syncing' || record.run.status === 'running') {
          record.cursor = record.script.length;
          this.push(record, 'stderr', '收到中止信号', '已向客机 Claude Code 进程发送 SIGTERM，并回收 AF_HYPERV 会话通道。');
          this.push(record, 'done', '任务已中止', '本次运行未生成可合入的改动，宿主机项目保持不变。', { status: 'cancelled' });
          record.run.status = 'cancelled';
          record.run.finished_at = nowIso();
          record.run.error = '用户中止';
        }
        return ok({ run: record.run } satisfies WorkspaceRunResult);
      }

      case 'workspace_diff': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        this.advanceAll();
        const entry = this.diffs.get(project.id);
        return ok({
          project_id: project.id,
          run_id: entry?.run_id ?? '',
          files: entry ? [...entry.files.values()] : [],
        } satisfies WorkspaceDiffResult);
      }

      case 'workspace_apply': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        if (this.projectBusy(project.id)) return fail('ACTION_BUSY', '任务执行中，请等待完成后再合入');
        if (!Array.isArray(payload.paths) || payload.paths.some((p) => typeof p !== 'string')) {
          return fail('INVALID_PAYLOAD', '请选择要合入的文件');
        }
        const entry = this.diffs.get(project.id);
        const force = payload.force_conflicts === true;
        const applied: string[] = [];
        const skipped: string[] = [];
        const conflicts: string[] = [];
        for (const path of payload.paths as string[]) {
          const file = entry?.files.get(path);
          if (!file) skipped.push(path);
          else if (file.conflict && !force) conflicts.push(path);
          else {
            applied.push(path);
            entry?.files.delete(path);
          }
        }
        const remaining = entry?.files.size ?? 0;
        project.pending_changes_count = remaining;
        if (entry && remaining === 0) this.diffs.delete(project.id);
        return ok({ applied, skipped, conflicts, remaining_count: remaining } satisfies WorkspaceApplyResult);
      }

      case 'workspace_discard': {
        if (!project) return fail('NOT_FOUND', '工作台项目不存在');
        if (this.projectBusy(project.id)) return fail('ACTION_BUSY', '任务执行中，请等待完成后再丢弃');
        const entry = this.diffs.get(project.id);
        const targets = Array.isArray(payload.paths)
          ? payload.paths.filter((p): p is string => typeof p === 'string')
          : [...(entry?.files.keys() ?? [])];
        const discarded = targets.filter((path) => entry?.files.delete(path));
        const remaining = entry?.files.size ?? 0;
        project.pending_changes_count = remaining;
        if (entry && remaining === 0) this.diffs.delete(project.id);
        return ok({ discarded, remaining_count: remaining } satisfies WorkspaceDiscardResult);
      }

      default:
        return fail('NOT_FOUND', `未知操作：${name}`);
    }
  }

  private projectBusy(projectId: string): boolean {
    this.advanceAll();
    return [...this.runs.values()].some(
      (r) => r.run.project_id === projectId && (r.run.status === 'syncing' || r.run.status === 'running')
    );
  }

  private scan(project: WorkspaceProject): WorkspaceScanResult {
    const ignored_summary: Record<string, number> = { ...MOCK_BUILTIN_IGNORES };
    const candidates: MockTreeFile[] = [];
    const tree = project.id === this.demoProjectId ? this.demoTree : this.plainTree;
    for (const file of tree) {
      const hit = project.ignore_patterns.find((pattern) => mockGlobMatch(pattern, file.path));
      if (hit) ignored_summary[hit] = (ignored_summary[hit] ?? 0) + 1;
      else candidates.push(file);
    }
    const severity = project.strict_ascii ? 'block' : 'warn';
    const violations: WorkspaceScanViolation[] = [];
    for (const file of candidates) {
      if (/[^\x00-\x7f]/.test(file.path)) {
        violations.push({
          path: file.path,
          line: 0,
          rule: 'non_ascii',
          severity,
          message: project.strict_ascii
            ? '文件路径包含非 ASCII 字符。严格空气闸门只放行纯 ASCII 路径，请重命名文件或将其加入忽略规则。'
            : '文件路径包含非 ASCII 字符（严格模式关闭，仅提示；将以 UTF-8 原样同步）。',
        });
      }
      if (file.nonAsciiLine) {
        violations.push({
          path: file.path,
          line: file.nonAsciiLine,
          rule: 'non_ascii',
          severity,
          message: project.strict_ascii
            ? `第 ${file.nonAsciiLine} 行包含非 ASCII 文本「${file.nonAsciiSample ?? ''}」。严格纯 ASCII 空气闸门已开启，该文件不会被同步。`
            : `第 ${file.nonAsciiLine} 行包含非 ASCII 文本「${file.nonAsciiSample ?? ''}」（仅提示，不阻止同步）。`,
        });
      }
      if (file.secretLine) {
        violations.push({
          path: file.path,
          line: file.secretLine,
          rule: 'secret_anthropic_key',
          severity: 'block',
          message: '检测到 Anthropic API Key 字面量（sk-ant-…）。敏感凭据始终拦截、绝不同步到客机；请移除密钥或将该文件加入忽略规则。',
        });
      }
    }
    const ignored_files = Object.values(ignored_summary).reduce((sum, n) => sum + n, 0);
    return {
      project_id: project.id,
      scanned_files: candidates.length + ignored_files,
      synced_candidates: candidates.length,
      ignored_files,
      total_bytes: candidates.reduce((sum, f) => sum + f.bytes, 0),
      passed: !violations.some((v) => v.severity === 'block'),
      strict_ascii: project.strict_ascii,
      violations,
      ignored_summary,
    };
  }

  private buildScript(
    project: WorkspaceProject,
    scan: WorkspaceScanResult,
    prompt: string,
    opts: {
      model: string;
      effort: string;
      resume: boolean;
      sessionId: string;
      allowBash: boolean;
      timeoutSec: number;
      maxTurns: number;
    }
  ): MockScriptStep[] {
    const kb = Math.max(1, Math.round(scan.total_bytes / 1024));
    const changed = Math.min(scan.synced_candidates, 7);
    const brief = prompt.length > 60 ? `${prompt.slice(0, 60)}…` : prompt;
    const steps: MockScriptStep[] = [
      { at: 0, kind: 'status', title: '建立通道', text: '通过 AF_HYPERV (Hyper-V Socket) 连接客机工作台代理 · 零网口直连，无需任何 TCP 端口。' },
      { at: 450, kind: 'sync', title: '增量比对', text: `比对 ${scan.synced_candidates} 个候选文件的 SHA-256 指纹（${kb} KB），已自动忽略 ${scan.ignored_files.toLocaleString('en-US')} 项。` },
      {
        at: 1300, kind: 'sync', title: '同步完成',
        text: `已从本地${project.isolation_mode === 'git_worktree' ? ' Git Worktree ' : '影子副本'}推送 ${changed} 个变更文件到客机工作区（仅经 AF_HYPERV，无共享目录）`,
        meta: { phase: 'synced', synced_count: changed },
      },
      {
        at: 1750, kind: 'status', title: '启动 Claude Code',
        text: `claude -p --model ${opts.model} --effort ${opts.effort} --max-turns ${opts.maxTurns} --include-partial-messages ${opts.resume ? `--resume ${opts.sessionId.slice(0, 8)}…` : '（新会话）'} · ${opts.timeoutSec === 0 ? '不限时长任务' : `时长上限 ${Math.round(opts.timeoutSec / 60)} 分钟`}`,
        meta: { session_id: opts.sessionId },
      },
      { at: 2400, kind: 'text', title: 'Claude', text: `收到任务：「${brief}」\n我先阅读项目结构和相关工具函数，定位需要修改的位置。` },
      { at: 3000, kind: 'tool_use', title: 'Read', text: 'src/utils/time.ts', meta: { tool: 'Read' } },
      {
        at: 3450, kind: 'tool_result', title: 'Read · 27 行',
        text: 'export function formatDuration(ms: number): string {\n  const s = Math.floor(ms / 1000);\n  return `${Math.floor(s / 60)}:${s % 60}`;\n}\n\nexport function startOfDay(date: Date): Date {\n  …',
        meta: { tool: 'Read', lines: 27 },
      },
      { at: 4100, kind: 'tool_use', title: 'Grep', text: 'pattern: "formatDuration" · path: src/', meta: { tool: 'Grep' } },
      {
        at: 4500, kind: 'tool_result', title: 'Grep · 4 处匹配',
        text: 'src/utils/time.ts:1\nsrc/components/Timer.tsx:18\nsrc/components/TaskItem.tsx:42\nsrc/legacy/oldTime.js:2',
        meta: { tool: 'Grep', matches: 4 },
      },
      { at: 5200, kind: 'text', title: 'Claude', text: '`formatDuration` 没有补零，也不支持小时；`src/legacy/oldTime.js` 已无引用，可以删除。开始修改。' },
      { at: 5800, kind: 'tool_use', title: 'Edit', text: 'src/utils/time.ts', meta: { tool: 'Edit' } },
      { at: 6250, kind: 'tool_result', title: 'Edit · 成功', text: '+16 −4 · 新增 clampProgress()', meta: { tool: 'Edit' } },
      { at: 6800, kind: 'tool_use', title: 'Write', text: 'src/utils/time.test.ts', meta: { tool: 'Write' } },
      { at: 7150, kind: 'tool_result', title: 'Write · 19 行', text: '已创建 Vitest 用例（4 个断言）', meta: { tool: 'Write' } },
    ];
    let at = 7700;
    if (opts.allowBash) {
      steps.push(
        { at, kind: 'tool_use', title: 'Bash', text: 'npx vitest run src/utils --reporter=dot', meta: { tool: 'Bash' } },
        {
          at: at + 1100, kind: 'tool_result', title: 'Bash · 退出码 0',
          text: ' ✓ src/utils/time.test.ts (4 tests) 12ms\n\n Test Files  1 passed (1)\n      Tests  4 passed (4)\n   Duration  642ms',
          meta: { tool: 'Bash', exit_code: 0 },
        },
      );
      at += 1600;
    } else {
      steps.push({ at, kind: 'stderr', title: '权限提示', text: '未授予 Bash 权限：已跳过本地测试执行（可在下方打开「允许 Bash」后重试）。' });
      at += 500;
    }
    steps.push(
      { at, kind: 'tool_use', title: 'Edit', text: 'README.md', meta: { tool: 'Edit' } },
      { at: at + 350, kind: 'tool_result', title: 'Edit · 成功', text: '+3 −1 · 更新工具函数文档', meta: { tool: 'Edit' } },
      { at: at + 600, kind: 'tool_use', title: 'Bash', text: 'rm src/legacy/oldTime.js', meta: { tool: opts.allowBash ? 'Bash' : 'Delete' } },
      { at: at + 900, kind: 'tool_result', title: '删除 · 成功', text: 'src/legacy/oldTime.js', meta: { tool: 'Delete' } },
      {
        at: at + 1500, kind: 'text', title: 'Claude',
        text: '已完成：\n• 重写 `formatDuration`：补零、支持小时、防御非法输入\n• 新增 `clampProgress` 工具函数\n• 新增 `src/utils/time.test.ts` 单元测试\n• 删除无引用的 `src/legacy/oldTime.js`\n• 同步更新 README 文档\n\n所有改动仅存在于客机隔离副本中，请在右侧 Diff 面板审核后再合入宿主机。',
      },
      { at: at + 2100, kind: 'sync', title: '回传产物', text: '已从客机拉回 4 个变更文件，生成 Diff 审核清单（宿主机文件尚未改动）。', meta: { phase: 'collected' } },
      { at: at + 2400, kind: 'done', title: '任务完成', text: '', meta: { status: 'completed', pending_diff_count: 4 } },
    );
    return expandTextDeltas(steps);
  }

  private push(record: MockRunRecord, kind: WorkspaceStreamEvent['kind'], title: string, text: string, meta?: Record<string, unknown>) {
    const seq = (record.events.at(-1)?.seq ?? 0) + 1;
    record.events.push({ seq, ts: nowIso(), kind, title, text, ...(meta ? { meta } : {}) });
  }

  private advanceAll(): void {
    for (const record of this.runs.values()) this.advance(record);
  }

  private advance(record: MockRunRecord): void {
    const { run } = record;
    if (run.status !== 'syncing' && run.status !== 'running') return;
    const elapsed = Date.now() - record.startedMs;
    while (record.cursor < record.script.length && record.script[record.cursor].at <= elapsed) {
      const step = record.script[record.cursor];
      record.cursor += 1;
      let text = step.text;
      let meta = step.meta;
      if (step.kind === 'done') {
        this.complete(record);
        const secs = (elapsed / 1000).toFixed(1);
        text = `耗时 ${secs}s · ${run.model} / ${run.effort} · ${run.pending_diff_count} 个文件待审核合入`;
        meta = { ...meta, pending_diff_count: run.pending_diff_count };
      }
      this.push(record, step.kind, step.title, text, meta);
      if (typeof step.meta?.synced_count === 'number') run.synced_count = step.meta.synced_count;
    }
    if (run.status === 'syncing' && elapsed >= record.syncDoneAt) run.status = 'running';
  }

  private complete(record: MockRunRecord): void {
    const { run } = record;
    const project = this.projects.find((p) => p.id === run.project_id);
    const existing = this.diffs.get(run.project_id)?.files ?? new Map<string, WorkspaceDiffFile>();
    for (const file of buildMockDiffFiles()) existing.set(file.path, file);
    this.diffs.set(run.project_id, { run_id: run.run_id, files: existing });
    run.status = 'completed';
    run.finished_at = nowIso();
    run.pending_diff_count = existing.size;
    if (project) {
      project.last_synced_at = run.finished_at;
      project.last_session_id = run.session_id;
      project.pending_changes_count = existing.size;
    }
  }
}

class StudioBridgeClient {
  private mockWorkspace = new MockWorkspaceSim();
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
    action: 'start' | 'stop' | 'restart',
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<CockpitSnapshot['vm']>> {
    return this.callAction<CockpitSnapshot['vm']>(
      'vm_power',
      withExpectedEpoch({ action }, expectedSnapshotEpoch)
    );
  }

  async applyComputePreset(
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

  /* ---- AF_HYPERV Workspace Workbench ---- */

  async workspaceList(): Promise<ApiEnvelope<WorkspaceListResult>> {
    return this.callAction<WorkspaceListResult>('workspace_list', {});
  }

  async workspaceBrowseDir(): Promise<ApiEnvelope<WorkspaceBrowseResult>> {
    return this.callAction<WorkspaceBrowseResult>('workspace_browse_dir', {});
  }

  async workspaceBind(
    payload: WorkspaceBindPayload,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<WorkspaceBindResult>> {
    return this.callAction<WorkspaceBindResult>(
      'workspace_bind',
      withExpectedEpoch({ ...payload } as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  async workspaceUpdate(
    payload: WorkspaceUpdatePayload,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<WorkspaceUpdateResult>> {
    return this.callAction<WorkspaceUpdateResult>(
      'workspace_update',
      withExpectedEpoch({ ...payload } as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  async workspaceUnbind(projectId: string, expectedSnapshotEpoch?: string): Promise<ApiEnvelope<WorkspaceUnbindResult>> {
    return this.callAction<WorkspaceUnbindResult>(
      'workspace_unbind',
      withExpectedEpoch({ project_id: projectId }, expectedSnapshotEpoch)
    );
  }

  async workspaceScan(projectId: string, expectedSnapshotEpoch?: string): Promise<ApiEnvelope<WorkspaceScanResult>> {
    return this.callAction<WorkspaceScanResult>(
      'workspace_scan',
      withExpectedEpoch({ project_id: projectId }, expectedSnapshotEpoch)
    );
  }

  async workspaceRun(payload: WorkspaceRunPayload, expectedSnapshotEpoch?: string): Promise<ApiEnvelope<WorkspaceRunResult>> {
    return this.callAction<WorkspaceRunResult>(
      'workspace_run',
      withExpectedEpoch({ ...payload } as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  async workspacePoll(runId: string, afterSeq?: number): Promise<ApiEnvelope<WorkspacePollResult>> {
    return this.callAction<WorkspacePollResult>('workspace_poll', {
      run_id: runId,
      ...(afterSeq !== undefined ? { after_seq: afterSeq } : {}),
    });
  }

  async workspaceCancel(runId: string, expectedSnapshotEpoch?: string): Promise<ApiEnvelope<WorkspaceRunResult>> {
    return this.callAction<WorkspaceRunResult>(
      'workspace_cancel',
      withExpectedEpoch({ run_id: runId }, expectedSnapshotEpoch)
    );
  }

  async workspaceDiff(projectId: string, runId?: string): Promise<ApiEnvelope<WorkspaceDiffResult>> {
    return this.callAction<WorkspaceDiffResult>('workspace_diff', {
      project_id: projectId,
      ...(runId ? { run_id: runId } : {}),
    });
  }

  async workspaceApply(payload: WorkspaceApplyPayload, expectedSnapshotEpoch?: string): Promise<ApiEnvelope<WorkspaceApplyResult>> {
    return this.callAction<WorkspaceApplyResult>(
      'workspace_apply',
      withExpectedEpoch({ ...payload } as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  async workspaceDiscard(
    payload: WorkspaceDiscardPayload,
    expectedSnapshotEpoch?: string
  ): Promise<ApiEnvelope<WorkspaceDiscardResult>> {
    return this.callAction<WorkspaceDiscardResult>(
      'workspace_discard',
      withExpectedEpoch({ ...payload } as Record<string, unknown>, expectedSnapshotEpoch)
    );
  }

  async callAction<T = unknown>(name: string, payload?: Record<string, unknown>): Promise<ApiEnvelope<T>> {
    try {
      if (!this.transport) await this.getSnapshot();
      const generation = this.getTransportGeneration();
      if (this.transport === 'pywebview') return await this.callDesktop<T>(name, payload ?? {});
      if (this.transport === 'http') return await this.callHttp<T>(`actions/${name}`, payload ?? {});

      // Keep the preview's loading state visible.
      if (name !== 'update_rdp_layout') {
        const delay = name === 'workspace_poll' ? 40 : name === 'workspace_scan' ? 520 : 240;
        await new Promise((r) => window.setTimeout(r, delay));
      }
      if (generation !== this.getTransportGeneration()) throw new Error('连接已切换，请重试');
      const response = this.handleMockAction<T>(name, payload ?? {});
      this.commitMock();
      return response;
    } catch (err) {
      return {
        ok: false,
        data: null,
        error: { code: 'TRANSPORT_ERROR', message: err instanceof Error ? err.message : '连接失败' },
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
      this.mockState.vm.name = this.mockConfig.vm.vm_name;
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
    const { memory_presets_mb: _, cpu_presets: _cpu, fixed_memory_presets_mb: _fixed, rdp: { host, port }, ...target } = vm;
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

    if (name === 'vm_apply_compute_preset') {
      const allowed = ['cpu_count', 'fixed_memory_mb', 'allow_restart', 'expected_snapshot_epoch'];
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
      'vm_apply_compute_preset',
      'vm_apply_memory_preset',
      'vm_toggle_clipboard',
      'network_verify',
      'network_restart_gateway',
      'service_action',
      'bridge_restart_daemon',
      'bridge_reset_session',
      'bridge_reset_breaker',
      'bridge_refresh_quota',
      'bridge_update_plan_settings',
      ...MOCK_WORKSPACE_FENCED,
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

    if (name.startsWith('workspace_')) {
      const result = this.mockWorkspace.handle(name, payload);
      return result.ok ? ok(result.data) : fail(result.code, result.message);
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

      case 'vm_power': {
        const action = payload.action;
        if (action !== 'start' && action !== 'stop' && action !== 'restart') return fail('INVALID_PAYLOAD', '电源操作无效');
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
        const { cpu_count: cpu, fixed_memory_mb: fixed, allow_restart = false } = payload;
        const legacy = name === 'vm_apply_memory_preset';
        const preset = legacy ? presets.memory_presets_mb.find((p) => p.id === payload.preset_id) : undefined;
        if (typeof allow_restart !== 'boolean'
          || (legacy ? typeof payload.preset_id !== 'string' || !payload.preset_id || cpu !== undefined || fixed !== undefined
            : cpu === undefined && fixed === undefined)
          || (cpu !== undefined && (typeof cpu !== 'number' || !Number.isInteger(cpu) || !presets.cpu_presets.includes(cpu)))
          || (fixed !== undefined && (typeof fixed !== 'number' || !Number.isInteger(fixed) || !presets.fixed_memory_presets_mb.includes(fixed)))) {
          return fail('INVALID_PAYLOAD', '请选择有效的算力档位');
        }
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
