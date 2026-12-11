import { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, MotionConfig, motion } from 'motion/react';
import { NativePopoverContext } from './components/GlassPopover';
import { GlassSidebar } from './components/GlassSidebar';
import { GlassToast, type ToastNotice } from './components/GlassToast';
import { TopStatusBar } from './components/TopStatusBar';
import { bridgeClient, SNAPSHOT_SECTIONS, snapshotCursor, type SnapshotResponse } from './services/bridge';
import type {
  AppearanceSettings,
  CatalogAction,
  IsolationAudit,
  ProfileCatalog,
  EditableConfig,
  NavTab,
  PlanSettingsPayload,
  ToastTone,
  RevisionedSnapshot,
} from './types/api';
import {
  applyAppearanceToDom,
  loadInitialAppearance,
  saveAppearance,
} from './utils/appearance';
import { attachGlassPointerHighlight, SPRING_SURFACE } from './utils/springs';
import { BridgeView } from './views/BridgeView';
import { DesktopView, hideNativeDesktop } from './views/DesktopView';
import { NetworkView } from './views/NetworkView';
import { SettingsView } from './views/SettingsView';

const TOAST_DURATION_MS = 3400;

interface AuditRequest {
  profileId: string;
  revision: number;
  epoch: string;
  generation: number;
}

export function App() {
  const [activeTab, setActiveTab] = useState<NavTab>('desktop');
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [desktopFullscreen, setDesktopFullscreen] = useState(false);
  const [fullscreenTransitioning, setFullscreenTransitioning] = useState(false);
  const [appearance, setAppearance] = useState<AppearanceSettings>(loadInitialAppearance);
  const [appearanceOpen, setAppearanceOpen] = useState(false);
  const [shutdownOpen, setShutdownOpen] = useState(false);
  const [snapshotRecord, setSnapshotRecord] = useState<SnapshotResponse<RevisionedSnapshot> | null>(null);
  const snapshot = snapshotRecord?.data ?? null;
  const transport = snapshotRecord?.transport ?? 'mock';
  const [catalog, setCatalog] = useState<ProfileCatalog | null>(null);
  const [nativeOverlayOpen, setNativeOverlayOpen] = useState(false);
  const nativeOverlayHolds = useRef(new Set<symbol>());
  const [config, setConfig] = useState<EditableConfig | null>(null);
  const [now, setNow] = useState(Date.now);
  const [nativeVisible, setNativeVisible] = useState(true);
  const [pendingAction, setPendingAction] = useState<string | null>(null);
  const [audit, setAudit] = useState<{
    request: AuditRequest;
    pending: boolean;
    result?: IsolationAudit;
    message?: string;
  } | null>(null);
  const auditRequestRef = useRef<AuditRequest | null>(null);
  const [notice, setNotice] = useState<ToastNotice | null>(null);

  const committedRef = useRef<SnapshotResponse<RevisionedSnapshot> | null>(null);
  const refreshQueueRef = useRef<{ active: Promise<void> | null; pending: Promise<void> | null }>({
    active: null, pending: null,
  });
  const configRequestRef = useRef(0);
  const catalogRequestRef = useRef(0);
  const mountedRef = useRef(false);
  const nativeVisibleRef = useRef(true);
  const toastTimerRef = useRef<number | null>(null);
  const toastSeqRef = useRef(0);
  const toastRemainingRef = useRef(TOAST_DURATION_MS);
  const toastStartRef = useRef(0);
  const fullscreenTransitioningRef = useRef(false);
  const pendingFullscreenExitRef = useRef(false);
  const activeTabRef = useRef<NavTab>('desktop');
  activeTabRef.current = activeTab;

  useEffect(() => {
    applyAppearanceToDom(appearance);
    saveAppearance(appearance);
  }, [appearance]);

  useEffect(() => {
    return attachGlassPointerHighlight();
  }, []);

  const closeAppearance = useCallback(() => setAppearanceOpen(false), []);
  const closeShutdown = useCallback(() => setShutdownOpen(false), []);

  const clearToastTimer = useCallback(() => {
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
  }, []);

  const dismissNotice = useCallback(() => {
    clearToastTimer();
    setNotice(null);
  }, [clearToastTimer]);

  const scheduleToastDismiss = useCallback(
    (delayMs: number) => {
      clearToastTimer();
      toastRemainingRef.current = Math.max(600, delayMs);
      toastStartRef.current = Date.now();
      toastTimerRef.current = window.setTimeout(() => {
        toastTimerRef.current = null;
        setNotice(null);
      }, toastRemainingRef.current);
    },
    [clearToastTimer]
  );

  const pauseNotice = useCallback(() => {
    if (toastTimerRef.current === null) return;
    const elapsed = Date.now() - toastStartRef.current;
    toastRemainingRef.current = Math.max(800, toastRemainingRef.current - elapsed);
    clearToastTimer();
  }, [clearToastTimer]);

  const resumeNotice = useCallback(() => {
    if (!notice || toastTimerRef.current !== null) return;
    scheduleToastDismiss(toastRemainingRef.current);
  }, [notice, scheduleToastDismiss]);

  const showNotice = useCallback(
    (text: string, tone: ToastTone = 'info') => {
      toastSeqRef.current += 1;
      setNotice({ id: toastSeqRef.current, text, tone });
      scheduleToastDismiss(tone === 'danger' ? 4600 : TOAST_DURATION_MS);
    },
    [scheduleToastDismiss]
  );

  useEffect(() => {
    return () => clearToastTimer();
  }, [clearToastTimer]);

  const acquireNativePopover = useCallback(() => {
    const binding = committedRef.current;
    if (!binding || binding.transport !== 'pywebview' || binding.data.mode !== 'live'
      || (activeTabRef.current !== 'desktop' && binding.data.vm.rdp_state === 'disconnected')) {
      return { ready: Promise.resolve(true), release: () => {} };
    }
    const token = Symbol();
    let released = false;
    const epoch = binding.data.snapshot_epoch;
    nativeOverlayHolds.current.add(token);
    setNativeOverlayOpen(true);
    return {
      ready: hideNativeDesktop(epoch, true).then((result) => (
        !released && result.hidden_ack === true && committedRef.current?.data.snapshot_epoch === epoch
      )).catch((error: unknown) => {
        if (!released && committedRef.current?.data.snapshot_epoch === epoch) {
          showNotice(error instanceof Error ? error.message : '远程桌面未确认隐藏', 'danger');
        }
        return false;
      }),
      release: () => {
        released = true;
        if (nativeOverlayHolds.current.delete(token) && nativeOverlayHolds.current.size === 0) {
          setNativeOverlayOpen(false);
        }
      },
    };
  }, [showNotice]);

  const refreshCatalog = useCallback(async () => {
    const binding = committedRef.current;
    const request = ++catalogRequestRef.current;
    if (!binding) return;
    try {
      const next = await bridgeClient.getProfileCatalog();
      if (request === catalogRequestRef.current && mountedRef.current
        && binding.generation === bridgeClient.getTransportGeneration()
        && binding.data.snapshot_epoch === committedRef.current?.data.snapshot_epoch) {
        setCatalog(next);
      }
    } catch (err) {
      if (request === catalogRequestRef.current && mountedRef.current) {
        showNotice(err instanceof Error ? err.message : '读取工作区失败', 'danger');
      }
    }
  }, [showNotice]);

  const refreshConfig = useCallback(async () => {
    const binding = committedRef.current;
    if (!binding) return;
    const request = ++configRequestRef.current;
    try {
      const cfg = await bridgeClient.getConfig();
      const current = committedRef.current;
      if (mountedRef.current && request === configRequestRef.current
        && binding.generation === bridgeClient.getTransportGeneration()
        && current !== null && binding.generation === current.generation
        && binding.data.snapshot_epoch === current.data.snapshot_epoch) {
        setConfig(cfg);
      }
    } catch {
      // Keep the latest config for this binding.
    }
  }, []);

  const refreshPass = useCallback(async () => {
    const previous = committedRef.current;
    try {
      const response = previous
        ? await bridgeClient.getSnapshotDelta(snapshotCursor(previous.data), previous.generation)
        : await bridgeClient.getSnapshot().then(({ data, ...binding }) => ({
          ...binding, data: { full: true as const, snapshot: data },
        }));
      const { generation, transport, data } = response;
      if (!mountedRef.current || generation !== bridgeClient.getTransportGeneration()) return;

      const stamp = data.full ? data.snapshot : data;
      const sameBinding = previous !== null && previous.generation === generation
        && previous.data.snapshot_epoch === stamp.snapshot_epoch;
      if (sameBinding && (stamp.snapshot_rev < previous.data.snapshot_rev
        || SNAPSHOT_SECTIONS.some((key) => stamp.revisions[key] < previous.data.revisions[key]))) return;

      let next: RevisionedSnapshot;
      if (data.full) {
        next = data.snapshot;
      } else {
        if (!sameBinding || data.snapshot_rev === previous.data.snapshot_rev) return;
        next = { ...previous.data, ...data.changed, ...snapshotCursor(data) };
      }
      const commit = { generation, transport, data: next };
      committedRef.current = commit;
      setSnapshotRecord(commit);
      if (!sameBinding) {
        setConfig(null);
        setCatalog(null);
        auditRequestRef.current = null;
        setAudit(null);
        setDesktopFullscreen(false);
        setFullscreenTransitioning(false);
        fullscreenTransitioningRef.current = false;
        pendingFullscreenExitRef.current = false;
        setPendingAction(null);
        setAppearanceOpen(false);
        setShutdownOpen(false);
        nativeOverlayHolds.current.clear();
        setNativeOverlayOpen(false);
        void refreshConfig();
        void refreshCatalog();
      }
    } catch (err) {
      if (mountedRef.current) showNotice(err instanceof Error ? err.message : '读取状态失败', 'danger');
    }
  }, [refreshCatalog, refreshConfig, showNotice]);

  const refresh = useCallback((): Promise<void> => {
    const queue = refreshQueueRef.current;
    const start = () => {
      const pass = refreshPass().finally(() => { queue.active = null; });
      queue.active = pass;
      return pass;
    };

    if (queue.pending) return queue.pending;
    if (!queue.active) return start();
    queue.pending = queue.active.then(() => {
      queue.pending = null;
      return start();
    });
    return queue.pending;
  }, [refreshPass]);

  useEffect(() => {
    mountedRef.current = true;
    if (!committedRef.current && !refreshQueueRef.current.active) void refresh();

    let transportGeneration = bridgeClient.getTransportGeneration();
    const onPywebviewReady = () => {
      const generation = bridgeClient.getTransportGeneration();
      if (generation !== (committedRef.current?.generation ?? transportGeneration)) void refresh();
      transportGeneration = generation;
    };
    const onNativeMessage = ({ data }: MessageEvent) => {
      if (data?.type === 'studio-fullscreen' && data.fullscreen === false) {
        setDesktopFullscreen(false);
        if (fullscreenTransitioningRef.current) pendingFullscreenExitRef.current = true;
        return;
      }
      if (data?.type !== 'studio-visibility' || typeof data.visible !== 'boolean') return;
      nativeVisibleRef.current = data.visible;
      setNativeVisible(data.visible);
      if (data.visible) {
        setNow(Date.now());
        void refresh();
      }
    };
    const onDocumentVisibility = () => {
      if (!document.hidden && nativeVisibleRef.current) {
        setNow(Date.now());
        void refresh();
      }
    };
    const webview = window.chrome?.webview;
    window.addEventListener('pywebviewready', onPywebviewReady);
    webview?.addEventListener('message', onNativeMessage as EventListener);
    document.addEventListener('visibilitychange', onDocumentVisibility);

    const poll = window.setInterval(() => {
      if (!document.hidden && nativeVisibleRef.current && (committedRef.current || !refreshQueueRef.current.active)) {
        void refresh();
      }
    }, 5000);
    const tick = window.setInterval(() => {
      if (!document.hidden && nativeVisibleRef.current) setNow(Date.now());
    }, 1000);

    return () => {
      mountedRef.current = false;
      window.removeEventListener('pywebviewready', onPywebviewReady);
      webview?.removeEventListener('message', onNativeMessage as EventListener);
      document.removeEventListener('visibilitychange', onDocumentVisibility);
      window.clearInterval(poll);
      window.clearInterval(tick);
    };
  }, [refresh]);

  const runAction = useCallback(
    async (
      actionKey: string,
      methodName: string,
      payload?: Record<string, unknown>,
      okMessage?: string
    ) => {
      const epoch = committedRef.current?.data.snapshot_epoch;
      setPendingAction(actionKey);
      try {
        const res = await bridgeClient.callAction(methodName, payload);
        if (epoch !== committedRef.current?.data.snapshot_epoch) return;
        if (!res.ok) {
          showNotice(res.error?.message || `操作失败：${methodName}`, 'danger');
        } else if (okMessage) {
          showNotice(okMessage, 'ok');
        }
        await refresh();
        if (res.ok && methodName === 'vm_toggle_clipboard') await refreshConfig();
      } finally {
        if (epoch === committedRef.current?.data.snapshot_epoch) setPendingAction(null);
      }
    },
    [refresh, refreshConfig, showNotice]
  );

  const handleSaveConfig = useCallback(
    async (patch: Partial<EditableConfig>, message: string, epoch: string) => {
      if (epoch !== committedRef.current?.data.snapshot_epoch) return false;
      setPendingAction('save_config');
      try {
        const res = await bridgeClient.saveConfig(patch, epoch);
        if (!res.ok) {
          showNotice(res.error?.message || '保存配置失败', 'danger');
          if (res.error?.code === 'PROFILE_CHANGED') await refresh();
          return false;
        }
        if (catalog?.schema_version === '1.1') {
          auditRequestRef.current = null;
          setAudit(null);
        }
        await refresh();
        await refreshConfig();
        await refreshCatalog();
        showNotice(message, 'ok');
        return true;
      } finally {
        if (epoch === committedRef.current?.data.snapshot_epoch) setPendingAction(null);
      }
    },
    [catalog?.schema_version, refresh, refreshCatalog, refreshConfig, showNotice]
  );

  const handleCatalogAction = useCallback(async (
    action: CatalogAction, payload: Record<string, unknown>, revision: number,
  ) => {
    const epoch = committedRef.current?.data.snapshot_epoch;
    setPendingAction(action);
    try {
      const result = await bridgeClient.callAction(action, { ...payload, catalog_revision: revision });
      await refresh();
      await refreshCatalog();
      if (!result.ok) {
        showNotice(result.error?.message || '更新工作区失败', 'danger');
        return false;
      }
      await refreshConfig();
      return true;
    } finally {
      if (epoch === committedRef.current?.data.snapshot_epoch) setPendingAction(null);
    }
  }, [refresh, refreshCatalog, refreshConfig, showNotice]);

  const handleRunAudit = async (profileId: string, revision: number) => {
    const binding = committedRef.current;
    if (!binding || auditRequestRef.current) return;
    const request = { profileId, revision, epoch: binding.data.snapshot_epoch, generation: binding.generation };
    auditRequestRef.current = request;
    setAudit({ request, pending: true });
    const response = await bridgeClient.runAudit(profileId, revision);
    if (auditRequestRef.current !== request) return;
    auditRequestRef.current = null;
    if (!mountedRef.current || request.generation !== bridgeClient.getTransportGeneration()
      || committedRef.current?.data.snapshot_epoch !== request.epoch) return;
    if (response.error?.code === 'PROFILE_CHANGED') void refreshCatalog();
    setAudit({
      request,
      pending: false,
      result: response.data ?? undefined,
      message: response.ok ? undefined : response.error?.message ?? '隔离审计失败',
    });
  };

  const handleCancelAudit = async () => {
    const request = auditRequestRef.current;
    if (!request) return;
    const response = await bridgeClient.cancelAudit();
    if (auditRequestRef.current !== request || !mountedRef.current) return;
    if (!response.ok) showNotice(response.error?.message ?? '取消审计失败', 'danger');
  };

  const handleUpdatePlanSettings = useCallback(
    async (payload: PlanSettingsPayload) => {
      const epoch = committedRef.current?.data.snapshot_epoch;
      setPendingAction('bridge_update_plan_settings');
      try {
        const res = await bridgeClient.updatePlanSettings(payload);
        if (epoch !== committedRef.current?.data.snapshot_epoch) return;
        if (!res.ok) {
          showNotice(res.error?.message || '更新桥接设置失败', 'danger');
          if (res.error?.code === 'CONFIG_CONFLICT') await refresh();
          return;
        }
        await refresh();
        await refreshConfig();
        showNotice(
          'default_effort' in payload
            ? `已更新默认思考强度为 ${payload.default_effort}`
            : payload.has_five_hour_limit
            ? `已切换套餐规则：${payload.plan_label}`
            : `已更新：${payload.plan_label}（无 5 小时限制）`,
          'ok'
        );
      } finally {
        if (epoch === committedRef.current?.data.snapshot_epoch) setPendingAction(null);
      }
    },
    [refresh, refreshConfig, showNotice]
  );

  const handleCopyText = useCallback(
    (text: string, label: string) => {
      if (navigator.clipboard?.writeText) {
        void navigator.clipboard
          .writeText(text)
          .then(() => showNotice(`已复制${label}`, 'ok'))
          .catch(() => showNotice('复制失败，请手动选中复制', 'warn'));
      } else {
        showNotice('当前环境不支持自动剪贴板，请手动复制', 'warn');
      }
    },
    [showNotice]
  );

  const handleSetFullscreen = useCallback(
    async (next: boolean) => {
      const epoch = committedRef.current?.data.snapshot_epoch;
      if (!epoch) return;
      if (fullscreenTransitioningRef.current) {
        if (!next) pendingFullscreenExitRef.current = true;
        return;
      }
      if (next) {
        pendingFullscreenExitRef.current = false;
        setAppearanceOpen(false);
        setShutdownOpen(false);
      }
      // Pause intermediate RDP ResizeObserver pushes during the atomic Win32 frame swap
      // so the host swaps once and React commits the final layout in lockstep.
      fullscreenTransitioningRef.current = true;
      setFullscreenTransitioning(true);
      let applied = false;
      try {
        const res = await bridgeClient.setWindowFullscreen(next, appearance.theme === 'dark', epoch);
        if (epoch !== committedRef.current?.data.snapshot_epoch) return;
        if (!res.ok) {
          showNotice(res.error?.message || '切换全屏失败', 'danger');
          return;
        }
        applied = typeof res.data?.fullscreen === 'boolean' ? res.data.fullscreen : next;
        setDesktopFullscreen(applied);
      } finally {
        if (epoch === committedRef.current?.data.snapshot_epoch) {
          fullscreenTransitioningRef.current = false;
          setFullscreenTransitioning(false);
        }
        if (epoch === committedRef.current?.data.snapshot_epoch && applied && (pendingFullscreenExitRef.current || activeTabRef.current !== 'desktop')) {
          pendingFullscreenExitRef.current = false;
          void handleSetFullscreen(false);
        }
      }
    },
    [appearance.theme, showNotice]
  );

  const handleSelectTab = useCallback(
    (tab: NavTab) => {
      activeTabRef.current = tab;
      setActiveTab(tab);
      if (tab !== 'desktop') {
        if (fullscreenTransitioningRef.current) {
          pendingFullscreenExitRef.current = true;
        } else if (desktopFullscreen) {
          void handleSetFullscreen(false);
        }
      }
    },
    [desktopFullscreen, handleSetFullscreen]
  );

  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.repeat) return;
      if (ev.key === 'Escape' && desktopFullscreen && !appearanceOpen && !shutdownOpen) {
        ev.preventDefault();
        void handleSetFullscreen(false);
        return;
      }
      if (activeTab !== 'desktop') return;
      if (ev.key === 'F11') {
        ev.preventDefault();
        void handleSetFullscreen(!desktopFullscreen);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [activeTab, desktopFullscreen, appearanceOpen, shutdownOpen, handleSetFullscreen]);

  if (!snapshot) {
    return (
      <>
        <div className="ambient-canvas" aria-hidden="true">
          <div className="ambient-orb orb-1" />
          <div className="ambient-orb orb-2" />
          <div className="ambient-orb orb-3" />
          <div className="ambient-orb orb-4" />
        </div>
        <div style={{ position: 'relative', zIndex: 1, height: '100%', display: 'grid', placeItems: 'center', color: 'var(--text-secondary)' }}>
          正在加载 ClaudeVM Studio…
        </div>
      </>
    );
  }

  const liveRdpAttached =
    activeTab === 'desktop' &&
    snapshot.vm.rdp_state === 'connected' &&
    transport === 'pywebview' &&
    snapshot.mode === 'live';

  const isDesktopFullscreen = desktopFullscreen && activeTab === 'desktop';
  const sidebarOffsetPx = isDesktopFullscreen ? 0 : sidebarCollapsed ? 92 : 258;

  return (
    <MotionConfig reducedMotion="user">
      <NativePopoverContext.Provider value={acquireNativePopover}>
      <div className="ambient-canvas" aria-hidden="true">
        <div className="ambient-orb orb-1" />
        <div className="ambient-orb orb-2" />
        <div className="ambient-orb orb-3" />
        <div className="ambient-orb orb-4" />
      </div>

      <div
        className={`studio-shell ${sidebarCollapsed ? 'sidebar-collapsed' : ''} ${
          isDesktopFullscreen ? 'is-fullscreen' : ''
        }`}
      >
        {!isDesktopFullscreen && (
          <GlassSidebar
            activeTab={activeTab}
            collapsed={sidebarCollapsed}
            onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
            onSelectTab={handleSelectTab}
            snapshot={snapshot}
            transport={transport}
            catalog={catalog}
            switching={pendingAction !== null}
            onSwitch={(id) => {
              if (catalog) void handleCatalogAction('switch_profile', { profile_id: id }, catalog.catalog_revision);
            }}
          />
        )}

        <main className="studio-main">
          {!isDesktopFullscreen && (
            <TopStatusBar
              snapshot={snapshot}
              now={now}
              appearance={appearance}
              appearanceOpen={appearanceOpen}
              shutdownOpen={shutdownOpen}
              pendingAction={pendingAction}
              onNavigate={handleSelectTab}
              onToggleTheme={() =>
                setAppearance((prev) => ({
                  ...prev,
                  theme: prev.theme === 'dark' ? 'light' : 'dark',
                }))
              }
              onToggleAppearance={() => {
                setShutdownOpen(false);
                setAppearanceOpen((v) => !v);
              }}
              onCloseAppearance={closeAppearance}
              onOpenShutdown={() => {
                setAppearanceOpen(false);
                setShutdownOpen((v) => !v);
              }}
              onCloseShutdown={closeShutdown}
              onChangeAppearance={setAppearance}
              onRefresh={() => void runAction('network_verify', 'network_verify', {}, '已完成状态与出口核验')}
              onPowerToggle={() =>
                void runAction(
                  'vm_power',
                  'vm_power',
                  { action: snapshot.vm.state === 'Running' ? 'stop' : 'start' },
                  snapshot.vm.state === 'Running' ? '已发送安全关机指令' : '虚拟机已启动'
                )
              }
            />
          )}

          <div className="view-host">
            <AnimatePresence mode="wait" initial={false}>
              <motion.div
                key={activeTab}
                className="view-frame"
                initial={activeTab === 'desktop' ? { opacity: 0 } : { opacity: 0, y: 7, scale: 0.996 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={
                  activeTab === 'desktop'
                    ? { opacity: 0, transition: { duration: 0.08 } }
                    : { opacity: 0, y: -4, scale: 0.998, transition: { duration: 0.11, ease: [0.32, 0.72, 0, 1] } }
                }
                transition={activeTab === 'desktop' ? { duration: 0.14 } : SPRING_SURFACE}
              >
                {activeTab === 'desktop' && (
                  <DesktopView
                    snapshot={snapshot}
                    now={now}
                    nativeVisible={nativeVisible}
                    transport={transport}
                    pendingAction={pendingAction}
                    snapshotEpoch={snapshot.snapshot_epoch}
                    overlayOpen={nativeOverlayOpen}
                    nativeOverlayHolds={nativeOverlayHolds}
                    fullscreen={isDesktopFullscreen}
                    fullscreenTransitioning={fullscreenTransitioning}
                    onToggleFullscreen={(next) => void handleSetFullscreen(next)}
                    onConnect={() => void runAction('vm_connect', 'vm_connect', {}, '已建立远程桌面连接')}
                    onDisconnect={() => void runAction('vm_disconnect', 'vm_disconnect', {}, '已断开画面，虚拟机保持后台运行')}
                  />
                )}

                {activeTab === 'network' && (
                  <NetworkView
                    key={snapshot.snapshot_epoch}
                    snapshotEpoch={snapshot.snapshot_epoch}
                    catalog={catalog}
                    snapshot={snapshot}
                    config={config}
                    pendingAction={pendingAction}
                    onVerifyNetwork={() => void runAction('network_verify', 'network_verify', {}, '出口核验已更新')}
                    onRestartGateway={() => void runAction('network_restart_gateway', 'network_restart_gateway', {}, '已重启网关服务')}
                    onServiceAction={(id, action) =>
                      void runAction(
                        `service:${id}:${action}`,
                        'service_action',
                        { id, action },
                        action === 'inspect' ? '伴随服务巡检完成' : action === 'start' ? '伴随服务已启动' : '伴随服务已停止'
                      )
                    }
                    onSaveConfig={handleSaveConfig}
                    onImportError={(message) => showNotice(message, 'danger')}
                    onCopyText={handleCopyText}
                  />
                )}

                {activeTab === 'bridge' && (
                  <BridgeView
                    key={snapshot.snapshot_epoch}
                    snapshot={snapshot}
                    now={now}
                    pendingAction={pendingAction}
                    onResetBreaker={() => void runAction('bridge_reset_breaker', 'bridge_reset_breaker', {}, '熔断器已复位')}
                    onResetSession={(slug) =>
                      void runAction(
                        `session:${slug}`,
                        'bridge_reset_session',
                        { slug },
                        slug === '*' ? '已清空全部会话' : `已重置会话：${slug}`
                      )
                    }
                    onRestartDaemon={() => void runAction('bridge_restart_daemon', 'bridge_restart_daemon', {}, '桥接守护进程已重启')}
                    onRefreshQuota={() => void runAction('bridge_refresh_quota', 'bridge_refresh_quota', {}, '已刷新本地额度缓存')}
                    onUpdatePlanSettings={(p) => void handleUpdatePlanSettings(p)}
                    onCopyText={handleCopyText}
                  />
                )}

                {activeTab === 'settings' && (
                  <SettingsView
                    auditPending={audit?.pending ?? false}
                    auditProfileId={audit?.request.profileId}
                    auditResult={audit?.request.revision === catalog?.catalog_revision ? audit?.result : undefined}
                    auditMessage={audit?.request.revision === catalog?.catalog_revision ? audit?.message : undefined}
                    onRunAudit={handleRunAudit}
                    onCancelAudit={handleCancelAudit}
                    key={snapshot.snapshot_epoch}
                    snapshot={snapshot}
                    catalog={catalog}
                    onCatalogAction={handleCatalogAction}
                    appearance={appearance}
                    transport={transport}
                    pendingAction={pendingAction}
                    onChangeAppearance={setAppearance}
                    onApplyMemoryPreset={(preset_id) =>
                      void runAction(
                        'vm_apply_memory_preset',
                        'vm_apply_memory_preset',
                        { preset_id, allow_restart: true },
                        `已应用动态内存档位：${preset_id}`
                      )
                    }
                    onToggleClipboard={(enabled) =>
                      void runAction(
                        'vm_toggle_clipboard',
                        'vm_toggle_clipboard',
                        { enabled },
                        enabled ? '已开启 RDP 剪贴板互通' : '已关闭 RDP 剪贴板'
                      )
                    }
                  />
                )}
              </motion.div>
            </AnimatePresence>
          </div>
        </main>
      </div>

      <GlassToast
        notice={notice}
        avoidRdpStage={liveRdpAttached}
        topPx={isDesktopFullscreen ? 4 : undefined}
        compact={isDesktopFullscreen}
        sidebarOffsetPx={sidebarOffsetPx}
        onDismiss={dismissNotice}
        onPause={pauseNotice}
        onResume={resumeNotice}
      />
      </NativePopoverContext.Provider>
    </MotionConfig>
  );
}

export default App;
