export type TransportKind = 'pywebview' | 'http' | 'mock';
export type NavTab = 'desktop' | 'workspace' | 'network' | 'bridge' | 'settings';
export type ThemeMode = 'light' | 'dark';
export type ColorStyle = 'apple' | 'cool' | 'warm' | 'neutral';
export type ToastTone = 'info' | 'ok' | 'warn' | 'danger';

export interface AppearanceSettings {
  theme: ThemeMode;
  colorStyle: ColorStyle;
  /** Glass surface opacity percentage (18–94; lower = more translucent) */
  glassOpacity: number;
  /** Backdrop blur radius in px (0–48) */
  blurPx: number;
  /** Ambient background glow & status halo strength (0–100) */
  glowIntensity: number;
  /** Glass edge hairline & top specular sheen strength (0–100) */
  rimIntensity: number;
}

/** Snake_case live appearance payload for the backend `ui_set_appearance` action (native tray menu sync). */
export interface UiAppearancePayload {
  theme: ThemeMode;
  color_style: ColorStyle;
  /** 18–94 */
  glass_opacity: number;
  /** 0–48 */
  blur_px: number;
  /** 0–100 */
  glow_intensity: number;
  /** 0–100 */
  rim_intensity: number;
}

export interface ApiError {
  code: string;
  message: string;
  details?: string;
}

export interface ApiEnvelope<T> {
  ok: boolean;
  data: T | null;
  error: ApiError | null;
  timestamp: string;
}

export interface MemoryPreset {
  id: string;
  label: string;
  min_mb: number;
  startup_mb: number;
  max_mb: number;
}

export interface VmPolicies {
  clipboard_enabled: boolean;
  drives_blocked: boolean;
  timezone_redirection_blocked: boolean;
  audio_capture_blocked: boolean;
}

export type GpuPartitionState = 'unknown' | 'unavailable' | 'detached' | 'attached' | 'conflict';

export interface GpuPartitionSnapshot {
  state: GpuPartitionState;
  adapter_count: number | null;
}

export interface ComputePresetRequest {
  cpu_count?: number;
  fixed_memory_mb?: number;
  allow_restart?: boolean;
  expected_snapshot_epoch?: string;
}

export interface VmSnapshot {
  memory_startup_mb: number;
  gpu_partition: GpuPartitionSnapshot;
  name: string;
  state: 'Running' | 'Off' | 'Starting' | 'Stopping' | 'Saved' | 'Paused' | 'Unknown';
  uptime_sec: number;
  uptime_started_at: string | null;
  cpu_count: number;
  dynamic_memory: boolean;
  memory_assigned_mb: number;
  memory_demand_mb: number;
  memory_min_mb: number;
  memory_max_mb: number;
  host_ram_free_mb: number;
  host_ram_total_mb: number;
  rdp_state: 'disconnected' | 'connecting' | 'connected' | 'error';
  rdp_attached?: boolean;
  rdp_resolution: string;
  rdp_status_text: string;
  policies: VmPolicies;
}

export interface PortProbe {
  id: string;
  label: string;
  host: string;
  port: number;
  open: boolean;
}

export interface PortConfigItem {
  id: string;
  label: string;
  host: string;
  port: number;
}

export interface NetworkSnapshot {
  gateway_name: string;
  gateway_state: 'online' | 'degraded' | 'offline' | 'unknown';
  expected_exit_ip: string;
  expected_country: string;
  actual_exit_ip: string;
  actual_country: string;
  colo: string;
  exit_verified: boolean;
  latency_ms: number;
  last_checked_at: string;
  ports: PortProbe[];
}

export interface BridgeSession {
  slug: string;
  session_id: string;
  updated_at: string;
}

export interface QuotaWindow {
  enabled: boolean;
  used_percent: number | null;
  calls_count: number;
  resets_at: string | null;
  sampled_at?: string | null;
}

export type QuotaFiveHour = QuotaWindow;

export interface QuotaWeekly extends QuotaWindow {
  opus_enabled: boolean;
  opus_used_percent: number | null;
}

export type QuotaSourceKind =
  | 'claude_desktop_history'
  | 'claude_code_stream'
  | 'claude_code_statusline'
  | 'claude_local_cache'
  | 'oauth_api'
  | 'mixed';

export interface BridgeQuota {
  plan_label: string;
  source: 'official_sync' | 'local_counter' | 'manual';
  source_kind?: QuotaSourceKind | null;
  sampled_at?: string | null;
  five_hour: QuotaFiveHour;
  weekly: QuotaWeekly;
  local_guard: {
    cooldown_min_sec: number;
    cooldown_max_sec: number;
    cooldown_remaining_sec: number;
    cooldown_until: string | null;
  };
}

export interface BridgeSnapshot {
  enabled: boolean;
  daemon_healthy: boolean;
  daemon_stale: boolean;
  heartbeat_age_sec: number;
  heartbeat_at: string | null;
  guest_claude_installed: boolean;
  guest_claude_logged_in: boolean;
  default_model: string;
  default_effort: ThinkingEffort;
  effort_source: 'studio' | 'bridge' | 'unavailable';
  effort_revision: string | null;
  guest_exit_ip: string;
  last_error: string;
  active_job_id?: string | null;
  active_job_stage?: string | null;
  quota_refresh_state?: 'sampled' | 'deferred' | 'failed' | 'timeout' | string;
  queues: {
    queued: number;
    running: number;
    completed: number;
  };
  quota: BridgeQuota;
  circuit_breaker: {
    tripped: boolean;
    reason: string;
    until: string | null;
  };
  sessions: BridgeSession[];
}

export interface CompanionService {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  running: boolean;
  healthy: boolean;
  summary: string;
  last_checked_at: string;
}

export interface CompanionServiceConfig {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  probe_host: string;
  probe_port: number;
  inspect_command: string[];
  start_command: string[];
  stop_command: string[];
}

export interface EditableConfig {
  schema_version: string;
  profile_name: string;
  vm: {
    provider: string;
    vm_name: string;
    vm_id: string;
    computer_name: string;
    credential_ref: string;
    rdp: {
      host: string;
      port: number;
      redirect_clipboard: boolean;
      redirect_drives: boolean;
      allowed_drive_letter: string;
      redirect_timezone: boolean;
      redirect_audio_capture: boolean;
      dynamic_resize: boolean;
      fixed_resolution: '' | '1920x1080' | '1600x900';
      dpi_scale_percent: number;
    };
    cpu_presets: number[];
    fixed_memory_presets_mb: number[];
    memory_presets_mb: MemoryPreset[];
  };
  network: {
    gateway_name: string;
    gateway_task_name: string;
    gateway_status_path: string;
    probe_ports: PortConfigItem[];
    expected_exit_ip: string;
    expected_country: string;
    trace_url: string;
  };
  bridge: {
    enabled: boolean;
    root_dir: string;
    status_file: string;
    call_history_file: string;
    circuit_breaker_file: string;
    sessions_file: string;
    daemon_task_name: string;
    default_model: string;
    default_effort: ThinkingEffort;
    config_path: string;
    plan: {
      label: string;
      has_five_hour_limit: boolean;
      has_weekly_limit: boolean;
      has_weekly_opus_limit: boolean;
      cooldown_sec: number;
    };
  };
  companion_services: CompanionServiceConfig[];
  ui: {
    theme: 'auto' | 'light' | 'dark';
    color_style?: ColorStyle;
    glass_opacity?: number;
    blur_px?: number;
    glow_intensity?: number;
    rim_intensity?: number;
    language: string;
    poll_interval_ms: number;
  };
}

export interface ProfileIdentity {
  vm_id: string;
  static_mac: string;
  guest_computer_name: string;
  guest_username: string;
  expected_timezone_id: string;
}

export interface ProfileSummary {
  id: string;
  profile_name: string;
  account_label: string;
}

export interface ProfileDefinition extends ProfileSummary {
  vm: EditableConfig['vm'];
  network: EditableConfig['network'];
  bridge: EditableConfig['bridge'] & { locked_dir: string };
  identity: ProfileIdentity;
}

export interface ProfileCatalog {
  schema_version: '1.1' | '2.0';
  active_profile_id: string;
  catalog_revision: number;
  profiles: ProfileSummary[];
  warnings: string[];
  profile?: ProfileDefinition;
}

export const ISOLATION_CHECKS = [
  'rdp_locks', 'profile_uniqueness', 'placeholders', 'guest_locale', 'guest_timezone',
  'guest_clock', 'egress_boundary', 'proxied_egress', 'identity_drift',
  'gpu_acceleration', 'memory_footprint',
] as const;

export type IsolationCheck = typeof ISOLATION_CHECKS[number];

export interface IsolationAudit {
  audit_id?: string;
  checks: Array<{
    check: IsolationCheck;
    status: 'pass' | 'warn' | 'fail' | 'skip';
    code: string;
    summary: string;
  }>;
}

export interface WorkspaceActionOptions {
  expectedSnapshotEpoch?: string;
}

export type CatalogAction = 'profile_create' | 'profile_update' | 'profile_remove' | 'switch_profile';

export interface ConfigValidationResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
  parsed?: Partial<EditableConfig>;
  summary?: {
    profileName: string;
    gatewayName: string;
    expectedExit: string;
    portCount: number;
    serviceCount: number;
    hasVmSection: boolean;
    hasBridgeSection: boolean;
    rdpTarget?: string;
    credentialRef?: string;
    commandCount?: number;
  };
}

export interface ConfigSummary {
  config_path: string;
  theme: 'auto' | 'light' | 'dark';
  language: string;
  poll_interval_ms: number;
  cpu_presets: number[];
  fixed_memory_presets_mb: number[];
  memory_presets_mb: MemoryPreset[];
}

export interface CockpitSnapshot {
  mode: 'live' | 'mock';
  profile_name: string;
  vm: VmSnapshot;
  network: NetworkSnapshot;
  bridge: BridgeSnapshot;
  companion_services: CompanionService[];
  config_summary: ConfigSummary;
}

export type SnapshotSection = keyof CockpitSnapshot;
export interface SnapshotCursor {
  snapshot_epoch: string;
  snapshot_rev: number;
  revisions: Record<SnapshotSection, number>;
}

export type RevisionedSnapshot = CockpitSnapshot & SnapshotCursor;
export type SnapshotDelta =
  | (SnapshotCursor & { full: false; changed: Partial<CockpitSnapshot> })
  | { full: true; snapshot: RevisionedSnapshot };

export interface RdpLayoutPayload {
  visible: boolean;
  hidden: boolean;
  x: number;
  y: number;
  width: number;
  height: number;
  viewport_width: number;
  viewport_height: number;
  corner_radius: number;
  epoch?: number;
  seq?: number;
  expected_snapshot_epoch?: string;
  require_hidden_ack?: boolean;
}

export interface RdpLayoutResult {
  attached: boolean;
  hidden_ack?: boolean;
  connection_state: number;
  status_text: string;
  resolution: string;
}

export const THINKING_EFFORTS = ['auto', 'low', 'medium', 'high', 'xhigh', 'max'] as const;
export type ThinkingEffort = typeof THINKING_EFFORTS[number];

export type PlanSettingsPayload = (
  | {
      default_effort: ThinkingEffort;
      effort_revision?: string;
    }
  | {
      plan_label: string;
      has_five_hour_limit: boolean;
      has_weekly_limit: boolean;
      has_weekly_opus_limit: boolean;
    }
) & {
  expected_snapshot_epoch?: string;
};

/* ==========================================================================
   AF_HYPERV Workspace Workbench (工作台)
   ========================================================================== */

export type WorkspaceTransportMode = 'af_hyperv' | 'loopback' | 'mock';
export type WorkspaceIsolationMode = 'git_worktree' | 'shadow_copy';
export type WorkspaceModel = 'opus' | 'sonnet';
export type WorkspaceResumeMode = 'auto' | 'new';

export interface WorkspaceProject {
  id: string;
  name: string;
  slug: string;
  host_path: string;
  isolation_mode: WorkspaceIsolationMode;
  shadow_path: string;
  branch_name: string;
  strict_ascii: boolean;
  ignore_patterns: string[];
  last_synced_at: string | null;
  last_session_id: string | null;
  pending_changes_count: number;
}

export type WorkspaceRunStatus = 'syncing' | 'running' | 'completed' | 'failed' | 'cancelled';

export interface WorkspaceRunState {
  run_id: string;
  project_id: string;
  status: WorkspaceRunStatus;
  started_at: string;
  finished_at: string | null;
  model: string;
  effort: string;
  session_id: string;
  synced_count: number;
  error: string;
  pending_diff_count: number;
}

export interface WorkspaceListResult {
  transport_mode: WorkspaceTransportMode;
  agent_built: boolean;
  agent_reachable: boolean;
  projects: WorkspaceProject[];
  active_run: WorkspaceRunState | null;
}

export interface WorkspaceBrowseResult {
  path: string | null;
  cancelled: boolean;
}

export interface WorkspaceBindPayload {
  host_path: string;
  name?: string;
  slug?: string;
  strict_ascii?: boolean;
  ignore_patterns?: string[];
}

export interface WorkspaceBindResult {
  project: WorkspaceProject;
  projects: WorkspaceProject[];
}

export interface WorkspaceUpdatePayload {
  project_id: string;
  strict_ascii?: boolean;
  ignore_patterns?: string[];
  name?: string;
}

export interface WorkspaceUpdateResult {
  project: WorkspaceProject;
}

export interface WorkspaceUnbindResult {
  removed: boolean;
  projects: WorkspaceProject[];
}

export type WorkspaceViolationSeverity = 'block' | 'warn';

export interface WorkspaceScanViolation {
  path: string;
  line: number;
  rule: string;
  severity: WorkspaceViolationSeverity;
  message: string;
}

export interface WorkspaceScanResult {
  project_id: string;
  scanned_files: number;
  synced_candidates: number;
  ignored_files: number;
  total_bytes: number;
  passed: boolean;
  strict_ascii: boolean;
  violations: WorkspaceScanViolation[];
  ignored_summary: Record<string, number>;
}

export interface WorkspaceRunPayload {
  project_id: string;
  prompt: string;
  model?: WorkspaceModel | string;
  effort?: ThinkingEffort | string;
  allow_bash?: boolean;
  resume_mode?: WorkspaceResumeMode;
  max_turns?: number;
  timeout_sec?: number;
}

export interface WorkspaceRunResult {
  run: WorkspaceRunState;
}

export type WorkspaceEventKind =
  | 'status'
  | 'sync'
  | 'text'
  | 'text_delta'
  | 'tool_use'
  | 'tool_result'
  | 'stderr'
  | 'done';

/** v2.2.0 long-job limits: `timeout_sec = 0` means unlimited; otherwise 30..86400. */
export const WORKSPACE_TIMEOUT_OPTIONS = [0, 600, 1800] as const;
export const WORKSPACE_MAX_TURNS_OPTIONS = [15, 50, 200, 500] as const;
export const WORKSPACE_MAX_TURNS_LIMIT = 500;

export interface WorkspaceStreamEvent {
  seq: number;
  ts: string;
  kind: WorkspaceEventKind;
  title: string;
  text: string;
  meta?: Record<string, unknown>;
}

export interface WorkspacePollResult {
  run: WorkspaceRunState;
  events: WorkspaceStreamEvent[];
}

export type WorkspaceDiffOp = 'added' | 'modified' | 'deleted';

export interface WorkspaceDiffFile {
  path: string;
  op: WorkspaceDiffOp;
  conflict: boolean;
  conflict_reason: string;
  stats: { additions: number; deletions: number };
  unified_diff: string;
  base_sha256: string;
  new_sha256: string;
}

export interface WorkspaceDiffResult {
  project_id: string;
  run_id: string;
  files: WorkspaceDiffFile[];
}

export interface WorkspaceApplyPayload {
  project_id: string;
  run_id?: string;
  paths: string[];
  force_conflicts?: boolean;
}

export interface WorkspaceApplyResult {
  applied: string[];
  skipped: string[];
  conflicts: string[];
  remaining_count: number;
}

export interface WorkspaceDiscardPayload {
  project_id: string;
  run_id?: string;
  paths?: string[];
}

export interface WorkspaceDiscardResult {
  discarded: string[];
  remaining_count: number;
}

/** Lightweight sidebar badge summary derived from `workspace_list`. */
export interface WorkspaceActivity {
  running: boolean;
  pending: number;
}
