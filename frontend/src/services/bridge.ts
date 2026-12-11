import type {
  ApiEnvelope,
  CockpitSnapshot,
  EditableConfig,
  PlanSettingsPayload,
  RdpLayoutPayload,
  RdpLayoutResult,
  RevisionedSnapshot,
  SnapshotCursor,
  SnapshotDelta,
  SnapshotSection,
  TransportKind,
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
  return {
    mode: 'mock',
    profile_name: cfg.profile_name,
    vm: {
      name: cfg.vm.vm_name,
      state: 'Running',
      uptime_sec: 5420,
      uptime_started_at: futureIso(-5420 / 3600),
      cpu_count: 4,
      dynamic_memory: true,
      memory_assigned_mb: 4096,
      memory_demand_mb: 2380,
      memory_min_mb: 4096,
      memory_max_mb: 12288,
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
          cooldown_min_sec: 20,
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

class StudioBridgeClient {
  private mockConfig: EditableConfig = createInitialMockConfig();
  private mockState: CockpitSnapshot = createInitialMock(this.mockConfig);
  private mockCursor: SnapshotCursor = {
    snapshot_epoch: `mock-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    snapshot_rev: 0,
    revisions: { mode: 0, profile_name: 0, vm: 0, network: 0, bridge: 0, companion_services: 0, config_summary: 0 },
  };
  private mockSemantics = this.mockSectionValues();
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

  private async callHttp<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<ApiEnvelope<T>> {
    const response = await fetch(`${DEV_HTTP_BASE}/api/v1/${path}`, {
      method: body === undefined ? 'GET' : 'POST',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
    return (await response.json()) as ApiEnvelope<T>;
  }

  private async callDesktop<T>(method: string, payload?: unknown): Promise<ApiEnvelope<T>> {
    const call = window.pywebview?.api?.[method];
    if (!call) throw new Error('桌面接口尚未就绪');
    return (await (payload === undefined ? call() : call(payload))) as ApiEnvelope<T>;
  }

  getSnapshot(): Promise<SnapshotResponse<RevisionedSnapshot>> {
    this.getTransportGeneration();
    if (this.startup) return this.startup;
    const request = this.readInitialSnapshot();
    this.startup = request;
    const clear = () => {
      if (this.startup === request) this.startup = null;
    };
    void request.then(clear, clear);
    return request;
  }

  private async readInitialSnapshot(): Promise<SnapshotResponse<RevisionedSnapshot>> {
    if (!this.transport && (window.location.hash === '#studio-desktop' || window.chrome?.webview)) {
      await new Promise<void>((resolve) => window.addEventListener('pywebviewready', () => resolve(), { once: true }));
      this.getTransportGeneration();
      if (!this.transport) throw new Error('桌面接口尚未就绪');
    }

    const httpRequested = import.meta.env.VITE_BACKEND_URL || new URLSearchParams(window.location.search).get('backend') === 'http';
    if (!this.transport && httpRequested) {
      const controller = new AbortController();
      const timer = window.setTimeout(() => controller.abort(), 900);
      try {
        const response = await this.callHttp<RevisionedSnapshot>('snapshot', undefined, controller.signal);
        this.getTransportGeneration();
        if (!this.transport && response.ok && response.data) {
          this.bind('http');
          return { generation: this.generation, transport: 'http', data: response.data };
        }
      } catch {
        this.getTransportGeneration();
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
          ? await this.callHttp<RevisionedSnapshot>('snapshot')
          : await this.callDesktop<RevisionedSnapshot>('get_snapshot'),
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
          ? await this.callHttp<SnapshotDelta>('snapshot', cursor)
          : await this.callDesktop<SnapshotDelta>('get_snapshot_delta', cursor),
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

  async saveConfig(patch: Partial<EditableConfig>): Promise<ApiEnvelope<EditableConfig>> {
    return this.callAction<EditableConfig>('save_config', patch as Record<string, unknown>);
  }

  async updatePlanSettings(payload: PlanSettingsPayload): Promise<ApiEnvelope<CockpitSnapshot['bridge']>> {
    return this.callAction<CockpitSnapshot['bridge']>(
      'bridge_update_plan_settings',
      payload as unknown as Record<string, unknown>
    );
  }

  async callAction<T = unknown>(name: string, payload?: Record<string, unknown>): Promise<ApiEnvelope<T>> {
    try {
      if (!this.transport) await this.getSnapshot();
      const generation = this.getTransportGeneration();
      if (this.transport === 'pywebview') return await this.callDesktop<T>(name, payload);
      if (this.transport === 'http') return await this.callHttp<T>(`actions/${name}`, payload ?? {});

      // Keep the preview's loading state visible.
      if (name !== 'update_rdp_layout') await new Promise((r) => window.setTimeout(r, 240));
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

  async setWindowFullscreen(fullscreen: boolean, dark?: boolean): Promise<ApiEnvelope<{ fullscreen: boolean }>> {
    return this.callAction<{ fullscreen: boolean }>('window_fullscreen', {
      fullscreen,
      ...(typeof dark === 'boolean' ? { dark } : {}),
    });
  }

  async updateRdpLayout(payload: RdpLayoutPayload): Promise<RdpLayoutResult> {
    const env = await this.callAction<RdpLayoutResult>(
      'update_rdp_layout',
      payload as unknown as Record<string, unknown>
    );
    if (env.ok && env.data) return env.data;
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

  private handleMockAction<T>(name: string, payload: Record<string, unknown>): ApiEnvelope<T> {
    const ok = <D,>(data: D): ApiEnvelope<T> => ({
      ok: true,
      data: structuredClone(data) as unknown as T,
      error: null,
      timestamp: nowIso(),
    });

    switch (name) {
      case 'save_config':
        this.applyConfigToMockSnapshot(payload as Partial<EditableConfig>);
        return ok(structuredClone(this.mockConfig));

      case 'bridge_update_plan_settings': {
        const plan = payload as unknown as PlanSettingsPayload;
        if ('default_effort' in plan) {
          this.mockConfig.bridge.default_effort = plan.default_effort;
          this.mockState.bridge.default_effort = plan.default_effort;
          return ok(this.mockState.bridge);
        }
        this.mockConfig.bridge.plan.label = plan.plan_label || this.mockConfig.bridge.plan.label;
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
          this.mockState.vm.memory_assigned_mb = this.mockState.vm.memory_min_mb;
          this.mockState.vm.memory_demand_mb = 2380;
        }
        this.mockState.vm.rdp_state = 'connected';
        this.mockState.vm.rdp_status_text = '已连接 · 画面自适应';
        return ok({ status: 'connected', message: '已连接预览桌面' });

      case 'vm_disconnect':
        this.mockState.vm.rdp_state = 'disconnected';
        this.mockState.vm.rdp_status_text = '待连接';
        return ok({ status: 'disconnected' });

      case 'vm_power': {
        const action = String(payload.action || '');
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
          this.mockState.vm.memory_assigned_mb = this.mockState.vm.memory_min_mb;
          this.mockState.vm.memory_demand_mb = 2380;
          this.mockState.vm.rdp_status_text = '待连接';
          this.mockState.vm.uptime_sec = 0;
          this.mockState.vm.uptime_started_at = nowIso();
          this.mockState.vm.rdp_state = 'disconnected';
        }
        return ok(this.mockState.vm);
      }

      case 'vm_apply_memory_preset': {
        const preset = this.mockState.config_summary.memory_presets_mb.find((p) => p.id === payload.preset_id);
        if (preset) {
          this.mockState.vm.dynamic_memory = true;
          this.mockState.vm.memory_min_mb = preset.min_mb;
          this.mockState.vm.memory_max_mb = preset.max_mb;
          this.mockState.vm.memory_assigned_mb = preset.startup_mb;
        }
        return ok(this.mockState.vm);
      }

      case 'vm_toggle_clipboard':
        this.mockConfig.vm.rdp.redirect_clipboard = Boolean(payload.enabled);
        this.mockState.vm.policies.clipboard_enabled = Boolean(payload.enabled);
        return ok(this.mockState.vm.policies);

      case 'network_verify':
      case 'network_restart_gateway':
        this.mockState.network.gateway_state = 'online';
        this.mockState.network.exit_verified = true;
        this.mockState.network.latency_ms = 30 + Math.floor(Math.random() * 19);
        this.mockState.network.last_checked_at = nowIso();
        return ok(this.mockState.network);

      case 'service_action': {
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
