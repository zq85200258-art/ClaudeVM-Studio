import { driverStatus, exitAddress, gpuPartition, gpuStatus, liveMemoryLabel, shortGpuLabel, shortRamLabel } from '../utils/compute';
import { useEffect, useRef } from 'react';
import { elapsedSeconds } from '../services/bridge';
import { Moon, Palette, Power, RefreshCw, ShieldCheck, Sun, X } from 'lucide-react';
import type { AppearanceSettings, BridgeLiveJob, CockpitSnapshot, NavTab } from '../types/api';
import { formatElapsedCompact, translateVmState } from '../utils/configAi';
import { AppearanceControls } from './AppearanceControls';
import { ConfirmPopover, GlassPopover } from './GlassPopover';

interface TopStatusBarProps {
  snapshot: CockpitSnapshot;
  bridgeElapsed: string;
  now: number;
  appearance: AppearanceSettings;
  appearanceOpen: boolean;
  shutdownOpen: boolean;
  pendingAction: string | null;
  onNavigate: (tab: NavTab) => void;
  onToggleTheme: () => void;
  onToggleAppearance: () => void;
  onCloseAppearance: () => void;
  onOpenShutdown: () => void;
  onCloseShutdown: () => void;
  onChangeAppearance: (next: AppearanceSettings) => void;
  onRefresh: () => void;
  onPowerToggle: () => void;
}

function activityLabel(job: BridgeLiveJob | null | undefined): string {
  if (job?.cancel_requested) return '停止中';
  if (job?.stage === 'preparing' || job?.phase === 'starting') return '准备中';
  if (job?.stage === 'exporting') return '回传中';
  switch (job?.phase) {
    case 'thinking': return '思考中';
    case 'streaming_text': return '回复中';
    case 'writing_file': return '写文件中';
    case 'running_tool': return '调工具中';
    default: return '执行中';
  }
}

export function TopStatusBar({
  snapshot,
  bridgeElapsed,
  now,
  appearance,
  appearanceOpen,
  shutdownOpen,
  pendingAction,
  onNavigate,
  onToggleTheme,
  onToggleAppearance,
  onCloseAppearance,
  onOpenShutdown,
  onCloseShutdown,
  onChangeAppearance,
  onRefresh,
  onPowerToggle,
}: TopStatusBarProps) {
  const appearanceBtnRef = useRef<HTMLButtonElement | null>(null);
  const shutdownBtnRef = useRef<HTMLButtonElement | null>(null);
  const theme = appearance.theme;

  const vmRunning = snapshot.vm.state === 'Running';
  const gpu = gpuPartition(snapshot.vm);
  const hardware = [
    `${translateVmState(snapshot.vm.state)} · ${snapshot.vm.cpu_count} vCPU · ${liveMemoryLabel(snapshot.vm)}`,
    gpuStatus(gpu),
    gpu.state === 'attached' && driverStatus(gpu).label,
    '查看工作站算力与显卡直通',
  ].filter(Boolean).join('\n');
  const netOk = snapshot.network.gateway_state === 'online' && snapshot.network.exit_verified;
  const liveJob = snapshot.bridge.live_job;
  const bridgeJobActive = Boolean(liveJob?.active || snapshot.bridge.active_job_id || (snapshot.bridge.queues?.running ?? 0) > 0);
  const activeJob = liveJob?.active ? liveJob : null;
  const bridgeOk =
    snapshot.bridge.daemon_healthy &&
    !snapshot.bridge.daemon_stale &&
    snapshot.bridge.guest_claude_logged_in &&
    !snapshot.bridge.circuit_breaker.tripped;
  const bridgeAge = elapsedSeconds(snapshot.bridge.heartbeat_at, snapshot.bridge.heartbeat_age_sec, now);
  const bridgeDotTone = bridgeOk
    ? 'ok'
    : !snapshot.bridge.daemon_healthy || snapshot.bridge.daemon_stale || snapshot.bridge.circuit_breaker.tripped
      ? 'danger'
      : 'warn';
  const bridgeStatusText = !snapshot.bridge.enabled
    ? '桥接未启用'
    : !snapshot.bridge.daemon_healthy || snapshot.bridge.daemon_stale
      ? snapshot.bridge.heartbeat_at
        ? `守护离线 · ${formatElapsedCompact(bridgeAge)}前`
        : '守护未运行'
      : `${snapshot.bridge.guest_claude_logged_in ? '已登录' : '待登录'} · ${formatElapsedCompact(bridgeAge)}前`;

  useEffect(() => {
    if (!vmRunning && shutdownOpen) onCloseShutdown();
  }, [vmRunning, shutdownOpen, onCloseShutdown]);

  const isRefreshing = pendingAction === 'network_verify';
  const isPowering = pendingAction === 'vm_power';
  const applying = pendingAction === 'vm_apply_compute_preset' || pendingAction === 'vm_apply_memory_preset';
  const isSwitchingProfile = pendingAction === 'switch_profile';

  return (
    <>
      <header className="glass-surface topbar">
        <div className="topbar-pills">
          <button
            type="button"
            className="glass-pill tabular workstation-pill"
            onClick={() => onNavigate('settings')}
            title={hardware}
          >
            <span className={`dot ${vmRunning ? 'ok' : 'warn'}`} />
            <span className="workstation-spec">{translateVmState(snapshot.vm.state)} · {snapshot.vm.cpu_count}C ·</span>
            <span>{shortRamLabel(snapshot.vm)}</span>
            <span className={gpu.state === 'conflict' ? 'workstation-warning' : 'workstation-name'}>
              · {shortGpuLabel(gpu, ' ')}
            </span>
          </button>

          <button
            type="button"
            className="glass-pill mono"
            onClick={() => onNavigate('network')}
            title="查看出口链路与网络配置"
          >
            <span className={`dot ${netOk ? 'ok' : 'danger'}`} />
            <span>
              {snapshot.network.actual_country || '--'} · {exitAddress(snapshot.network.actual_exit_ip)}
            </span>
            {snapshot.network.exit_verified && <ShieldCheck size={14} color="var(--ok-dot)" />}
          </button>

          <button
            type="button"
            className={`glass-pill tabular${bridgeJobActive ? ' bridge-pill-live' : ''}`}
            onClick={() => onNavigate('bridge')}
            title={bridgeJobActive ? '点击跳转至 Claude 桥接实时任务跟踪台' : '查看 Claude 桥接与套餐额度'}
          >
            <span className={bridgeJobActive ? 'dot live-breathing' : `dot ${bridgeDotTone}`} />
            <span className="bridge-model">{(activeJob?.model || snapshot.bridge.default_model || 'opus').toUpperCase()}</span>
            <span style={{ color: 'var(--text-tertiary)' }}>·</span>
            <span>{bridgeJobActive
              ? `${activityLabel(activeJob)}${activeJob ? ' ' + bridgeElapsed : ''}`
              : bridgeStatusText}</span>
          </button>
        </div>

        <div className="topbar-actions">
          <button
            type="button"
            className="btn"
            onClick={onRefresh}
            disabled={isRefreshing || isSwitchingProfile || applying}
            aria-label="巡检网络"
            title="立即复测网络端口与落地出口 IP"
          >
            <RefreshCw size={14} className={isRefreshing ? 'spin' : undefined} />
            <span>{isRefreshing ? '巡检中' : '巡检'}</span>
          </button>

          <button
            ref={shutdownBtnRef}
            type="button"
            className={`btn ${vmRunning ? 'btn-danger' : 'btn-primary'} ${shutdownOpen ? 'btn-active-danger' : ''}`}
            onClick={() => {
              if (vmRunning) {
                onOpenShutdown();
              } else {
                onPowerToggle();
              }
            }}
            aria-label={vmRunning ? '安全关机' : '启动虚拟机'}
            aria-expanded={vmRunning ? shutdownOpen : undefined}
            aria-haspopup={vmRunning ? 'dialog' : undefined}
            disabled={isPowering || isSwitchingProfile || applying}
          >
            <Power size={14} className={isPowering ? 'spin' : undefined} />
            <span>{isPowering ? '处理中' : vmRunning ? '安全关机' : '启动虚拟机'}</span>
          </button>

          <button
            ref={appearanceBtnRef}
            type="button"
            className={`btn ${appearanceOpen ? 'btn-active-icon' : ''}`}
            onClick={onToggleAppearance}
            title="色彩风格与玻璃质感调节"
            aria-label="色彩风格与玻璃质感调节"
            aria-expanded={appearanceOpen}
            aria-haspopup="dialog"
            style={{ padding: '7px 9.5px' }}
          >
            <Palette size={15} />
          </button>

          <button
            type="button"
            className="btn"
            onClick={onToggleTheme}
            title={theme === 'dark' ? '切换浅色外观' : '切换深色外观'}
            aria-label="切换明暗主题"
            style={{ padding: '7px 9.5px' }}
          >
            {theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
          </button>
        </div>
      </header>

      <ConfirmPopover
        open={vmRunning && shutdownOpen}
        anchorRef={shutdownBtnRef}
        onClose={onCloseShutdown}
        onConfirm={onPowerToggle}
        title="安全关闭虚拟机？"
        description="将断开远程桌面画面并通知客机正常关机；未保存的工作请先在客机内保存。"
        confirmLabel="确认关机"
        cancelLabel="取消"
        tone="danger"
        align="end"
        width={284}
        disabled={isPowering || isSwitchingProfile || applying}
      />

      <GlassPopover
        open={appearanceOpen}
        anchorRef={appearanceBtnRef}
        onClose={onCloseAppearance}
        align="end"
        width={352}
        offset={12}
        ariaLabel="色彩风格与玻璃质感调节"
        className="appearance-popover-panel"
      >
        <div className="card-head" style={{ gap: 8 }}>
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 7, fontWeight: 660, fontSize: 13.5 }}>
            <Palette size={15} color="var(--accent)" />
            <span>外观与玻璃调节</span>
          </div>
          <button
            type="button"
            className="icon-btn"
            onClick={onCloseAppearance}
            aria-label="关闭外观调节"
            title="关闭 (Esc)"
          >
            <X size={14} />
          </button>
        </div>

        <AppearanceControls
          value={appearance}
          onChange={onChangeAppearance}
          compact
          showThemeSwitch
          themeLayoutId="popover-theme-seg"
        />

        <div className="card-sub" style={{ fontSize: 11 }}>
          自动保存在本机，实时作用于全部页面。
        </div>
      </GlassPopover>
    </>
  );
}
