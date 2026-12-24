import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import {
  ClipboardCheck,
  ClipboardX,
  Clock,
  Loader2,
  Maximize2,
  Minimize2,
  Monitor,
  Plug,
  PlugZap,
  Shield,
  ShieldCheck,
} from 'lucide-react';
import { motion } from 'motion/react';
import { bridgeClient, elapsedSeconds } from '../services/bridge';
import type { CockpitSnapshot, TransportKind } from '../types/api';
import { formatUptime, translateRdpStatus } from '../utils/configAi';
import { SPRING_CONTROL } from '../utils/springs';
import { exitAddress, gb, gpuPartition } from '../utils/compute';

interface DesktopViewProps {
  snapshot: CockpitSnapshot;
  now: number;
  nativeVisible: boolean;
  transport: TransportKind;
  pendingAction: string | null;
  overlayOpen?: boolean;
  nativeOverlayHolds: RefObject<Set<symbol>>;
  snapshotEpoch: string;
  fullscreen?: boolean;
  fullscreenTransitioning?: boolean;
  onToggleFullscreen: (next: boolean) => void;
  onConnect: () => void;
  onDisconnect: () => void;
}

const round2 = (n: number) => Math.round(n * 100) / 100;
const RDP_LAYOUT_EPOCH = Math.max(1, Math.floor(Date.now()));
let nextRdpLayoutSeq = 0;
let activeDesktopMountId = 0;

export function hideNativeDesktop(snapshotEpoch: string, requireAck = false) {
  return bridgeClient.updateRdpLayout({
    visible: false,
    hidden: true,
    x: 0,
    y: 0,
    width: 0,
    height: 0,
    viewport_width: window.innerWidth,
    viewport_height: window.innerHeight,
    corner_radius: 0,
    epoch: RDP_LAYOUT_EPOCH,
    seq: ++nextRdpLayoutSeq,
    expected_snapshot_epoch: snapshotEpoch,
    require_hidden_ack: requireAck,
  });
}

export function DesktopView({
  snapshot,
  now,
  nativeVisible,
  transport,
  pendingAction,
  overlayOpen = false,
  nativeOverlayHolds,
  snapshotEpoch,
  fullscreen = false,
  fullscreenTransitioning = false,
  onToggleFullscreen,
  onConnect,
  onDisconnect,
}: DesktopViewProps) {
  const stageRef = useRef<HTMLDivElement | null>(null);
  const inFlightRef = useRef(0);
  const lastPushedSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const transitioningRef = useRef(fullscreenTransitioning);
  transitioningRef.current = fullscreenTransitioning;

  const [liveResolution, setLiveResolution] = useState<string>('');
  const connected = snapshot.vm.rdp_state === 'connected';
  const gpu = gpuPartition(snapshot.vm);
  const vmRunning = snapshot.vm.state === 'Running';
  const netOk = snapshot.network.gateway_state === 'online' && snapshot.network.exit_verified;
  const isConnecting = pendingAction === 'vm_connect';
  const isDisconnecting = pendingAction === 'vm_disconnect';
  const isSwitchingProfile = pendingAction === 'switch_profile';

  useEffect(() => {
    if (!connected) setLiveResolution('');
  }, [connected]);

  // Hide the native WinForms RDP HWND only when DesktopView actually unmounts (e.g. tab switch),
  // never between fullscreen/transition effect re-runs. Use module-level monotonic seq/epoch so
  // remounting DesktopView on tab switch never resets seq behind the backend's high-water mark.
  useLayoutEffect(() => {
    const myMountId = (activeDesktopMountId += 1);
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (activeDesktopMountId !== myMountId) return;
      void hideNativeDesktop(snapshotEpoch).catch(() => {});
    };
  }, [snapshotEpoch]);

  useLayoutEffect(() => {
    const el = stageRef.current;
    if (!el) return;
    let disposed = false;

    const pushLayout = (visible: boolean, force = false) => {
      if ((disposed || !mountedRef.current) && visible) return;
      if (visible && transitioningRef.current) return;
      if (inFlightRef.current > 0 && !force) return;
      const rect = el.getBoundingClientRect();
      // Inset by 1px in windowed mode so .rdp-stage's Liquid Glass hairline rim cleanly frames the video.
      const inset = fullscreen ? 0 : 1;
      const width = Math.max(0, rect.width - inset * 2);
      const height = Math.max(0, rect.height - inset * 2);
      const shouldShow = visible && nativeVisible && mountedRef.current && connected && !overlayOpen
        && nativeOverlayHolds.current.size === 0 && !document.hidden;
      const seq = (nextRdpLayoutSeq += 1);
      lastPushedSeqRef.current = seq;
      inFlightRef.current += 1;
      void bridgeClient
        .updateRdpLayout({
          visible: shouldShow,
          hidden: !shouldShow,
          x: round2(rect.left + inset),
          y: round2(rect.top + inset),
          width: round2(width),
          height: round2(height),
          viewport_width: window.innerWidth,
          viewport_height: window.innerHeight,
          corner_radius: fullscreen ? 0 : 21,
          epoch: RDP_LAYOUT_EPOCH,
          expected_snapshot_epoch: snapshotEpoch,
          seq,
        })
        .then((res) => {
          if (!disposed && mountedRef.current && seq === lastPushedSeqRef.current && shouldShow && res?.resolution) {
            setLiveResolution(res.resolution);
          }
        })
        .catch(() => {})
        .finally(() => {
          inFlightRef.current = Math.max(0, inFlightRef.current - 1);
        });
    };

    if (!fullscreenTransitioning) {
      pushLayout(true, true);
    }

    // Re-sample after the browser finishes flex layout so fullscreen & mount bounds settle identically.
    let raf2 = 0;
    const raf1 = window.requestAnimationFrame(() => {
      if (!transitioningRef.current) pushLayout(true);
      raf2 = window.requestAnimationFrame(() => {
        if (!transitioningRef.current) pushLayout(true, true);
      });
    });

    const observer = new ResizeObserver(() => {
      if (!transitioningRef.current) pushLayout(true);
    });
    observer.observe(el);
    const onResize = () => {
      if (!transitioningRef.current) pushLayout(true);
    };
    const onVisibility = () => pushLayout(!document.hidden, true);
    const shell = el.closest('.studio-shell');
    const onTransitionEnd = (ev: Event) => {
      if ((ev as TransitionEvent).propertyName === 'grid-template-columns' && !transitioningRef.current) {
        pushLayout(true, true);
      }
    };

    window.addEventListener('resize', onResize);
    window.addEventListener('focus', onResize);
    document.addEventListener('visibilitychange', onVisibility);
    shell?.addEventListener('transitionend', onTransitionEnd);

    // Light settle loop while live-attached so debounced RDP DISP resize always lands.
    const settleTimer =
      connected && !overlayOpen && nativeVisible
        ? window.setInterval(() => {
            if (!document.hidden && !transitioningRef.current) pushLayout(true);
          }, 450)
        : null;

    return () => {
      disposed = true;
      window.cancelAnimationFrame(raf1);
      window.cancelAnimationFrame(raf2);
      if (settleTimer !== null) window.clearInterval(settleTimer);
      observer.disconnect();
      window.removeEventListener('resize', onResize);
      window.removeEventListener('focus', onResize);
      document.removeEventListener('visibilitychange', onVisibility);
      shell?.removeEventListener('transitionend', onTransitionEnd);
    };
  }, [connected, overlayOpen, fullscreen, fullscreenTransitioning, nativeVisible, nativeOverlayHolds, snapshotEpoch]);

  const statusText = translateRdpStatus(snapshot.vm.rdp_state);
  const liveRdpAttached = connected && transport === 'pywebview' && snapshot.mode === 'live';
  const displayResolution = (connected && liveResolution) || snapshot.vm.rdp_resolution || '自适应';

  return (
    <div className={`desktop-wrap ${fullscreen ? 'is-fullscreen' : ''}`}>
      {fullscreen && (
        <header className="rdp-fullscreen-bar" aria-label="虚拟机全屏控制条">
          <motion.div
            className="rdp-fs-group"
            initial={{ opacity: 0, y: -5 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ ...SPRING_CONTROL, delay: transport === 'pywebview' ? 0.18 : 0 }}
          >
            <span className="rdp-fs-pill tabular">
              <span className={`dot ${connected ? 'ok' : vmRunning ? 'info' : 'warn'}`} />
              <strong>远程桌面</strong>
              <span style={{ color: 'var(--text-tertiary)' }}>·</span>
              <span>{vmRunning ? statusText : '已关机'}</span>
            </span>

            <span className="rdp-fs-pill mono">
              <span className={`dot ${netOk ? 'ok' : 'danger'}`} />
              <span>
                {snapshot.network.actual_country || '--'} · {exitAddress(snapshot.network.actual_exit_ip)}
              </span>
              {snapshot.network.exit_verified && <ShieldCheck size={12} color="var(--ok-dot)" />}
            </span>

            <span className="badge accent mono rdp-fs-badge">{displayResolution}</span>

            <span
              className={`badge rdp-fs-badge ${snapshot.vm.policies.clipboard_enabled ? 'ok' : 'warn'}`}
              title={snapshot.vm.policies.clipboard_enabled ? '宿主机与客机剪贴板已互通' : '剪贴板已关闭'}
            >
              {snapshot.vm.policies.clipboard_enabled ? <ClipboardCheck size={11} /> : <ClipboardX size={11} />}
              <span className="rdp-fs-hide-sm">剪贴板{snapshot.vm.policies.clipboard_enabled ? '互通' : '关闭'}</span>
            </span>
          </motion.div>

          <motion.div
            className="rdp-fs-group"
            initial={{ opacity: 0, y: -5 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ ...SPRING_CONTROL, delay: transport === 'pywebview' ? 0.18 : 0 }}
          >
            <span className="rdp-fs-hint">顶部控制条常驻 · 随时点击退出</span>
            {connected ? (
              <button
                type="button"
                className="btn btn-xs"
                onClick={onDisconnect}
                disabled={isDisconnecting || isSwitchingProfile || fullscreenTransitioning}
              >
                {isDisconnecting ? <Loader2 size={12} className="spin" /> : <Plug size={12} />}
                <span>断开画面</span>
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-xs btn-primary"
                onClick={onConnect}
                disabled={isConnecting || isSwitchingProfile || fullscreenTransitioning}
              >
                {isConnecting ? <Loader2 size={12} className="spin" /> : <PlugZap size={12} />}
                <span>{isConnecting ? '连接中…' : '连接桌面'}</span>
              </button>
            )}
            <button
              type="button"
              className="btn btn-xs btn-fullscreen-exit"
              onClick={() => onToggleFullscreen(false)}
              disabled={fullscreenTransitioning || isSwitchingProfile}
              title="退出全屏（还原窗口）"
            >
              <Minimize2 size={12} />
              <span>退出全屏</span>
            </button>
          </motion.div>
        </header>
      )}

      <div ref={stageRef} className={`rdp-stage ${fullscreen ? 'is-fullscreen' : ''}`}>
        {liveRdpAttached ? (
          <div className="rdp-placeholder" style={{ opacity: overlayOpen ? 0.88 : 0.45 }}>
            <Monitor size={34} />
            <div style={{ fontSize: 15, fontWeight: 620 }}>
              {overlayOpen ? '正在显示顶部浮层，关闭后自动恢复桌面画面' : '原生圆角 RDP 画面已附着于当前视口'}
            </div>
            {overlayOpen && (
              <div style={{ fontSize: 12.5, color: 'var(--text-secondary)', lineHeight: 1.55 }}>
                原生远程桌面句柄位于浏览器层上方，展开菜单时暂隐以避免遮挡控件，虚拟机仍在后台运行。
              </div>
            )}
          </div>
        ) : (
          <div className="rdp-placeholder">
            <div className="brand-orb" style={{ width: 64, height: 64, borderRadius: 20 }}>
              <Monitor size={30} />
            </div>
            <div style={{ fontSize: 19, fontWeight: 720, letterSpacing: '-0.02em' }}>
              {connected ? '画面已连接（试看）' : '远程桌面'}
            </div>
            <div style={{ fontSize: 13, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
              {connected
                ? transport === 'pywebview'
                  ? '当前为桌面假数据试看模式（未连接真实虚拟机）。接入本机虚拟机配置后，此处将直接呈现自适应分辨率的圆角内嵌桌面。'
                  : '当前为浏览器预览模式。在 Windows 桌面端接入真实虚拟机后，此处将直接呈现自适应分辨率的圆角内嵌桌面。'
                : vmRunning
                  ? '隔离虚拟机已在后台运行就绪。连接后可直接打开客机里的 Claude 客户端对话，剪贴板支持宿主机直接复制粘贴。'
                  : '虚拟机当前处于关机状态。点击下方按钮会自动拉起虚拟机并建立内嵌远程桌面连接。'}
            </div>
            <div style={{ display: 'flex', gap: 10, marginTop: 4, flexWrap: 'wrap', justifyContent: 'center' }}>
              {connected ? (
                <button type="button" className="btn" onClick={onDisconnect} disabled={isDisconnecting || isSwitchingProfile}>
                  {isDisconnecting ? <Loader2 size={15} className="spin" /> : <Plug size={15} />}
                  <span>断开画面（保持后台运行）</span>
                </button>
              ) : (
                <button type="button" className="btn btn-primary" onClick={onConnect} disabled={isConnecting || isSwitchingProfile}>
                  {isConnecting ? <Loader2 size={15} className="spin" /> : <PlugZap size={15} />}
                  <span>{isConnecting ? '正在连接…' : '连接远程桌面'}</span>
                </button>
              )}
              {fullscreen && (
                <button type="button" className="btn" onClick={() => onToggleFullscreen(false)} disabled={isSwitchingProfile}>
                  <Minimize2 size={14} />
                  <span>退出全屏</span>
                </button>
              )}
            </div>
          </div>
        )}
      </div>

      {!fullscreen && (
        <div className="glass-surface rdp-dockbar">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span className={`badge ${connected ? 'ok' : vmRunning ? 'info' : 'warn'}`}>
              <span className={`dot ${connected ? 'ok' : vmRunning ? 'info' : 'warn'}`} />
              {vmRunning ? statusText : '已关机'}
            </span>
            <span className="badge accent mono">{displayResolution}</span>
            {gpu.state === 'attached' && (
              <button type="button" className="badge badge-btn ok tabular" title="查看显卡直通设置"
                onClick={() => document.getElementById('settings-navigation')?.click()}>
                独显加速{gpu.vram_quota_mb ? ` · ${gb(gpu.vram_quota_mb)}G` : ''}
              </button>
            )}
            <span className="badge info tabular">
              <Clock size={12} /> 运行 {formatUptime(Math.floor(elapsedSeconds(snapshot.vm.uptime_started_at, snapshot.vm.uptime_sec, now)))}
            </span>
            <span className={`badge ${snapshot.vm.policies.clipboard_enabled ? 'ok' : 'warn'}`}>
              {snapshot.vm.policies.clipboard_enabled ? <ClipboardCheck size={13} /> : <ClipboardX size={13} />}
              剪贴板{snapshot.vm.policies.clipboard_enabled ? '已互通' : '已关闭'}
            </span>
            <span className="badge ok">
              <Shield size={13} />
              磁盘/时区/麦克风已隔离
            </span>
          </div>

          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="btn"
              onClick={() => onToggleFullscreen(true)}
              disabled={fullscreenTransitioning || isSwitchingProfile}
              title="进入虚拟机全屏模式（顶部保留退出条）"
            >
              <Maximize2 size={13} />
              <span>全屏</span>
            </button>
            {connected ? (
              <button type="button" className="btn" onClick={onDisconnect} disabled={isDisconnecting || isSwitchingProfile}>
                断开画面
              </button>
            ) : (
              <button type="button" className="btn btn-primary" onClick={onConnect} disabled={isConnecting || isSwitchingProfile}>
                {isConnecting ? '连接中…' : '连接 / 重连'}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
