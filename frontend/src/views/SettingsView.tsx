import { useRef, useState } from 'react';
import { Cpu, Layers2, Lock, Palette, ShieldCheck } from 'lucide-react';
import { AppearanceControls } from '../components/AppearanceControls';
import { ConfirmPopover } from '../components/GlassPopover';
import { GlassSegmented } from '../components/GlassSegmented';
import { bridgeClient } from '../services/bridge';
import type { AppearanceSettings, CatalogAction, CockpitSnapshot, ProfileCatalog,
  IsolationAudit, IsolationCheck, ProfileDefinition, ThemeMode, TransportKind } from '../types/api';
import { hasPlaintextConfigFields } from '../utils/configAi';
import {
  computeChanges, DEFAULT_CPUS, DEFAULT_FIXED_MB, dynamicLock, gpuPartition, liveMemoryLabel, matchesMemory,
} from '../utils/compute';

interface SettingsViewProps {
  snapshot: CockpitSnapshot;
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
  vm: { vm_name: '', vm_id: '', credential_ref: '', rdp: { host: '192.168.0.20', port: 3389 } },
  identity: { vm_id: '', static_mac: '', guest_computer_name: '', guest_username: '', expected_timezone_id: '' },
  network: { probe_ports: [], expected_exit_ip: '', expected_country: '' },
  bridge: { enabled: false, root_dir: '', daemon_task_name: '', locked_dir: '' },
};

function ProfileSettings({ catalog, pendingAction, onCatalogAction }: Pick<
  SettingsViewProps, 'catalog' | 'pendingAction' | 'onCatalogAction'
>) {
  const [draft, setDraft] = useState<{
    id: string; text: string; original?: ProfileDefinition;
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
      setDraft({ id, original: detail.profile,
        text: JSON.stringify(detail.profile, null, 2) });
    } catch (err) {
      if (request === readId.current) setError(err instanceof Error ? err.message : '读取绑定失败');
    }
  };

  const save = (anchor: HTMLElement) => {
    if (!draft) return;
    setError('');
    let profile: Partial<ProfileDefinition>;
    try {
      profile = JSON.parse(draft.text);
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
              <span className={'badge ' + ({ pass: 'ok', warn: 'warn', fail: 'danger', skip: 'idle' }[status])}>
                {AUDIT_STATUS[status]}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ComputeCard({
  snapshot: { vm, config_summary: presets }, pendingAction, onApplyCompute, catalog, auditPending, onRunAudit,
}: Pick<SettingsViewProps, 'snapshot' | 'pendingAction' | 'onApplyCompute' | 'catalog' | 'auditPending' | 'onRunAudit'>) {
  const applyRef = useRef<HTMLButtonElement>(null);
  const cpus = presets.cpu_presets ?? DEFAULT_CPUS;
  const fixed = presets.fixed_memory_presets_mb ?? DEFAULT_FIXED_MB;
  const dynamic = presets.memory_presets_mb;
  const gpu = gpuPartition(vm);
  const gpuLabel = { attached: '已连接', detached: '未配置', unavailable: '不可用', conflict: '异常', unknown: '未知' }[gpu.state];
  const lock = dynamicLock(vm);
  const [cpu, setCpu] = useState(vm.cpu_count);
  const [mode, setMode] = useState(vm.dynamic_memory ? 'dynamic' : 'fixed');
  const [fixedMb, setFixedMb] = useState(fixed.find((n) => matchesMemory(vm, n)) ?? (vm.dynamic_memory ? fixed[0] : undefined));
  const [dynamicId, setDynamicId] = useState(dynamic.find((p) => matchesMemory(vm, p))?.id ?? (!vm.dynamic_memory ? dynamic[0]?.id : undefined));
  const [confirm, setConfirm] = useState(false);
  const isFixed = mode === 'fixed';
  const memory = isFixed ? fixedMb : dynamic.find((p) => p.id === dynamicId);
  const changes = computeChanges(vm, cpu, memory);
  const split = changes.dynamicId !== undefined && cpu !== vm.cpu_count;
  const running = vm.state === 'Running';
  const busy = pendingAction !== null || auditPending;
  const disabled = busy || (!running && vm.state !== 'Off') || split || !changes.diff.length
    || (!isFixed && Boolean(lock) && changes.dynamicId !== undefined)
    || (memory === undefined && isFixed === vm.dynamic_memory);
  const applying = pendingAction === 'vm_apply_compute_preset' || pendingAction === 'vm_apply_memory_preset';

  return (
    <section className="glass-surface glass-card compute-card">
      <div className="card-head">
        <div className="card-title"><Cpu size={17} color="var(--accent)" /> 工作站算力</div>
        <span className={`badge ${gpu.state === 'attached' ? 'ok' : lock ? 'warn' : ''}`}>GPU-PV · {gpuLabel}</span>
      </div>
      <div className="card-sub tabular">
        当前 {vm.cpu_count} vCPU · {liveMemoryLabel(vm)}<br />
        {vm.state === 'Off' ? '已关机，未分配内存' : `已分配 ${(vm.memory_assigned_mb / 1024).toFixed(1)} GB · 需求 ${(vm.memory_demand_mb / 1024).toFixed(1)} GB`}
        {' · '}宿主机可用 {(vm.host_ram_free_mb / 1024).toFixed(1)} GB
      </div>
      <fieldset disabled={busy || confirm} className="compute-controls">
        <GlassSegmented ariaLabel="处理器" layoutId="compute-cpu" value={String(cpu)}
          options={cpus.map((n) => ({ value: String(n), label: `${n} vCPU` }))}
          onChange={(value) => setCpu(Number(value))} />
        <div className="compute-modes">
          <GlassSegmented ariaLabel="内存模式" layoutId="compute-mode" value={mode}
            options={lock ? [{ value: 'fixed', label: '固定内存' }] : [
              { value: 'fixed', label: '固定内存' }, { value: 'dynamic', label: '动态内存' },
            ]}
            onChange={setMode} />
          {lock && <span className="badge warn"><Lock size={12} /> {lock.message}</span>}
        </div>
        {isFixed ? (
          <GlassSegmented ariaLabel="固定内存容量" layoutId="compute-fixed" value={String(fixedMb)}
            options={fixed.map((n) => ({ value: String(n), label: `${n / 1024} GB` }))}
            onChange={(value) => setFixedMb(Number(value))} />
        ) : !lock && (
          <GlassSegmented ariaLabel="动态内存档位" layoutId="compute-dynamic" value={dynamicId ?? ''}
            options={dynamic.map((p) => ({ value: p.id, label: p.label }))}
            onChange={setDynamicId} />
        )}
      </fieldset>
      <div className="card-sub" role="status">
        {!running && vm.state !== 'Off' ? '请在运行中或关机时应用配置。'
          : split ? '动态内存与处理器需分别应用，请先还原其中一项。'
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
  const hardwareKey = JSON.stringify([vm.cpu_count, liveMemoryLabel(vm), vm.state, gpuPartition(vm), config_summary]);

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
            <span className="kv-val mono">{config_summary.config_path}</span>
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
