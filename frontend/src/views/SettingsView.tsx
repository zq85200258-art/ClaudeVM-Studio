import { useRef, useState } from 'react';
import { Cpu, Layers2, Loader2, Lock, Palette, ShieldCheck } from 'lucide-react';
import { AppearanceControls } from '../components/AppearanceControls';
import { ConfirmPopover } from '../components/GlassPopover';
import { GlassSegmented } from '../components/GlassSegmented';
import { bridgeClient } from '../services/bridge';
import type { AppearanceSettings, CatalogAction, GpuProbe, ProfileCatalog, RevisionedSnapshot, VmSnapshot,
  IsolationAudit, IsolationCheck, ProfileDefinition, ThemeMode, TransportKind } from '../types/api';
import { hasPlaintextConfigFields } from '../utils/configAi';
import {
  canAllocate, computeChanges, DEFAULT_CPUS, DEFAULT_FIXED_MB, DEFAULT_GPU_PCT, driverStatus, dynamicLock,
  fixedMemoryBadge, formatVramTier, gb, gpuPartition, gpuStatus, liveMemoryLabel, matchesMemory, startupMb,
} from '../utils/compute';

interface SettingsViewProps {
  snapshot: RevisionedSnapshot;
  appearance: AppearanceSettings;
  transport: TransportKind;
  pendingAction: string | null;
  catalog: ProfileCatalog | null;
  onCatalogAction: (action: CatalogAction, payload: Record<string, unknown>, revision: number) => Promise<boolean>;
  auditPending: boolean;
  auditProfileId?: string;
  auditResult?: IsolationAudit;
  auditMessage?: string;
  onRunAudit: (profileId: string, revision: number) => Promise<void>;
  onCancelAudit: () => Promise<void>;
  onChangeAppearance: (next: AppearanceSettings) => void;
  onApplyCompute: (changes: ReturnType<typeof computeChanges>, confirmed: boolean) => void;
  onToggleClipboard: (enabled: boolean) => void;
}

const THEME_OPTIONS: ReadonlyArray<{ value: ThemeMode; label: string }> = [
  { value: 'light', label: '浅色外观' },
  { value: 'dark', label: '深色外观' },
];

const NEW_PROFILE = {
  account_label: '',
  vm: { vm_name: '', vm_id: '', credential_ref: '', rdp: { host: '', port: 3389 } },
  identity: { vm_id: '', static_mac: '', guest_computer_name: '', guest_username: '', expected_timezone_id: '' },
  network: { probe_ports: [], expected_exit_ip: '', expected_country: '' },
  bridge: { enabled: false, root_dir: '', daemon_task_name: '', locked_dir: '' },
};

// Keep saved machine bindings out of the editor DOM. Unchanged placeholders
// round-trip to their original values before validation and binding comparison.
function profileDraft(id: string, original: ProfileDefinition) {
  const hidden = new Map<string, string>();
  const text = JSON.stringify(original, (key, value) => {
    if (typeof value !== 'string' || !value) return value;
    if (!['vm_name', 'computer_name', 'guest_computer_name', 'guest_username', 'host', 'expected_exit_ip'].includes(key)
      && !/[\\/](?:Users|home)[\\/]|PCI[\\#]/i.test(value)) return value;
    const token = `<保留原值 ${hidden.size + 1}>`;
    hidden.set(key + token, value);
    return token;
  }, 2);
  return { id, original, hidden, text };
}

function ProfileSettings({ catalog, pendingAction, onCatalogAction }: Pick<
  SettingsViewProps, 'catalog' | 'pendingAction' | 'onCatalogAction'
>) {
  const [draft, setDraft] = useState<{
    id: string; text: string; original?: ProfileDefinition; hidden?: Map<string, string>;
  } | null>(null);
  const [error, setError] = useState('');
  const [confirmation, setConfirmation] = useState<{
    anchor: HTMLElement; title: string; description?: string; apply: () => void;
  } | null>(null);
  const readId = useRef(0);
  if (!catalog) return null;
  const legacy = catalog.schema_version === '1.1';
  const busy = pendingAction !== null;

  const openEditor = async (id: string) => {
    const request = ++readId.current;
    setError('');
    try {
      const detail = await bridgeClient.getProfileCatalog(id);
      if (request !== readId.current || !detail.profile) return;
      setDraft(profileDraft(id, detail.profile));
    } catch {
      if (request === readId.current) setError('读取绑定失败，请刷新后重试。');
    }
  };

  const save = (anchor: HTMLElement) => {
    if (!draft) return;
    setError('');
    let profile: Partial<ProfileDefinition>;
    try {
      profile = JSON.parse(draft.text, (key, value) =>
        typeof value === 'string' ? draft.hidden?.get(key + value) ?? value : value);
      if (!profile || typeof profile !== 'object' || Array.isArray(profile)) throw new Error();
    } catch {
      setError('请填写有效的 JSON 对象。');
      return;
    }
    if (hasPlaintextConfigFields(profile)) {
      setError('请使用凭据文件引用，移除明文密钥字段。');
      return;
    }
    const original = draft.original;
    const confirmBinding = Boolean(original && (
      (profile.identity && Object.entries(profile.identity).some(([key, value]) =>
        value !== original.identity[key as keyof ProfileDefinition['identity']]))
      || (profile.vm && (['provider', 'vm_id', 'vm_name', 'computer_name'] as const).some((key) =>
        profile.vm?.[key] !== undefined && profile.vm[key] !== original.vm[key]))
    ));
    const apply = () => {
      void onCatalogAction(original ? 'profile_update' : 'profile_create',
        { profile_id: draft.id, profile, confirm_binding: confirmBinding }, catalog.catalog_revision)
        .then((saved) => { if (saved) setDraft(null); });
    };
    if (confirmBinding) {
      setConfirmation({ anchor, title: '确认修改虚拟机或身份绑定？', apply });
    } else {
      apply();
    }
  };

  return (
    <section className="glass-surface glass-card profile-settings">
      <div className="card-head">
        <div className="card-title"><Layers2 size={17} color="var(--accent)" /> 工作区</div>
        {legacy ? (
          <button type="button" className="btn btn-sm" disabled={busy}
            onClick={() => void onCatalogAction('profile_create', { migrate: true }, catalog.catalog_revision)}>
            启用多工作区
          </button>
        ) : (
          <button type="button" className="btn btn-sm" disabled={busy} onClick={() => {
            ++readId.current;
            setError('');
            setDraft({ id: '', text: JSON.stringify(NEW_PROFILE, null, 2) });
          }}>新建</button>
        )}
      </div>
      {!legacy && catalog.profiles.length > 0 && (
        <div className="profile-list">
          {catalog.profiles.map((profile) => {
            const active = profile.id === catalog.active_profile_id;
            return (
              <div className="profile-entry" key={profile.id}>
                <div>
                  <strong>{profile.profile_name}</strong>
                  <small>{profile.id}{profile.account_label ? ' · ' + profile.account_label : ''}{active ? ' · 当前' : ''}</small>
                </div>
                <button type="button" className="btn btn-sm" disabled={busy}
                  onClick={() => void openEditor(profile.id)}>编辑</button>
                <button type="button" className="btn btn-sm" disabled={busy || active} onClick={(event) => {
                  setConfirmation({
                    anchor: event.currentTarget,
                    title: '从目录移除“' + profile.profile_name + '”？',
                    description: '虚拟机和文件会保留。',
                    apply: () => { void onCatalogAction('profile_remove', { profile_id: profile.id }, catalog.catalog_revision); },
                  });
                }}>移除</button>
              </div>
            );
          })}
        </div>
      )}
      {legacy && <p className="profile-hint">启用后会保留现有工作区，并备份已保存的 1.1 配置。添加第二个工作区前，请登记现有工作区的账号和身份绑定。</p>}
      {catalog.warnings.map((warning) => <p className="profile-hint" key={warning}>{warning}</p>)}
      {draft && (
        <div className="profile-editor">
          {!draft.original && <label><span>工作区 ID</span>
            <input className="glass-input" value={draft.id} onChange={(event) => setDraft({ ...draft, id: event.target.value })}
              placeholder="workspace-2" maxLength={64} disabled={busy} />
          </label>}
          <label><span>工作区配置</span>
            {draft.hidden?.size ? <small>绑定信息已隐藏。保留占位符可沿用原值，替换占位符可修改绑定。</small> : null}
            <textarea className="glass-textarea" value={draft.text} onChange={(event) => setDraft({ ...draft, text: event.target.value })}
              spellCheck={false} rows={16} disabled={busy} />
          </label>
          <div className="profile-editor-actions">
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => setDraft(null)}>取消</button>
            <button type="button" className="btn btn-sm btn-primary" disabled={busy || !draft.id} onClick={(event) => save(event.currentTarget)}>保存</button>
          </div>
        </div>
      )}
      <ConfirmPopover
        open={confirmation !== null}
        anchorEl={confirmation?.anchor ?? null}
        onClose={() => setConfirmation(null)}
        onConfirm={() => confirmation?.apply()}
        title={confirmation?.title ?? ''}
        description={confirmation?.description}
        disabled={busy}
      />
      {error && <p role="alert" className="profile-hint profile-error">{error}</p>}
    </section>
  );
}

const CHECK_LABELS: Record<IsolationCheck, string> = {
  rdp_locks: '远程桌面重定向',
  profile_uniqueness: '工作区绑定唯一性',
  placeholders: '示例值与 Bridge 登记',
  guest_locale: '客机语言和区域',
  guest_timezone: '客机时区',
  guest_clock: '客机时钟',
  egress_boundary: '网络出站边界',
  proxied_egress: '代理出口',
  identity_drift: '身份绑定一致性',
  gpu_acceleration: 'GPU 加速',
  memory_footprint: '内存配置',
};

const AUDIT_STATUS = { pass: '通过', warn: '需核实', fail: '发现偏差', skip: '跳过' };

function AuditSettings({
  anchor, catalog, auditPending, auditProfileId, auditResult, auditMessage, onRunAudit, onCancelAudit,
}: Pick<SettingsViewProps, 'catalog' | 'auditPending' | 'auditProfileId' | 'auditResult'
  | 'auditMessage' | 'onRunAudit' | 'onCancelAudit'> & { anchor: React.Ref<HTMLElement> }) {
  const [selection, setSelection] = useState('');
  const [cancelling, setCancelling] = useState(false);
  if (!catalog) return null;
  const selected = catalog.profiles.some(({ id }) => id === selection) ? selection : catalog.active_profile_id;
  const audited = catalog.profiles.find(({ id }) => id === auditProfileId);
  const hasAuditStatus = Boolean(auditPending || auditMessage || (auditResult && audited));

  return (
    <section ref={anchor} className="glass-surface glass-card profile-settings">
      <div className="card-head">
        <div className="card-title"><ShieldCheck size={17} color="var(--accent)" /> 隔离审计</div>
      </div>
      <div className="audit-toolbar">
        <label className="audit-toolbar-label" htmlFor="audit-profile-select">工作区</label>
        <select
          id="audit-profile-select"
          className="glass-input profile-selector"
          value={selected}
          disabled={auditPending}
          onChange={(event) => setSelection(event.target.value)}
        >
          {catalog.profiles.map(({ id, profile_name }) => (
            <option key={id} value={id}>{profile_name}</option>
          ))}
        </select>
        <div className="audit-toolbar-actions">
          <button
            type="button"
            className="btn btn-sm btn-primary"
            disabled={auditPending}
            onClick={() => void onRunAudit(selected, catalog.catalog_revision)}
          >
            运行审计
          </button>
          <button
            type="button"
            className="btn btn-sm"
            disabled={!auditPending || cancelling}
            onClick={() => {
              setCancelling(true);
              void onCancelAudit().finally(() => setCancelling(false));
            }}
          >
            取消审计
          </button>
        </div>
      </div>
      {hasAuditStatus && (
        <div className="audit-status" role="status">
          {auditPending && <p className="profile-hint">正在收集只读证据，最长 30 秒。</p>}
          {auditMessage && <p className="profile-hint">{auditMessage}</p>}
          {auditResult && audited && <p className="profile-hint">{audited.profile_name} · 审计结果</p>}
        </div>
      )}
      {auditResult && audited && (
        <ul className="audit-results" aria-label="审计结果">
          {auditResult.checks.map(({ check, status, summary }) => (
            <li className="profile-entry" key={check}>
              <div><strong>{CHECK_LABELS[check]}</strong><small>{summary}</small></div>
              <span className={`badge ${CHECK_TONES[status]}`}>
                {AUDIT_STATUS[status]}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

const CAPABILITIES = [
  ['dx12', 'DX12'], ['cuda', 'CUDA'], ['nvenc', 'NVENC'], ['vulkan', 'Vulkan'], ['opengl', 'OpenGL'],
] as const;
const CHECK_TONES = { pass: 'ok', warn: 'warn', fail: 'danger', skip: 'idle' };
const PROBE_STATUS = { pass: '通过', warn: '需复测', fail: '失败', skip: '已跳过' };

function MemoryMeter({ vm }: { vm: VmSnapshot }) {
  const assigned = vm.memory_assigned_mb;
  const demand = vm.memory_demand_mb;
  const free = vm.host_ram_free_mb;
  const total = Math.max(assigned + free, vm.host_ram_total_mb, 1);
  const width = (mb: number) => `${100 * mb / total}%`;
  return (
    <div className="memory-meter tabular">
      <div className="memory-track" aria-hidden="true">
        <span className="memory-assigned" style={{ width: width(assigned) }}>
          <span className="memory-demand" style={{ width: `${Math.min(100, demand * 100 / (assigned || 1))}%` }} />
        </span>
        <span className="memory-free" style={{ width: width(free) }} />
      </div>
      <div className="compute-row card-sub">
        <span><i className="dot memory-assigned" /> {vm.state === 'Off' ? '已关机，未分配内存' : `已分配 ${gb(assigned)} GB`}</span>
        <span><i className="dot memory-demand" /> 需求 {gb(demand)} GB</span>
        <span><i className="dot memory-free" /> 宿主机可用 {gb(free)} GB</span>
      </div>
    </div>
  );
}

function ComputeCard({
  snapshot: { vm, config_summary: presets, snapshot_epoch }, pendingAction, onApplyCompute, catalog, auditPending, onRunAudit,
}: Pick<SettingsViewProps, 'snapshot' | 'pendingAction' | 'onApplyCompute' | 'catalog' | 'auditPending' | 'onRunAudit'>) {
  const applyRef = useRef<HTMLButtonElement>(null);
  const cpus = presets.cpu_presets ?? DEFAULT_CPUS;
  const fixed = presets.fixed_memory_presets_mb ?? DEFAULT_FIXED_MB;
  const dynamic = presets.memory_presets_mb;
  const gpu = gpuPartition(vm);
  const attached = gpu.state === 'attached';
  const driver = driverStatus(gpu);
  const tiers = presets.gpu_vram_presets_pct ?? DEFAULT_GPU_PCT;
  const [gpuPercent, setGpuPercent] = useState(gpu.vram_quota_pct ?? undefined);
  const [probing, setProbing] = useState(false);
  const [probeError, setProbeError] = useState('');
  const [lastProbe, setLastProbe] = useState<GpuProbe | null>(null);
  const probe = lastProbe && (!gpu.probe || Date.parse(lastProbe.probed_at) > Date.parse(gpu.probe.probed_at))
    ? lastProbe : gpu.probe;
  const limited = probe?.summary_code === 'SESSION0_PARTIAL'
    || probe?.checks?.vulkan === 'warn' || probe?.checks?.opengl === 'warn';
  const lock = dynamicLock(vm);
  const customMemory = fixedMemoryBadge(vm, fixed);
  const [cpu, setCpu] = useState(vm.cpu_count);
  const [mode, setMode] = useState(vm.dynamic_memory && !lock ? 'dynamic' : 'fixed');
  const [fixedMb, setFixedMb] = useState(vm.dynamic_memory ? fixed.find((n) => canAllocate(vm, n)) : startupMb(vm));
  const [dynamicId, setDynamicId] = useState(dynamic.find((p) => matchesMemory(vm, p))?.id ?? (!vm.dynamic_memory ? dynamic[0]?.id : undefined));
  const [confirm, setConfirm] = useState(false);
  const isFixed = mode === 'fixed';
  const memory = isFixed ? fixedMb : dynamic.find((p) => p.id === dynamicId);
  const changes = computeChanges(vm, cpu, memory, gpuPercent);
  const split = changes.dynamicId !== undefined && cpu !== vm.cpu_count;
  const running = vm.state === 'Running';
  const busy = pendingAction !== null || auditPending || probing;
  const insufficient = !canAllocate(vm, typeof memory === 'number' ? memory : memory?.startup_mb ?? startupMb(vm));
  const incompatible = vm.dynamic_memory && Boolean(lock);
  const disabled = busy || incompatible || insufficient || (!running && vm.state !== 'Off') || split || !changes.diff.length
    || (memory === undefined && isFixed === vm.dynamic_memory);
  const applying = pendingAction === 'vm_apply_compute_preset' || pendingAction === 'vm_apply_memory_preset';

  const runProbe = async () => {
    setProbing(true);
    setProbeError('');
    try {
      const result = await bridgeClient.vmProbeGpu(snapshot_epoch);
      if (result.ok && result.data) setLastProbe(result.data);
      else setProbeError(result.error?.code === 'PROFILE_CHANGED' ? '工作区已切换，请刷新后重试' : '检测失败，请稍后重试');
    } catch {
      setProbeError('检测失败，请检查连接后重试');
    } finally {
      setProbing(false);
    }
  };

  return (
    <section className="glass-surface glass-card compute-card">
      <div className="card-head">
        <div className="card-title"><Cpu size={17} color="var(--accent)" /> 工作站算力与显卡直通</div>
      </div>
      <div className="inner-tile gpu-strip">
        <div className="compute-row">
          <strong>
            <span className={`dot ${attached ? 'ok' : lock ? 'warn' : 'idle'}`} /> {gpuStatus(gpu)}
          </strong>
          {attached && <span className={`badge ${driver.tone}`}>{driver.label}</span>}
        </div>
        {attached && (
          <>
            <div className="card-sub">{gpu.shared_pool_note || '客机与宿主机共享物理显存，配额为使用上限。'}</div>
            <div className="compute-row" aria-label="加速能力">
              {CAPABILITIES.map(([key, label]) => {
                const status = probe?.checks?.[key] ?? 'skip';
                const description = `${label} · ${probe ? PROBE_STATUS[status] : '尚未检测'}`;
                return <span key={key} className={`badge ${CHECK_TONES[status]}`}
                  title={description} aria-label={description}>{label}</span>;
              })}
            </div>
            <div className="compute-row" role="status">
              <span title={!running ? '需先开机检测' : undefined}>
                <button type="button" className="btn btn-sm" disabled={!running || busy || confirm} title={!running ? '需先开机检测' : undefined}
                  onClick={runProbe} aria-busy={probing}>
                  {probing && <Loader2 className="spin" size={13} />}
                  {probing ? '检测中' : '检测加速能力'}
                </button>
              </span>
              <span className="card-sub tabular">
                {probe ? `上次检测 ${new Date(probe.probed_at).toLocaleString('zh-CN', { hour12: false })}` : '尚未检测'}
              </span>
            </div>
            {probeError && <div role="alert" className="card-sub profile-error">{probeError}</div>}
            {limited && <div className="card-sub">后台探测受限，Vulkan/OpenGL 可在远程桌面内复测</div>}
            {probe?.summary_code === 'DRIVER_ERROR' && <div className="card-sub compute-warning">驱动或核心加速检测失败，请检查客机驱动</div>}
            {probe?.summary_code === 'UNPROBED' && <div className="card-sub">未获取完整检测结果，请稍后重试</div>}
          </>
        )}
      </div>
      <fieldset disabled={busy || confirm} className="compute-controls">
        <div className="compute-row">
          <strong>处理器</strong>
          <span className="badge idle tabular">当前：{vm.cpu_count} vCPU</span>
        </div>
        <GlassSegmented ariaLabel="处理器" layoutId="compute-cpu" value={String(cpu)}
          options={cpus.map((n) => ({ value: String(n), label: `${n} vCPU` }))}
          onChange={(value) => setCpu(Number(value))} />

        <div className="compute-row">
          <strong>客机内存</strong>
          <span className="badge accent tabular">
            当前：{vm.dynamic_memory ? liveMemoryLabel(vm) : `${gb(startupMb(vm))} GB（固定内存）`}
          </span>
        </div>
        <MemoryMeter vm={vm} />
        {lock ? (
          <div className="card-sub compute-warning">
            <Lock size={12} /> {attached
              ? '已开启显卡直通，Hyper-V 强制使用固定内存（可自由切换固定 GB 档位，移除显卡直通后解锁动态内存）'
              : lock.message}
          </div>
        ) : (
          <GlassSegmented ariaLabel="内存模式" layoutId="compute-mode" value={mode}
            options={[{ value: 'fixed', label: '固定内存' }, { value: 'dynamic', label: '动态内存' }]}
            onChange={setMode} />
        )}
        {isFixed ? (
          <GlassSegmented ariaLabel="固定内存容量" layoutId="compute-fixed" value={String(fixedMb)}
            options={[
              ...(customMemory ? [{ value: String(startupMb(vm)), label: <span className="badge idle">{customMemory}</span>, disabled: true }] : []),
              ...fixed.map((n) => ({ value: String(n), label: `${gb(n)} GB`, disabled: !canAllocate(vm, n) })),
            ]}
            onChange={(value) => setFixedMb(Number(value))} />
        ) : (
          <GlassSegmented ariaLabel="动态内存档位" layoutId="compute-dynamic" value={dynamicId ?? ''}
            options={dynamic.map((p) => ({ value: p.id, label: p.label }))}
            onChange={setDynamicId} />
        )}
        {isFixed && fixed.some((n) => !canAllocate(vm, n)) && (
          <div className="card-sub">灰色档位超出宿主机可用内存{running ? '（含关机后释放的客机内存）' : ''}。</div>
        )}

        {attached && (
          <>
            <div className="compute-row">
              <strong>显存上限配额</strong>
              <span className="badge idle tabular">
                当前：{gpu.vram_quota_pct == null ? '未知' : formatVramTier(gpu.vram_quota_pct, gpu.host_vram_mb)}
              </span>
            </div>
            <GlassSegmented ariaLabel="显存上限配额" layoutId="compute-vram" value={String(gpuPercent)}
              options={tiers.map((n) => ({ value: String(n), label: formatVramTier(n, gpu.host_vram_mb) }))}
              onChange={(value) => setGpuPercent(Number(value))} />
          </>
        )}
      </fieldset>
      <div className="card-sub" role="status">
        {!running && vm.state !== 'Off' ? '请在运行中或关机时应用配置。'
          : incompatible ? '当前动态内存与显卡状态不兼容，请先在 Hyper-V 中核对配置。'
          : split ? '动态内存与处理器需分别应用，请先还原其中一项。'
          : insufficient && changes.diff.length ? '宿主机可用内存不足，请选择更小的档位。'
          : changes.diff.join('、') || '当前配置已生效'}
      </div>
      <div className="compute-actions">
        <button type="button" className="btn" disabled={busy || !catalog}
          onClick={() => catalog && void onRunAudit(catalog.active_profile_id, catalog.catalog_revision)}>
          <ShieldCheck size={14} /> {auditPending ? '审计中' : '运行 11 项审计'}
        </button>
        <button type="button" ref={applyRef} className="btn btn-primary" disabled={disabled}
          onClick={() => running ? setConfirm(true) : onApplyCompute(changes, false)}>
          {applying ? '应用中' : '应用配置'}
        </button>
      </div>
      <ConfirmPopover open={confirm && running} anchorRef={applyRef} onClose={() => setConfirm(false)}
        onConfirm={() => onApplyCompute(changes, true)} title="重启并应用配置？"
        description={`${changes.diff.join('、')}。远程桌面将断开，请先保存客机中的工作。`}
        confirmLabel="确认重启" cancelLabel="取消" align="end" width={320} tone="danger" disabled={disabled} />
    </section>
  );
}

export function SettingsView({
  snapshot,
  appearance,
  transport,
  pendingAction,
  catalog,
  onCatalogAction,
  auditPending,
  auditProfileId,
  auditResult,
  auditMessage,
  onRunAudit,
  onCancelAudit,
  onChangeAppearance,
  onApplyCompute,
  onToggleClipboard,
}: SettingsViewProps) {
  const { vm, config_summary } = snapshot;
  const auditAnchor = useRef<HTMLElement>(null);
  // A fresh probe must not discard pending preset selections.
  const gpu = gpuPartition(vm);
  const hardwareKey = JSON.stringify([vm.cpu_count, liveMemoryLabel(vm), vm.state, vm.uptime_started_at,
    gpu.state, gpu.gpu_name, gpu.driver_sync, gpu.host_vram_mb, gpu.vram_quota_pct, config_summary]);

  return (
    <div className="view-scroll">
      <ProfileSettings catalog={catalog} pendingAction={pendingAction} onCatalogAction={onCatalogAction} />
      <AuditSettings
        anchor={auditAnchor}
        catalog={catalog}
        auditPending={auditPending}
        auditProfileId={auditProfileId}
        auditResult={auditResult}
        auditMessage={auditMessage}
        onRunAudit={onRunAudit}
        onCancelAudit={onCancelAudit}
      />
      <div className="card-grid">
        <ComputeCard
          key={hardwareKey}
          snapshot={snapshot}
          pendingAction={pendingAction}
          onApplyCompute={onApplyCompute}
          auditPending={auditPending}
          catalog={catalog}
          onRunAudit={(id, revision) => {
            auditAnchor.current?.scrollIntoView({ block: 'start' });
            return onRunAudit(id, revision);
          }}
        />

        <section className="glass-surface glass-card">
          <div className="card-head">
            <div className="card-title">
              <ShieldCheck size={17} color="var(--ok-dot)" />
              <span>RDP 隔离与隐私边界</span>
            </div>
            <span className="badge ok">零宿主机盘映射</span>
          </div>

          <div className="kv-list">
            <div className="kv-row">
              <div>
                <div style={{ fontWeight: 620 }}>宿主机 ↔ 客机剪贴板</div>
                <div className="card-sub">开启后可在宿主机用中文输入法打字，直接复制粘贴进客机 Claude 客户端</div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={vm.policies.clipboard_enabled}
                className={`ios-switch ${vm.policies.clipboard_enabled ? 'on' : ''}`}
                onClick={() => onToggleClipboard(!vm.policies.clipboard_enabled)}
                disabled={pendingAction !== null}
              />
            </div>

            <div className="kv-row">
              <span className="kv-key">磁盘重定向（X: 盘等）</span>
              <span className="badge ok">
                <Lock size={11} /> {vm.policies.drives_blocked ? '已锁死禁止' : '已开启'}
              </span>
            </div>

            <div className="kv-row">
              <div>
                <div className="kv-key">时区重定向（防泄漏本地时区）</div>
                <div className="card-sub" style={{ fontSize: 11 }}>
                  配置已锁定关闭，需配合客机 GPO（fEnableTimeZoneRedirection=0）生效
                </div>
              </div>
              <span className="badge ok">
                <Lock size={11} /> {vm.policies.timezone_redirection_blocked ? '配置已锁 · 需客机 GPO' : '已开启'}
              </span>
            </div>

            <div className="kv-row">
              <span className="kv-key">麦克风 / USB / 打印机重定向</span>
              <span className="badge ok">
                <Lock size={11} /> {vm.policies.audio_capture_blocked ? '已锁死禁止' : '已开启'}
              </span>
            </div>
          </div>
        </section>
      </div>

      <section className="glass-surface glass-card">
        <div className="card-head">
          <div>
            <div className="card-title">
              <Palette size={17} color="var(--accent)" />
              <span>外观风格与玻璃质感</span>
            </div>
            <div className="card-sub">
              默认为柔化版苹果 iOS 27 液态玻璃，可随时在右上角调色盘或此处实时微调
            </div>
          </div>
          <GlassSegmented
            value={appearance.theme}
            options={THEME_OPTIONS}
            onChange={(theme) => onChangeAppearance({ ...appearance, theme })}
            layoutId="settings-theme-seg"
            ariaLabel="明暗模式"
          />
        </div>

        <AppearanceControls
          value={appearance}
          onChange={onChangeAppearance}
          showThemeSwitch={false}
        />

        <div className="divider-line" />

        <div className="kv-list">
          <div className="kv-row">
            <span className="kv-key">当前工作台 Profile</span>
            <span className="kv-val">{snapshot.profile_name}</span>
          </div>
          <div className="kv-row">
            <span className="kv-key">本地配置路径（已加入 .gitignore）</span>
            <span className="kv-val mono">{config_summary.config_path.replace(/([\\/](?:Users|home)[\\/])[^\\/]+/gi, '$1…')}</span>
          </div>
          <div className="kv-row">
            <span className="kv-key">当前后端传输通道</span>
            <span className="kv-val">
              {transport === 'pywebview'
                ? snapshot.mode === 'mock'
                  ? 'pywebview 桌面直连（假数据试看模式）'
                  : 'pywebview 桌面直连'
                : transport === 'http'
                  ? '本地 HTTP 调试'
                  : '内置 Mock 预览（可加 ?backend=http 连本地后端）'}
            </span>
          </div>
        </div>
      </section>
    </div>
  );
}
