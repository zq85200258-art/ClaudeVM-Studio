import { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, MotionConfig, motion } from 'motion/react';
import { NativePopoverContext } from './components/GlassPopover';
import { GlassSidebar } from './components/GlassSidebar';
import { GlassToast, type ToastNotice } from './components/GlassToast';
import { TopStatusBar } from './components/TopStatusBar';
import { bridgeClient, SNAPSHOT_SECTIONS, snapshotCursor, type SnapshotResponse } from './services/bridge';
import type {
  ApiEnvelope,
  AppearanceSettings,
  BridgeSnapshot,
  CatalogAction,
  IsolationAudit,
  ProfileCatalog,
  EditableConfig,
  NavTab,
  PlanSettingsPayload,
  ToastTone,
  RevisionedSnapshot,
  WorkspaceActivity,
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
import { WorkspaceView } from './views/WorkspaceView';

const TOAST_DURATION_MS = 3400;

interface AuditRequest {
  profileId: string;
  revision: number;
  epoch: string;
  generation: number;
  auditId: string;
}

function generateAuditId(): string {
  const randomUuid = globalThis.crypto?.randomUUID?.();
  if (typeof randomUuid === 'string' && /^[A-Za-z0-9_-]{8,64}$/.test(randomUuid)) {
    return randomUuid;
  }
  return `audit_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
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
    audit_id?: string;
    result?: IsolationAudit;
    message?: string;
  } | null>(null);
  const auditRequestRef = useRef<AuditRequest | null>(null);
  const activeAuditIdRef = useRef<string | null>(null);
  const nativeDesktopMayBeVisibleRef = useRef(false);
  const [notice, setNotice] = useState<ToastNotice | null>(null);
  const [workspaceActivity, setWorkspaceActivity] = useState<WorkspaceActivity>({ running: false, pending: 0 });
  const workspaceUnsupportedRef = useRef(false);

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

  // Live-sync appearance to the desktop backend so the native Liquid Glass tray
  // menu matches the Studio theme: theme / color style immediately, continuous
  // glass sliders lightly debounced to avoid IPC spam while dragging.
  const appearanceRef = useRef(appearance);
  appearanceRef.current = appearance;
  const syncedChromeRef = useRef<{ theme: AppearanceSettings['theme']; colorStyle: AppearanceSettings['colorStyle'] } | null>(null);

  useEffect(() => {
    const previous = syncedChromeRef.current;
    const immediate = !previous || previous.theme !== appearance.theme || previous.colorStyle !== appearance.colorStyle;
    if (immediate) {
      syncedChromeRef.current = { theme: appearance.theme, colorStyle: appearance.colorStyle };
      void bridgeClient.syncUiAppearance(appearance);
      return;
    }
    const timer = window.setTimeout(() => {
      void bridgeClient.syncUiAppearance(appearance);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [appearance]);

  useEffect(() => {
    const onReady = () => void bridgeClient.syncUiAppearance(appearanceRef.current);
    window.addEventListener('pywebviewready', onReady);
    return () => window.removeEventListener('pywebviewready', onReady);
  }, []);

  // The transport is only known after the first snapshot (HTTP dev / desktop); push once bound.
  useEffect(() => {
    if (transport !== 'mock') void bridgeClient.syncUiAppearance(appearanceRef.current);
  }, [transport]);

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
      if (
        transport === 'pywebview' &&
        next.mode === 'live' &&
        (next.vm.rdp_attached || next.vm.rdp_state === 'connected' || next.vm.rdp_state === 'connecting')
      ) {
        if (activeTabRef.current === 'desktop') {
          nativeDesktopMayBeVisibleRef.current = true;
        }
      } else if (next.vm.rdp_state === 'disconnected' && !next.vm.rdp_attached) {
        nativeDesktopMayBeVisibleRef.current = false;
      }
      if (!sameBinding) {
        nativeDesktopMayBeVisibleRef.current = false;
        setConfig(null);
        setCatalog(null);
        auditRequestRef.current = null;
        activeAuditIdRef.current = null;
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

    const tick = window.setInterval(() => {
      if (!document.hidden && nativeVisibleRef.current) setNow(Date.now());
    }, 1000);

    return () => {
      mountedRef.current = false;
      window.removeEventListener('pywebviewready', onPywebviewReady);
      webview?.removeEventListener('message', onNativeMessage as EventListener);
      document.removeEventListener('visibilitychange', onDocumentVisibility);
      window.clearInterval(tick);
    };
  }, [refresh]);

  const pollIntervalMs = Math.min(
    30000,
    Math.max(1500, snapshot?.config_summary?.poll_interval_ms ?? 5000)
  );

  useEffect(() => {
    const poll = window.setInterval(() => {
      if (!document.hidden && nativeVisibleRef.current && (committedRef.current || !refreshQueueRef.current.active)) {
        void refresh();
      }
    }, pollIntervalMs);
    return () => window.clearInterval(poll);
  }, [pollIntervalMs, refresh]);

  const handleWorkspaceActivity = useCallback((next: WorkspaceActivity) => {
    setWorkspaceActivity((prev) =>
      prev.running === next.running && prev.pending === next.pending ? prev : next
    );
  }, []);

  // Keep the sidebar 「工作台」 badge fresh while another tab is shown
  // (WorkspaceView reports its own activity while mounted).
  const hasSnapshot = snapshot !== null;
  const snapshotEpochForWorkspace = snapshot?.snapshot_epoch;
  useEffect(() => {
    if (!hasSnapshot || activeTab === 'workspace') return;
    let cancelled = false;
    const sample = async () => {
      if (workspaceUnsupportedRef.current || document.hidden || !nativeVisibleRef.current) return;
      const res = await bridgeClient.workspaceList();
      if (cancelled || !mountedRef.current) return;
      if (!res.ok || !res.data) {
        if (res.error?.code === 'NOT_FOUND' || res.error?.code === 'UNKNOWN_ACTION') {
          workspaceUnsupportedRef.current = true;
        }
        return;
      }
      const { projects, active_run } = res.data;
      handleWorkspaceActivity({
        running: active_run !== null && (active_run.status === 'syncing' || active_run.status === 'running'),
        pending: projects.reduce((sum, p) => sum + Math.max(0, p.pending_changes_count || 0), 0),
      });
    };
    void sample();
    const timer = window.setInterval(() => void sample(), Math.max(pollIntervalMs, 4000));
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeTab, hasSnapshot, snapshotEpochForWorkspace, pollIntervalMs, handleWorkspaceActivity]);

  useEffect(() => {
    if (!snapshot) return;
    if (activeTab === 'desktop') {
      if (
        transport === 'pywebview' &&
        snapshot.mode === 'live' &&
        (snapshot.vm.rdp_attached || snapshot.vm.rdp_state === 'connected' || snapshot.vm.rdp_state === 'connecting')
      ) {
        nativeDesktopMayBeVisibleRef.current = true;
      }
      return;
    }

    const mightStillBeVisible =
      transport === 'pywebview' &&
      snapshot.mode === 'live' &&
      (Boolean(snapshot.vm.rdp_attached) ||
        nativeDesktopMayBeVisibleRef.current ||
        snapshot.vm.rdp_state !== 'disconnected');
    if (!mightStillBeVisible) return;

    let cancelled = false;
    let retryTimer: number | null = null;
    const epoch = snapshot.snapshot_epoch;

    const scheduleRetry = () => {
      if (cancelled || retryTimer !== null) return;
      retryTimer = window.setTimeout(() => {
        retryTimer = null;
        if (cancelled || activeTabRef.current === 'desktop') return;
        const latestEpoch = committedRef.current?.data.snapshot_epoch ?? epoch;
        void hideNativeDesktop(latestEpoch)
          .then((res) => {
            if (!cancelled && !res.attached) {
              nativeDesktopMayBeVisibleRef.current = false;
            }
          })
          .catch(() => {});
      }, 60);
    };

    void hideNativeDesktop(epoch)
      .then((res) => {
        if (cancelled) return;
        if (res.attached) {
          scheduleRetry();
        } else {
          nativeDesktopMayBeVisibleRef.current = false;
        }
      })
      .catch(() => {
        scheduleRetry();
      });

    return () => {
      cancelled = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
    };
  }, [
    activeTab,
    transport,
    snapshot?.mode,
    snapshot?.snapshot_epoch,
    snapshot?.vm.rdp_attached,
    snapshot?.vm.rdp_state,
  ]);

  const executeWorkspaceAction = useCallback(
    async <T,>(
      actionKey: string,
      invoke: (epoch: string | undefined) => Promise<ApiEnvelope<T>>,
      options?: {
        onSuccess?: (data: T | null) => void;
        refreshConfigAfter?: boolean;
      }
    ) => {
      if (pendingAction === 'switch_profile') return;
      const epoch = committedRef.current?.data.snapshot_epoch;
      setPendingAction(actionKey);
      try {
        const res = await invoke(epoch);
        if (epoch !== committedRef.current?.data.snapshot_epoch) return;
        if (!res.ok) {
          showNotice(res.error?.message || `操作失败：${actionKey}`, 'danger');
          if (res.error?.code === 'PROFILE_CHANGED') await refresh();
          return;
        }
        await refresh();
        if (options?.refreshConfigAfter) await refreshConfig();
        if (epoch === committedRef.current?.data.snapshot_epoch) {
          options?.onSuccess?.(res.data);
        }
      } finally {
        if (epoch === committedRef.current?.data.snapshot_epoch) setPendingAction(null);
      }
    },
    [pendingAction, refresh, refreshConfig, showNotice]
  );

  const handleConnectDesktop = useCallback(async () => {
    await executeWorkspaceAction(
      'vm_connect',
      (epoch) => bridgeClient.connectDesktop(epoch),
      {
        onSuccess: (data) => {
          const latestRdpState = committedRef.current?.data.vm.rdp_state;
          if (data?.status === 'connecting' || latestRdpState === 'connecting') {
            showNotice('正在连接远程桌面…', 'info');
          } else {
            showNotice('已建立远程桌面连接', 'ok');
          }
        },
      }
    );
  }, [executeWorkspaceAction, showNotice]);

  const handleDisconnectDesktop = useCallback(async () => {
    await executeWorkspaceAction(
      'vm_disconnect',
      (epoch) => bridgeClient.disconnectDesktop(epoch),
      {
        onSuccess: () => {
          nativeDesktopMayBeVisibleRef.current = false;
          showNotice('已断开画面，虚拟机保持后台运行', 'ok');
        },
      }
    );
  }, [executeWorkspaceAction, showNotice]);

  const handleRefreshQuota = useCallback(async () => {
    await executeWorkspaceAction<BridgeSnapshot>(
      'bridge_refresh_quota',
      (epoch) => bridgeClient.refreshBridgeQuota(epoch),
      {
        onSuccess: (data) => {
          const refreshState =
            data?.quota_refresh_state ?? committedRef.current?.data.bridge.quota_refresh_state;
          if (refreshState === 'deferred') {
            showNotice('客机未开机或暂缓采样，展示当前本地缓存', 'info');
          } else if (refreshState === 'failed' || refreshState === 'timeout') {
            showNotice('额度刷新未收到新采样，展示当前缓存', 'warn');
          } else {
            showNotice('已同步最新额度缓存', 'ok');
          }
        },
      }
    );
  }, [executeWorkspaceAction, showNotice]);

  const handleSaveConfig = useCallback(
    async (patch: Partial<EditableConfig>, message: string, epoch: string) => {
      if (pendingAction === 'switch_profile') return false;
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
          activeAuditIdRef.current = null;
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
    [catalog?.schema_version, pendingAction, refresh, refreshCatalog, refreshConfig, showNotice]
  );

  const handleCatalogAction = useCallback(async (
    action: CatalogAction, payload: Record<string, unknown>, revision: number,
  ) => {
    if (pendingAction === 'switch_profile') return false;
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
  }, [pendingAction, refresh, refreshCatalog, refreshConfig, showNotice]);

  const handleRunAudit = async (profileId: string, revision: number) => {
    if (pendingAction === 'switch_profile') return;
    const binding = committedRef.current;
    if (!binding || auditRequestRef.current) return;
    const auditId = generateAuditId();
    const request: AuditRequest = {
      profileId,
      revision,
      epoch: binding.data.snapshot_epoch,
      generation: binding.generation,
      auditId,
    };
    auditRequestRef.current = request;
    activeAuditIdRef.current = auditId;
    setAudit({ request, pending: true, audit_id: auditId });
    const response = await bridgeClient.runIsolationAudit(
      profileId,
      revision,
      auditId
    );
    if (auditRequestRef.current !== request) return;
    auditRequestRef.current = null;
    if (activeAuditIdRef.current === auditId) {
      activeAuditIdRef.current = null;
    }
    if (!mountedRef.current || request.generation !== bridgeClient.getTransportGeneration()
      || committedRef.current?.data.snapshot_epoch !== request.epoch) return;
    if (response.error?.code === 'PROFILE_CHANGED') void refreshCatalog();
    setAudit({
      request,
      pending: false,
      audit_id: response.data?.audit_id ?? auditId,
      result: response.data ?? undefined,
      message: response.ok ? undefined : response.error?.message ?? '隔离审计失败',
    });
  };

  const handleCancelAudit = async () => {
    const request = auditRequestRef.current;
    if (!request) return;
    const targetAuditId =
      activeAuditIdRef.current ?? request.auditId ?? audit?.audit_id ?? audit?.result?.audit_id;
    const response = await bridgeClient.cancelIsolationAudit(targetAuditId);
    if (auditRequestRef.current !== request || !mountedRef.current) return;
    if (!response.ok) showNotice(response.error?.message ?? '取消审计失败', 'danger');
  };

  const handleUpdatePlanSettings = useCallback(
    async (payload: PlanSettingsPayload) => {
      if (pendingAction === 'switch_profile') return;
      const epoch = committedRef.current?.data.snapshot_epoch;
      setPendingAction('bridge_update_plan_settings');
      try {
        const res = await bridgeClient.updatePlanSettings(payload, epoch);
        if (epoch !== committedRef.current?.data.snapshot_epoch) return;
        if (!res.ok) {
          showNotice(res.error?.message || '更新桥接设置失败', 'danger');
          if (res.error?.code === 'CONFIG_CONFLICT' || res.error?.code === 'PROFILE_CHANGED') await refresh();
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
    [pendingAction, refresh, refreshConfig, showNotice]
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
            workspaceActivity={workspaceActivity}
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
              onRefresh={() =>
                void executeWorkspaceAction(
                  'network_verify',
                  (epoch) => bridgeClient.verifyNetwork(epoch),
                  { onSuccess: () => showNotice('已完成状态与出口核验', 'ok') }
                )
              }
              onPowerToggle={() => {
                const action = snapshot.vm.state === 'Running' ? 'stop' : 'start';
                const okMsg = action === 'stop' ? '已发送安全关机指令' : '虚拟机已启动';
                void executeWorkspaceAction(
                  'vm_power',
                  (epoch) => bridgeClient.vmPower(action, epoch),
                  { onSuccess: () => showNotice(okMsg, 'ok') }
                );
              }}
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
                    onConnect={() => void handleConnectDesktop()}
                    onDisconnect={() => void handleDisconnectDesktop()}
                  />
                )}

                {activeTab === 'workspace' && (
                  <WorkspaceView
                    key={snapshot.snapshot_epoch}
                    snapshotEpoch={snapshot.snapshot_epoch}
                    expectedEpoch={snapshot.snapshot_epoch}
                    now={now}
                    locked={pendingAction === 'switch_profile'}
                    defaultModel={snapshot.bridge.default_model}
                    defaultEffort={snapshot.bridge.default_effort}
                    onNotice={showNotice}
                    onActivityChange={handleWorkspaceActivity}
                    onProfileChanged={() => {
                      void refresh();
                      void refreshCatalog();
                    }}
                    onCopyText={handleCopyText}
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
                    onVerifyNetwork={() =>
                      void executeWorkspaceAction(
                        'network_verify',
                        (epoch) => bridgeClient.verifyNetwork(epoch),
                        { onSuccess: () => showNotice('出口核验已更新', 'ok') }
                      )
                    }
                    onRestartGateway={() =>
                      void executeWorkspaceAction(
                        'network_restart_gateway',
                        (epoch) => bridgeClient.restartGateway(epoch),
                        { onSuccess: () => showNotice('已重启网关服务', 'ok') }
                      )
                    }
                    onServiceAction={(id, action) =>
                      void executeWorkspaceAction(
                        `service:${id}:${action}`,
                        (epoch) => bridgeClient.serviceAction(id, action, epoch),
                        {
                          onSuccess: () =>
                            showNotice(
                              action === 'inspect' ? '伴随服务巡检完成' : action === 'start' ? '伴随服务已启动' : '伴随服务已停止',
                              'ok'
                            ),
                        }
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
                    onResetBreaker={() =>
                      void executeWorkspaceAction(
                        'bridge_reset_breaker',
                        (epoch) => bridgeClient.resetCircuitBreaker(epoch),
                        { onSuccess: () => showNotice('熔断器已复位', 'ok') }
                      )
                    }
                    onResetSession={(slug) =>
                      void executeWorkspaceAction(
                        `session:${slug}`,
                        (epoch) => bridgeClient.resetBridgeSession(slug, epoch),
                        {
                          onSuccess: () =>
                            showNotice(slug === '*' ? '已清空全部会话' : `已重置会话：${slug}`, 'ok'),
                        }
                      )
                    }
                    onRestartDaemon={() =>
                      void executeWorkspaceAction(
                        'bridge_restart_daemon',
                        (epoch) => bridgeClient.restartBridgeDaemon(epoch),
                        { onSuccess: () => showNotice('桥接守护进程已重启', 'ok') }
                      )
                    }
                    onRefreshQuota={() => void handleRefreshQuota()}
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
                    onApplyCompute={({ payload, dynamicId }, confirmed) => {
                      const epoch = snapshot.snapshot_epoch;
                      if (pendingAction || epoch !== committedRef.current?.data.snapshot_epoch) return;
                      const restart = confirmed && snapshot.vm.state === 'Running';
                      void executeWorkspaceAction(
                        dynamicId ? 'vm_apply_memory_preset' : 'vm_apply_compute_preset',
                        () => dynamicId
                          ? bridgeClient.applyMemoryPreset(dynamicId, restart, epoch)
                          : bridgeClient.applyComputePreset({ ...payload, allow_restart: restart }, { expectedSnapshotEpoch: epoch }),
                        { onSuccess: () => {
                          setAudit(null);
                          showNotice('已应用工作站算力配置', 'ok');
                        } }
                      );
                    }}
                    onToggleClipboard={(enabled) =>
                      void executeWorkspaceAction(
                        'vm_toggle_clipboard',
                        (epoch) => bridgeClient.toggleClipboard(enabled, epoch),
                        {
                          refreshConfigAfter: true,
                          onSuccess: () =>
                            showNotice(enabled ? '已开启 RDP 剪贴板互通' : '已关闭 RDP 剪贴板', 'ok'),
                        }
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
