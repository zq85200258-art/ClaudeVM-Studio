import { useState } from 'react';
import { Cpu, Lock, Palette, ShieldCheck } from 'lucide-react';
import { motion } from 'motion/react';
import { AppearanceControls } from '../components/AppearanceControls';
import { ConfirmPopover } from '../components/GlassPopover';
import { GlassSegmented } from '../components/GlassSegmented';
import type { AppearanceSettings, CockpitSnapshot, MemoryPreset, ThemeMode, TransportKind } from '../types/api';
import { SPRING_SURFACE } from '../utils/springs';

interface SettingsViewProps {
  snapshot: CockpitSnapshot;
  appearance: AppearanceSettings;
  transport: TransportKind;
  pendingAction: string | null;
  onChangeAppearance: (next: AppearanceSettings) => void;
  onApplyMemoryPreset: (presetId: string) => void;
  onToggleClipboard: (enabled: boolean) => void;
}

const THEME_OPTIONS: ReadonlyArray<{ value: ThemeMode; label: string }> = [
  { value: 'light', label: '浅色外观' },
  { value: 'dark', label: '深色外观' },
];

export function SettingsView({
  snapshot,
  appearance,
  transport,
  pendingAction,
  onChangeAppearance,
  onApplyMemoryPreset,
  onToggleClipboard,
}: SettingsViewProps) {
  const { vm, config_summary } = snapshot;
  const [confirmPreset, setConfirmPreset] = useState<{ preset: MemoryPreset; anchorEl: HTMLButtonElement } | null>(null);
  const memPct = Math.min(100, Math.round((vm.memory_demand_mb / Math.max(1, vm.memory_max_mb)) * 100));
  const isApplyingMem = pendingAction === 'vm_apply_memory_preset';

  return (
    <div className="view-scroll">
      <div className="card-grid">
        <section className="glass-surface glass-card">
          <div className="card-head">
            <div className="card-title">
              <Cpu size={17} color="var(--accent)" />
              <span>Hyper-V 动态内存档位</span>
            </div>
            <span className={`badge ${vm.dynamic_memory ? 'ok' : 'warn'}`}>
              {vm.dynamic_memory ? '动态内存已开' : '静态锁定'}
            </span>
          </div>

          <div>
            <div className="kv-row" style={{ marginBottom: 6 }}>
              <span className="kv-key">实际需求 / 当前分配 / 上限</span>
              <span className="kv-val tabular">
                {(vm.memory_demand_mb / 1024).toFixed(1)} / {(vm.memory_assigned_mb / 1024).toFixed(1)} /{' '}
                {(vm.memory_max_mb / 1024).toFixed(0)} GB
              </span>
            </div>
            <div className="gauge-track">
              <motion.div
                className="gauge-fill ok"
                initial={false}
                animate={{ width: `${memPct}%` }}
                transition={SPRING_SURFACE}
              />
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {config_summary.memory_presets_mb.map((preset) => {
              const active = vm.memory_min_mb === preset.min_mb && vm.memory_max_mb === preset.max_mb;
              const isSelectedForConfirm = confirmPreset?.preset.id === preset.id;
              return (
                <button
                  key={preset.id}
                  type="button"
                  className={`btn ${active ? 'btn-primary' : ''} ${isSelectedForConfirm ? 'btn-active-icon' : ''}`}
                  disabled={isApplyingMem || active}
                  aria-expanded={isSelectedForConfirm}
                  aria-haspopup="dialog"
                  onClick={(e) => {
                    if (isSelectedForConfirm) {
                      setConfirmPreset(null);
                    } else {
                      setConfirmPreset({ preset, anchorEl: e.currentTarget });
                    }
                  }}
                >
                  {preset.label}
                </button>
              );
            })}
          </div>

          <div className="card-sub">
            宿主机当前可用内存 <strong className="tabular">{(vm.host_ram_free_mb / 1024).toFixed(1)} GB</strong> /{' '}
            <span className="tabular">{(vm.host_ram_total_mb / 1024).toFixed(1)} GB</span>。
          </div>

          <ConfirmPopover
            open={confirmPreset !== null}
            anchorEl={confirmPreset?.anchorEl ?? null}
            onClose={() => setConfirmPreset(null)}
            onConfirm={() => {
              if (confirmPreset) onApplyMemoryPreset(confirmPreset.preset.id);
            }}
            title={`切换为「${confirmPreset?.preset.label ?? ''}」？`}
            description="应用新的动态内存档位需要重启虚拟机（约 30 秒），远程桌面会暂时断开。"
            confirmLabel="确认重启应用"
            cancelLabel="取消"
            tone="danger"
            align="start"
            width={294}
            disabled={isApplyingMem}
          />
        </section>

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
                disabled={pendingAction === 'vm_toggle_clipboard'}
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
