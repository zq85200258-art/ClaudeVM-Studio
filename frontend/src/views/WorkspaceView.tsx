import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  Activity,
  AlertTriangle,
  ArrowDown,
  ArrowLeftRight,
  Ban,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CornerDownRight,
  Eraser,
  FileDiff,
  FolderCode,
  FolderOpen,
  FolderPlus,
  GitBranch,
  GitMerge,
  Hourglass,
  Play,
  RefreshCw,
  Repeat,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  Terminal,
  Trash2,
  Unlink,
  User,
  Wrench,
  X,
} from 'lucide-react';
import { AnimatePresence, motion } from 'motion/react';
import { ConfirmPopover, GlassPopover } from '../components/GlassPopover';
import { GlassSegmented } from '../components/GlassSegmented';
import { bridgeClient } from '../services/bridge';
import {
  THINKING_EFFORTS,
  WORKSPACE_MAX_TURNS_OPTIONS,
  WORKSPACE_TIMEOUT_OPTIONS,
  type ApiEnvelope,
  type ThinkingEffort,
  type ToastTone,
  type WorkspaceActivity,
  type WorkspaceDiffFile,
  type WorkspaceDiffResult,
  type WorkspaceListResult,
  type WorkspaceModel,
  type WorkspaceProject,
  type WorkspaceResumeMode,
  type WorkspaceRunState,
  type WorkspaceRunStatus,
  type WorkspaceScanResult,
  type WorkspaceStreamEvent,
} from '../types/api';
import { SPRING_PILL, SPRING_SURFACE } from '../utils/springs';

/* ==========================================================================
   Constants & helpers
   ========================================================================== */

const POLL_MS = 400;
const MAX_EVENTS = 2000;
const MAX_DIFF_LINES = 4000;

const TRANSPORT_LABEL: Record<WorkspaceListResult['transport_mode'], { text: string; tone: string; title: string }> = {
  af_hyperv: { text: 'AF_HYPERV 零网口直连', tone: 'ok', title: '经 Hyper-V Socket (vsock) 与客机通信，客机无需开放任何网络端口' },
  loopback: { text: '回环调试', tone: 'info', title: '使用本机回环通道模拟客机代理，仅用于开发调试' },
  mock: {
    text: '模拟演示',
    tone: 'accent',
    title: '模拟客机代理，不连接真实虚拟机。纯浏览器预览不读写任何文件；后端 --mock 模式下，合入仍会写入已绑定的本地目录。',
  },
};

const ISOLATION_LABEL: Record<WorkspaceProject['isolation_mode'], string> = {
  git_worktree: 'Git Worktree 隔离',
  shadow_copy: '影子副本隔离',
};

const RUN_STATUS: Record<WorkspaceRunStatus, { text: string; tone: 'ok' | 'warn' | 'danger' | 'info' | 'accent' }> = {
  syncing: { text: '同步中', tone: 'info' },
  running: { text: '执行中', tone: 'accent' },
  completed: { text: '已完成', tone: 'ok' },
  failed: { text: '失败', tone: 'danger' },
  cancelled: { text: '已中止', tone: 'warn' },
};

const RULE_LABEL: Record<string, string> = {
  non_ascii: '非 ASCII 字符',
  non_ascii_path: '非 ASCII 路径',
  non_ascii_content: '非 ASCII 内容',
  host_vm_id: '宿主机标识泄露',
  unsafe_path: '不安全路径',
  binary_file: '二进制文件',
  file_too_large: '文件过大',
  symlink_escape: '符号链接越界',
  path_traversal: '路径穿越',
};

const RULE_PREFIX_LABEL: Array<[string, string]> = [
  ['secret_', '敏感凭据'],
  ['aup_', '使用政策风险'],
  ['evasion_', '规避检测特征'],
  ['cn_', '国内平台特征'],
  ['denylist_', '黑名单关键词'],
  ['host_', '宿主机标识泄露'],
];

function ruleLabel(rule: string): string {
  if (RULE_LABEL[rule]) return RULE_LABEL[rule];
  const hit = RULE_PREFIX_LABEL.find(([prefix]) => rule.startsWith(prefix));
  return hit ? hit[1] : rule;
}

const OP_META: Record<WorkspaceDiffFile['op'], { letter: string; text: string }> = {
  added: { letter: 'A', text: '新增' },
  modified: { letter: 'M', text: '修改' },
  deleted: { letter: 'D', text: '删除' },
};

const MODEL_OPTIONS = [
  { value: 'opus' as const, label: 'Opus' },
  { value: 'sonnet' as const, label: 'Sonnet' },
];

const RESUME_OPTIONS = [
  { value: 'auto' as const, label: '续接会话' },
  { value: 'new' as const, label: '新会话' },
];

function isActiveStatus(status: WorkspaceRunStatus | undefined): boolean {
  return status === 'syncing' || status === 'running';
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? value : value.toFixed(value >= 100 ? 0 : 1)} ${units[unit]}`;
}

function formatClock(iso: string): string {
  const stamp = Date.parse(iso);
  if (!Number.isFinite(stamp)) return '--:--:--';
  const d = new Date(stamp);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatRelative(iso: string | null, now: number): string {
  if (!iso) return '从未同步';
  const stamp = Date.parse(iso);
  if (!Number.isFinite(stamp)) return '未知';
  const sec = Math.max(0, Math.round((now - stamp) / 1000));
  if (sec < 45) return '刚刚';
  if (sec < 3600) return `${Math.round(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.round(sec / 3600)} 小时前`;
  return `${Math.round(sec / 86400)} 天前`;
}

function formatElapsed(startIso: string, endIso: string | null, now: number): string {
  const start = Date.parse(startIso);
  if (!Number.isFinite(start)) return '--';
  const end = endIso ? Date.parse(endIso) : now;
  const sec = Math.max(0, Math.round(((Number.isFinite(end) ? end : now) - start) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return m > 0 ? `${m}:${String(s).padStart(2, '0')}` : `${s}s`;
}

const TIMEOUT_LABEL: Record<number, string> = { 0: '不限时', 600: '10 分钟', 1800: '30 分钟' };

/** Append polled events, folding consecutive `text_delta` chunks into one growing event. */
function mergeStreamEvents(prev: WorkspaceStreamEvent[], fresh: WorkspaceStreamEvent[]): WorkspaceStreamEvent[] {
  const out = prev.slice();
  for (const event of fresh) {
    const last = out[out.length - 1];
    if (event.kind === 'text_delta' && last?.kind === 'text_delta') {
      out[out.length - 1] = { ...last, text: last.text + event.text };
    } else {
      out.push(event);
    }
  }
  return out.length > MAX_EVENTS ? out.slice(-MAX_EVENTS) : out;
}

const normalizeText = (value: string) => value.replace(/\s+/g, ' ').trim();

interface TimelineItem {
  key: string;
  event: WorkspaceStreamEvent;
  live?: boolean;
}

/**
 * Render streamed `text_delta` blocks as a single assistant bubble and let the
 * finalized `text` block (same content, or `meta.from_final`) replace it in place
 * instead of rendering the answer twice.
 */
function buildTimelineItems(events: WorkspaceStreamEvent[], active: boolean): TimelineItem[] {
  const items: TimelineItem[] = [];
  const unmatched: number[] = [];
  for (const event of events) {
    if (event.kind === 'text_delta') {
      items.push({
        key: `d-${event.seq}`,
        event: { ...event, kind: 'text', title: event.title && event.title !== 'delta' ? event.title : 'Claude', meta: { ...event.meta, streamed: true } },
      });
      unmatched.push(items.length - 1);
      continue;
    }
    if (event.kind === 'text' && unmatched.length) {
      const finalText = normalizeText(event.text);
      let pick = unmatched.findIndex((index) => {
        const streamed = normalizeText(items[index].event.text);
        return Boolean(streamed) && (streamed === finalText || finalText.startsWith(streamed) || streamed.startsWith(finalText));
      });
      if (pick < 0 && event.meta?.from_final === true) pick = unmatched.length - 1;
      if (pick >= 0) {
        const index = unmatched[pick];
        items[index] = { key: items[index].key, event: { ...event, meta: { ...event.meta, streamed: true } } };
        unmatched.splice(pick, 1);
        continue;
      }
    }
    items.push({ key: `e-${event.seq}`, event });
  }
  const tail = unmatched[unmatched.length - 1];
  if (active && tail !== undefined && tail === items.length - 1) items[tail] = { ...items[tail], live: true };
  return items;
}

function shortId(value: string | null | undefined, size = 8): string {
  if (!value) return '—';
  return value.length > size ? `${value.slice(0, size)}…` : value;
}

function splitPatterns(text: string): string[] {
  const seen = new Set<string>();
  for (const raw of text.split(/[\n,]/)) {
    const item = raw.trim();
    if (item) seen.add(item);
  }
  return [...seen];
}

function renderInline(text: string): ReactNode[] {
  return text.split(/(`[^`\n]+`)/g).map((part, i) =>
    part.startsWith('`') && part.endsWith('`') && part.length > 2
      ? <code key={i} className="ws-inline-code">{part.slice(1, -1)}</code>
      : <span key={i}>{part}</span>
  );
}

interface DiffLine {
  kind: 'add' | 'del' | 'ctx' | 'hunk' | 'meta';
  text: string;
  oldNo?: number;
  newNo?: number;
}

function parseUnifiedDiff(diff: string): DiffLine[] {
  const lines = diff.replace(/\r\n/g, '\n').split('\n');
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  const out: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  for (const line of lines) {
    if (line.startsWith('@@')) {
      const m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (m) {
        oldNo = Number(m[1]);
        newNo = Number(m[2]);
      }
      out.push({ kind: 'hunk', text: line });
    } else if (/^(diff |index |--- |\+\+\+ |new file|deleted file|similarity|rename |old mode|new mode|Binary )/.test(line)) {
      out.push({ kind: 'meta', text: line });
    } else if (line.startsWith('\\')) {
      out.push({ kind: 'meta', text: line });
    } else if (line.startsWith('+')) {
      out.push({ kind: 'add', text: line.slice(1), newNo: newNo++ });
    } else if (line.startsWith('-')) {
      out.push({ kind: 'del', text: line.slice(1), oldNo: oldNo++ });
    } else {
      out.push({ kind: 'ctx', text: line.startsWith(' ') ? line.slice(1) : line, oldNo: oldNo++, newNo: newNo++ });
    }
  }
  return out;
}

/* Survive tab switches (the view unmounts when another tab is shown). */
interface WorkspaceViewCache {
  snapshotEpoch: string;
  selectedId: string | null;
  run: WorkspaceRunState | null;
  events: WorkspaceStreamEvent[];
  lastSeq: number;
  submittedPrompt: string;
  draft: string;
  scans: Record<string, WorkspaceScanResult>;
}

let viewCache: WorkspaceViewCache | null = null;

/* ==========================================================================
   Component
   ========================================================================== */

interface WorkspaceViewProps {
  snapshotEpoch: string;
  /** Active snapshot epoch, forwarded as `expected_snapshot_epoch` on mutating workspace calls. */
  expectedEpoch?: string;
  now: number;
  locked: boolean;
  defaultModel: string;
  defaultEffort: ThinkingEffort;
  onNotice: (text: string, tone?: ToastTone) => void;
  onActivityChange: (activity: WorkspaceActivity) => void;
  onProfileChanged: () => void;
  onCopyText: (text: string, label: string) => void;
}

export function WorkspaceView({
  snapshotEpoch,
  expectedEpoch,
  now,
  locked,
  defaultModel,
  defaultEffort,
  onNotice,
  onActivityChange,
  onProfileChanged,
  onCopyText,
}: WorkspaceViewProps) {
  const cached = viewCache?.snapshotEpoch === snapshotEpoch ? viewCache : null;

  const mountedRef = useRef(true);
  const [listing, setListing] = useState<WorkspaceListResult | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(cached?.selectedId ?? null);
  const [busy, setBusy] = useState<string | null>(null);

  // Run & timeline
  const [run, setRun] = useState<WorkspaceRunState | null>(cached?.run ?? null);
  const [events, setEvents] = useState<WorkspaceStreamEvent[]>(cached?.events ?? []);
  const [submittedPrompt, setSubmittedPrompt] = useState(cached?.submittedPrompt ?? '');
  const [cancelRequested, setCancelRequested] = useState(false);
  const [expandedResults, setExpandedResults] = useState<Set<number>>(() => new Set());
  const lastSeqRef = useRef(cached?.lastSeq ?? 0);
  const runIdRef = useRef<string | null>(cached?.run?.run_id ?? null);
  const finishedRunsRef = useRef(new Set<string>());
  const runRef = useRef<WorkspaceRunState | null>(cached?.run ?? null);
  const pollAliveRef = useRef(false);

  // Composer
  const [prompt, setPrompt] = useState(cached?.draft ?? '');
  const [model, setModel] = useState<WorkspaceModel>(defaultModel === 'sonnet' ? 'sonnet' : 'opus');
  const [effort, setEffort] = useState<ThinkingEffort>(defaultEffort);
  const [allowBash, setAllowBash] = useState(false);
  const [resumeMode, setResumeMode] = useState<WorkspaceResumeMode>('auto');
  const [timeoutSec, setTimeoutSec] = useState<number>(0);
  const [maxTurns, setMaxTurns] = useState<number>(15);

  // Scan
  const [scans, setScans] = useState<Record<string, WorkspaceScanResult>>(cached?.scans ?? {});
  const [scanCollapsed, setScanCollapsed] = useState(false);
  const [violationsOpen, setViolationsOpen] = useState(true);
  const [scanHidden, setScanHidden] = useState<Record<string, boolean>>({});

  // Diff
  const [diff, setDiff] = useState<WorkspaceDiffResult | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [checked, setChecked] = useState<Set<string>>(() => new Set());
  const [activePath, setActivePath] = useState<string | null>(null);
  const [forceConflicts, setForceConflicts] = useState(false);
  const diffRequestRef = useRef(0);

  // Popovers
  const [bindOpen, setBindOpen] = useState(false);
  const [rulesOpen, setRulesOpen] = useState(false);
  const [unbindOpen, setUnbindOpen] = useState(false);
  const [applyOpen, setApplyOpen] = useState(false);
  const [discardOpen, setDiscardOpen] = useState(false);
  const bindBtnRef = useRef<HTMLButtonElement | null>(null);
  const rulesBtnRef = useRef<HTMLButtonElement | null>(null);
  const unbindBtnRef = useRef<HTMLButtonElement | null>(null);
  const applyBtnRef = useRef<HTMLButtonElement | null>(null);
  const discardBtnRef = useRef<HTMLButtonElement | null>(null);

  // Bind form
  const [bindPath, setBindPath] = useState('');
  const [bindName, setBindName] = useState('');
  const [bindStrict, setBindStrict] = useState(true);
  const [bindIgnores, setBindIgnores] = useState('');

  // Rules form
  const [rulesName, setRulesName] = useState('');
  const [rulesStrict, setRulesStrict] = useState(false);
  const [rulesIgnores, setRulesIgnores] = useState('');

  // Timeline scroll
  const timelineRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const [showJump, setShowJump] = useState(false);

  const projects = listing?.projects ?? [];
  runRef.current = run;
  const selected = projects.find((p) => p.id === selectedId) ?? null;
  const runActive = isActiveStatus(run?.status);
  const timelineItems = useMemo(() => buildTimelineItems(events, runActive), [events, runActive]);
  const streamingLive = Boolean(timelineItems[timelineItems.length - 1]?.live);
  const lastEventTextLen = events.length ? events[events.length - 1].text.length : 0;
  const runForSelected = run && selected && run.project_id === selected.id ? run : null;
  const scan = selected ? scans[selected.id] ?? null : null;
  const scanVisible = Boolean(scan && selected && !scanHidden[selected.id]);
  const files = diff && selected && diff.project_id === selected.id ? diff.files : [];
  const activeFile = files.find((f) => f.path === activePath) ?? files[0] ?? null;
  const checkedFiles = files.filter((f) => checked.has(f.path));
  const checkedConflicts = checkedFiles.filter((f) => f.conflict);
  const totals = useMemo(
    () => files.reduce((acc, f) => ({ add: acc.add + f.stats.additions, del: acc.del + f.stats.deletions }), { add: 0, del: 0 }),
    [files]
  );

  /* ---- cache persistence ---- */
  useEffect(() => {
    viewCache = {
      snapshotEpoch,
      selectedId,
      run,
      events,
      lastSeq: lastSeqRef.current,
      submittedPrompt,
      draft: prompt,
      scans,
    };
  }, [snapshotEpoch, selectedId, run, events, submittedPrompt, prompt, scans]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const reportFailure = useCallback(
    (res: ApiEnvelope<unknown>, fallback: string) => {
      onNotice(res.error?.message || fallback, 'danger');
      if (res.error?.code === 'PROFILE_CHANGED') onProfileChanged();
    },
    [onNotice, onProfileChanged]
  );

  /* ---- activity badge ---- */
  useEffect(() => {
    if (!listing) return;
    onActivityChange({
      running: runActive || Boolean(listing.active_run && isActiveStatus(listing.active_run.status)),
      pending: listing.projects.reduce((sum, p) => sum + Math.max(0, p.pending_changes_count || 0), 0),
    });
  }, [listing, runActive, onActivityChange]);

  /* ---- data loading ---- */
  const adoptRun = useCallback((active: WorkspaceRunState) => {
    if (runIdRef.current === active.run_id) return;
    runIdRef.current = active.run_id;
    lastSeqRef.current = 0;
    stickRef.current = true;
    setEvents([]);
    setSubmittedPrompt('');
    setCancelRequested(false);
    setRun(active);
  }, []);

  const refreshList = useCallback(async () => {
    const res = await bridgeClient.workspaceList();
    if (!mountedRef.current) return null;
    if (!res.ok || !res.data) {
      setListError(res.error?.message || '读取工作台项目失败');
      return null;
    }
    const data = res.data;
    setListing(data);
    setListError(null);
    setSelectedId((prev) =>
      prev && data.projects.some((p) => p.id === prev)
        ? prev
        : data.active_run?.project_id ?? data.projects[0]?.id ?? null
    );
    if (data.active_run && isActiveStatus(data.active_run.status)) adoptRun(data.active_run);
    else {
      // Reconcile a stale local run (e.g. backend restarted) once the poll loop has stopped.
      const local = runRef.current;
      if (local && isActiveStatus(local.status) && !pollAliveRef.current) {
        setRun({ ...local, status: 'failed', finished_at: new Date().toISOString(), error: local.error || '任务状态已丢失（后端可能已重启）' });
        setCancelRequested(false);
      }
    }
    return data;
  }, [adoptRun]);

  const loadDiff = useCallback(async (projectId: string, runId?: string) => {
    const request = ++diffRequestRef.current;
    setDiffLoading(true);
    const res = await bridgeClient.workspaceDiff(projectId, runId);
    if (!mountedRef.current || request !== diffRequestRef.current) return;
    setDiffLoading(false);
    if (!res.ok || !res.data) {
      setDiff({ project_id: projectId, run_id: '', files: [] });
      return;
    }
    const data = res.data;
    setDiff(data);
    setChecked(new Set(data.files.filter((f) => !f.conflict).map((f) => f.path)));
    setActivePath((prev) => (prev && data.files.some((f) => f.path === prev) ? prev : data.files[0]?.path ?? null));
    setForceConflicts(false);
  }, []);

  useEffect(() => {
    void refreshList();
  }, [refreshList]);

  useEffect(() => {
    if (!selectedId) {
      setDiff(null);
      return;
    }
    void loadDiff(selectedId);
  }, [selectedId, loadDiff]);

  /* ---- run polling (400 ms while syncing / running) ---- */
  const onRunFinishedRef = useRef<(next: WorkspaceRunState) => void>(() => {});
  onRunFinishedRef.current = (next) => {
    if (finishedRunsRef.current.has(next.run_id)) return;
    finishedRunsRef.current.add(next.run_id);
    setCancelRequested(false);
    if (next.status === 'completed') {
      onNotice(
        next.pending_diff_count > 0 ? `任务完成 · ${next.pending_diff_count} 个文件待审核合入` : '任务完成 · 没有产生文件改动',
        'ok'
      );
    } else if (next.status === 'failed') {
      onNotice(`任务失败：${next.error || '客机返回错误'}`, 'danger');
    } else if (next.status === 'cancelled') {
      onNotice('任务已中止，宿主机项目未被修改', 'warn');
    }
    void refreshList();
    if (selectedId === next.project_id) void loadDiff(next.project_id, next.run_id);
  };

  useEffect(() => {
    if (!run || !isActiveStatus(run.status)) return;
    const runId = run.run_id;
    let cancelled = false;
    let timer: number | null = null;
    let failures = 0;

    const tick = async () => {
      const res = await bridgeClient.workspacePoll(runId, lastSeqRef.current);
      if (cancelled || runIdRef.current !== runId) return;
      if (res.ok && res.data) {
        pollAliveRef.current = true;
        failures = 0;
        const fresh = res.data.events
          .filter((e) => e.seq > lastSeqRef.current)
          .sort((a, b) => a.seq - b.seq);
        if (fresh.length) {
          lastSeqRef.current = fresh[fresh.length - 1].seq;
          setEvents((prev) => mergeStreamEvents(prev, fresh));
        }
        setRun(res.data.run);
        if (!isActiveStatus(res.data.run.status)) {
          pollAliveRef.current = false;
          onRunFinishedRef.current(res.data.run);
          return;
        }
      } else {
        failures += 1;
        if (res.error?.code === 'NOT_FOUND' || failures >= 10) {
          pollAliveRef.current = false;
          const reason = res.error?.code === 'NOT_FOUND'
            ? '任务已不存在（后端可能已重启）'
            : res.error?.message || '任务进度轮询持续失败';
          const local = runRef.current;
          if (local && local.run_id === runId) {
            const failed: WorkspaceRunState = { ...local, status: 'failed', finished_at: new Date().toISOString(), error: reason };
            setRun(failed);
            onRunFinishedRef.current(failed);
          } else {
            onNotice(reason, 'danger');
          }
          return;
        }
      }
      timer = window.setTimeout(() => void tick(), POLL_MS);
    };

    pollAliveRef.current = true;
    timer = window.setTimeout(() => void tick(), 0);
    return () => {
      cancelled = true;
      pollAliveRef.current = false;
      if (timer !== null) window.clearTimeout(timer);
    };
    // Only restart the loop for a new run or an active/terminal transition.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run?.run_id, runActive]);

  /* ---- timeline auto-scroll ---- */
  useLayoutEffect(() => {
    const el = timelineRef.current;
    if (!el) return;
    if (stickRef.current) {
      el.scrollTo({ top: el.scrollHeight, behavior: events.length > 1 ? 'smooth' : 'auto' });
      setShowJump(false);
    } else if (events.length) {
      setShowJump(true);
    }
  }, [events.length, lastEventTextLen, submittedPrompt]);

  const onTimelineScroll = () => {
    const el = timelineRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 56;
    stickRef.current = nearBottom;
    if (nearBottom) setShowJump(false);
  };

  const jumpToLatest = () => {
    stickRef.current = true;
    setShowJump(false);
    timelineRef.current?.scrollTo({ top: timelineRef.current.scrollHeight, behavior: 'smooth' });
  };

  /* ---- actions ---- */
  const disabled = locked || busy !== null;

  const runScan = async (project: WorkspaceProject, quiet = false) => {
    setBusy('scan');
    const res = await bridgeClient.workspaceScan(project.id, expectedEpoch);
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '同步前安检失败');
      return;
    }
    const data = res.data;
    setScans((prev) => ({ ...prev, [project.id]: data }));
    setScanHidden((prev) => ({ ...prev, [project.id]: false }));
    setScanCollapsed(false);
    const blocks = data.violations.filter((v) => v.severity === 'block').length;
    const warns = data.violations.length - blocks;
    setViolationsOpen(data.violations.length > 0);
    if (quiet) return;
    if (blocks) onNotice(`安检发现 ${blocks} 处拦截项，同步会被拒绝，请查看明细`, 'danger');
    else if (warns) onNotice(`安检通过 · ${warns} 条提示`, 'warn');
    else onNotice(`安检通过 · ${data.synced_candidates} 个文件可同步`, 'ok');
  };

  const openBind = () => {
    setRulesOpen(false);
    setBindOpen((v) => !v);
  };

  const browseDir = async () => {
    setBusy('browse');
    const res = await bridgeClient.workspaceBrowseDir();
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '打开目录选择器失败');
      return;
    }
    if (res.data.cancelled || !res.data.path) return;
    const picked = res.data.path;
    setBindPath(picked);
    if (!bindName.trim()) setBindName(picked.replace(/[\\/]+$/, '').split(/[\\/]/).pop() ?? '');
  };

  const submitBind = async () => {
    const hostPath = bindPath.trim();
    if (!hostPath) {
      onNotice('请先填写或浏览选择宿主机项目目录', 'warn');
      return;
    }
    setBusy('bind');
    const res = await bridgeClient.workspaceBind(
      {
        host_path: hostPath,
        ...(bindName.trim() ? { name: bindName.trim() } : {}),
        strict_ascii: bindStrict,
        ignore_patterns: splitPatterns(bindIgnores),
      },
      expectedEpoch
    );
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '绑定项目失败');
      return;
    }
    const { project, projects: nextProjects } = res.data;
    setListing((prev) => (prev ? { ...prev, projects: nextProjects } : prev));
    setSelectedId(project.id);
    setBindOpen(false);
    setBindPath('');
    setBindName('');
    setBindIgnores('');
    setBindStrict(true);
    onNotice(`已绑定项目：${project.name}（${ISOLATION_LABEL[project.isolation_mode]}）`, 'ok');
    void refreshList();
  };

  const openRules = () => {
    if (!selected) return;
    setBindOpen(false);
    if (!rulesOpen) {
      setRulesName(selected.name);
      setRulesStrict(selected.strict_ascii);
      setRulesIgnores(selected.ignore_patterns.join('\n'));
    }
    setRulesOpen((v) => !v);
  };

  const saveRules = async () => {
    if (!selected) return;
    const project = selected;
    setBusy('rules');
    const res = await bridgeClient.workspaceUpdate(
      {
        project_id: project.id,
        strict_ascii: rulesStrict,
        ignore_patterns: splitPatterns(rulesIgnores),
        ...(rulesName.trim() && rulesName.trim() !== project.name ? { name: rulesName.trim() } : {}),
      },
      expectedEpoch
    );
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '保存同步规则失败');
      return;
    }
    const updated = res.data.project;
    setListing((prev) =>
      prev ? { ...prev, projects: prev.projects.map((p) => (p.id === updated.id ? updated : p)) } : prev
    );
    setRulesOpen(false);
    onNotice('已保存同步规则', 'ok');
    if (scans[updated.id]) void runScan(updated, true);
  };

  const unbind = async () => {
    if (!selected) return;
    const project = selected;
    setBusy('unbind');
    const res = await bridgeClient.workspaceUnbind(project.id, expectedEpoch);
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '解绑项目失败');
      return;
    }
    const nextProjects = res.data.projects;
    setListing((prev) => (prev ? { ...prev, projects: nextProjects } : prev));
    setSelectedId(nextProjects[0]?.id ?? null);
    setScans((prev) => {
      const next = { ...prev };
      delete next[project.id];
      return next;
    });
    if (runRef.current?.project_id === project.id) {
      runIdRef.current = null;
      lastSeqRef.current = 0;
      setRun(null);
      setEvents([]);
      setSubmittedPrompt('');
      setExpandedResults(new Set());
    }
    setDiff(null);
    onNotice(`已解绑项目：${project.name}（宿主机文件保持不变）`, 'ok');
    void refreshList();
  };

  const startRun = async () => {
    if (!selected || runActive || disabled) return;
    const text = prompt.trim();
    if (!text) {
      onNotice('请输入要交给 Claude Code 的任务指令', 'warn');
      return;
    }
    const project = selected;
    setBusy('run');
    const res = await bridgeClient.workspaceRun(
      {
        project_id: project.id,
        prompt: text,
        model,
        effort,
        allow_bash: allowBash,
        resume_mode: resumeMode,
        timeout_sec: timeoutSec,
        max_turns: maxTurns,
      },
      expectedEpoch
    );
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '启动任务失败');
      const code = res.error?.code ?? '';
      if (/SCAN|ASCII|AIRGAP|BLOCK/i.test(code)) void runScan(project, true);
      return;
    }
    const nextRun = res.data.run;
    runIdRef.current = nextRun.run_id;
    lastSeqRef.current = 0;
    stickRef.current = true;
    setExpandedResults(new Set());
    setEvents([]);
    setSubmittedPrompt(text);
    setPrompt('');
    setCancelRequested(false);
    setRun(nextRun);
  };

  const cancelRun = async () => {
    if (!run || !runActive) return;
    setCancelRequested(true);
    const res = await bridgeClient.workspaceCancel(run.run_id, expectedEpoch);
    if (!mountedRef.current) return;
    if (!res.ok) {
      setCancelRequested(false);
      reportFailure(res, '中止任务失败');
    }
    // The poll loop picks up the terminal status and trailing events.
  };

  const clearTimeline = () => {
    if (runActive) return;
    setEvents([]);
    setSubmittedPrompt('');
    setExpandedResults(new Set());
    setRun(null);
    runIdRef.current = null;
    lastSeqRef.current = 0;
  };

  const applySelected = async () => {
    if (!selected || !diff) return;
    const paths = checkedFiles.map((f) => f.path);
    if (!paths.length) return;
    const project = selected;
    setBusy('apply');
    const res = await bridgeClient.workspaceApply(
      {
        project_id: project.id,
        ...(diff.run_id ? { run_id: diff.run_id } : {}),
        paths,
        ...(checkedConflicts.length ? { force_conflicts: forceConflicts } : {}),
      },
      expectedEpoch
    );
    if (!mountedRef.current) return;
    setBusy(null);
    setApplyOpen(false);
    if (!res.ok || !res.data) {
      reportFailure(res, '合入改动失败');
      return;
    }
    const { applied, conflicts, skipped } = res.data;
    const parts = [`已合入 ${applied.length} 个文件`];
    if (conflicts.length) parts.push(`${conflicts.length} 个冲突文件已跳过`);
    if (skipped.length) parts.push(`${skipped.length} 个已失效`);
    onNotice(parts.join(' · '), conflicts.length || skipped.length ? 'warn' : 'ok');
    void loadDiff(project.id);
    void refreshList();
  };

  const discardChanges = async () => {
    if (!selected || !diff) return;
    const project = selected;
    const paths = checkedFiles.map((f) => f.path);
    setBusy('discard');
    const res = await bridgeClient.workspaceDiscard(
      {
        project_id: project.id,
        ...(diff.run_id ? { run_id: diff.run_id } : {}),
        ...(paths.length ? { paths } : {}),
      },
      expectedEpoch
    );
    if (!mountedRef.current) return;
    setBusy(null);
    if (!res.ok || !res.data) {
      reportFailure(res, '丢弃改动失败');
      return;
    }
    onNotice(`已丢弃 ${res.data.discarded.length} 个改动 · 剩余 ${res.data.remaining_count} 个`, 'ok');
    void loadDiff(project.id);
    void refreshList();
  };

  const toggleChecked = (path: string) => {
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };

  const allChecked = files.length > 0 && checkedFiles.length === files.length;
  const toggleAll = () => {
    setChecked(allChecked ? new Set() : new Set(files.map((f) => f.path)));
  };

  /* ---- derived labels ---- */
  const transport = listing ? TRANSPORT_LABEL[listing.transport_mode] ?? TRANSPORT_LABEL.mock : null;
  const agent = !listing
    ? null
    : listing.agent_reachable
      ? { tone: 'ok', text: '客机代理在线' }
      : listing.agent_built
        ? { tone: 'warn', text: '客机代理未响应' }
        : { tone: 'danger', text: '客机代理未构建' };
  const runStatus = run ? RUN_STATUS[run.status] ?? RUN_STATUS.running : null;
  const runProjectName =
    run && selected && run.project_id !== selected.id
      ? projects.find((p) => p.id === run.project_id)?.name ?? '其他项目'
      : null;
  const canRun = Boolean(selected) && !runActive && !disabled && prompt.trim().length > 0;
  const projectBusy = Boolean(runForSelected && runActive);

  return (
    <div className="view-scroll ws-view">
      {/* ================= Top control card ================= */}
      <section className="glass-surface glass-card ws-control-card">
        <div className="card-head" style={{ alignItems: 'flex-start' }}>
          <div style={{ minWidth: 0, flex: '1 1 360px' }}>
            <div className="card-title">
              <FolderCode size={17} color="var(--accent)" />
              <span>隔离工作台</span>
              {transport && (
                <span className={`badge ${transport.tone}`} title={transport.title}>
                  <ArrowLeftRight size={12} /> {transport.text}
                </span>
              )}
            </div>
            <div className="card-sub">
              宿主机项目经安检后同步到隔离客机副本，由 Claude Code 在副本中执行；所有改动需你在右侧审核后才会写回本机。
            </div>
          </div>
          <div className="ws-head-badges">
            {agent && (
              <span className={`badge ${agent.tone}`}>
                <span className={`dot ${agent.tone}`} /> {agent.text}
              </span>
            )}
            <button
              type="button"
              className="icon-btn"
              onClick={() => void refreshList()}
              title="刷新项目与代理状态"
              aria-label="刷新项目与代理状态"
            >
              <RefreshCw size={15} />
            </button>
          </div>
        </div>

        {listError && (
          <div className="ws-banner danger" role="alert">
            <AlertTriangle size={15} />
            <span>{listError}</span>
            <button type="button" className="btn btn-xs" onClick={() => void refreshList()}>
              重试
            </button>
          </div>
        )}

        <div className="ws-project-row">
          <div className="ws-project-pills" role="tablist" aria-label="工作台项目">
            {!listing && !listError && <span className="card-sub">正在读取工作台项目…</span>}
            {listing && projects.length === 0 && (
              <span className="card-sub">尚未绑定任何项目，点击右侧「绑定本地项目」开始。</span>
            )}
            {projects.map((p) => {
              const active = p.id === selectedId;
              const running = run?.project_id === p.id && runActive;
              return (
                <motion.button
                  key={p.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`ws-project-pill ${active ? 'active' : ''}`}
                  onClick={() => setSelectedId(p.id)}
                  whileTap={{ scale: 0.97 }}
                  transition={SPRING_PILL}
                  title={p.host_path}
                >
                  {active && <motion.span layoutId="ws-project-thumb" className="ws-project-thumb" transition={SPRING_PILL} />}
                  <span className="ws-project-pill-label">
                    {running ? <span className="dot info ws-pulse" /> : <FolderCode size={13} />}
                    <span className="ws-project-name">{p.name}</span>
                    {p.pending_changes_count > 0 && (
                      <span className="ws-count tabular" title="待审核改动">{p.pending_changes_count}</span>
                    )}
                  </span>
                </motion.button>
              );
            })}
          </div>
          <button
            ref={bindBtnRef}
            type="button"
            className="btn btn-sm btn-primary"
            aria-haspopup="dialog"
            aria-expanded={bindOpen}
            disabled={locked}
            onClick={openBind}
          >
            <FolderPlus size={14} />
            <span>绑定本地项目</span>
          </button>
        </div>

        {selected && (
          <div className="inner-tile ws-project-detail">
            <div className="ws-detail-grid">
              <div className="ws-detail-cell">
                <span className="kv-key">宿主机目录</span>
                <button
                  type="button"
                  className="ws-path mono"
                  title={`${selected.host_path}（点击复制）`}
                  onClick={() => onCopyText(selected.host_path, '宿主机目录')}
                >
                  {selected.host_path}
                </button>
              </div>
              <div className="ws-detail-cell">
                <span className="kv-key">本地影子副本</span>
                <span className="ws-path mono" title={selected.shadow_path || '首次同步时创建'}>
                  {selected.shadow_path || '首次同步时创建'}
                </span>
              </div>
              <div className="ws-detail-cell">
                <span className="kv-key">隔离分支</span>
                <span className="ws-detail-val mono">
                  <GitBranch size={12} /> {selected.branch_name || '—'}
                </span>
              </div>
              <div className="ws-detail-cell">
                <span className="kv-key">上次同步</span>
                <span className="ws-detail-val tabular" title={selected.last_synced_at ?? undefined}>
                  {formatRelative(selected.last_synced_at, now)}
                </span>
              </div>
              <div className="ws-detail-cell">
                <span className="kv-key">Claude 会话</span>
                <span className="ws-detail-val mono" title={selected.last_session_id ?? '尚无会话'}>
                  {shortId(selected.last_session_id)}
                </span>
              </div>
            </div>

            <div className="ws-detail-foot">
              <div className="ws-detail-badges">
                <span className="badge info">{ISOLATION_LABEL[selected.isolation_mode] ?? selected.isolation_mode}</span>
                <span
                  className={`badge ${selected.strict_ascii ? 'accent' : 'idle'}`}
                  title="开启后任何非 ASCII 路径或内容都会被拦截，不会进入客机"
                >
                  {selected.strict_ascii ? <ShieldCheck size={12} /> : <ShieldAlert size={12} />}
                  {selected.strict_ascii ? '严格 ASCII 空气闸门' : '宽松模式'}
                </span>
                <span className="badge idle tabular" title={selected.ignore_patterns.join('\n') || '仅内置忽略规则'}>
                  自定义忽略 {selected.ignore_patterns.length}
                </span>
                {selected.pending_changes_count > 0 && (
                  <span className="badge warn tabular">待审核 {selected.pending_changes_count}</span>
                )}
              </div>
              <div className="ws-quick-actions">
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={disabled}
                  onClick={() => void runScan(selected)}
                  title="扫描将要同步的文件，提前发现会被拦截的内容"
                >
                  {busy === 'scan' ? <RefreshCw size={13} className="spin" /> : <ShieldCheck size={13} />}
                  <span>同步前安检</span>
                </button>
                <button
                  ref={rulesBtnRef}
                  type="button"
                  className={`btn btn-sm ${rulesOpen ? 'btn-active-icon' : ''}`}
                  aria-haspopup="dialog"
                  aria-expanded={rulesOpen}
                  disabled={locked}
                  onClick={openRules}
                >
                  <SlidersHorizontal size={13} />
                  <span>规则设置</span>
                </button>
                <button
                  ref={unbindBtnRef}
                  type="button"
                  className={`btn btn-sm btn-danger ${unbindOpen ? 'btn-active-danger' : ''}`}
                  disabled={disabled || projectBusy}
                  title={projectBusy ? '任务执行中，无法解绑' : '解除绑定（不会删除宿主机文件）'}
                  onClick={() => setUnbindOpen((v) => !v)}
                >
                  <Unlink size={13} />
                  <span>解绑项目</span>
                </button>
              </div>
            </div>
          </div>
        )}
      </section>

      {/* Bind popover */}
      <GlassPopover
        open={bindOpen}
        anchorRef={bindBtnRef}
        onClose={() => setBindOpen(false)}
        align="end"
        width={404}
        ariaLabel="绑定本地项目"
      >
        <div className="ws-pop-head">
          <span className="ws-pop-title">
            <FolderPlus size={14} color="var(--accent)" /> 绑定本地项目
          </span>
          <button type="button" className="icon-btn" onClick={() => setBindOpen(false)} aria-label="关闭">
            <X size={14} />
          </button>
        </div>
        <div className="field">
          <label htmlFor="ws-bind-path">宿主机项目目录</label>
          <div className="ws-input-row">
            <input
              id="ws-bind-path"
              className="glass-input mono"
              placeholder="D:\Projects\my-app"
              value={bindPath}
              spellCheck={false}
              onChange={(e) => setBindPath(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void submitBind();
              }}
            />
            <button type="button" className="btn btn-sm" disabled={busy === 'browse'} onClick={() => void browseDir()}>
              <FolderOpen size={13} />
              <span>浏览目录</span>
            </button>
          </div>
        </div>
        <div className="field">
          <label htmlFor="ws-bind-name">显示名称（可选）</label>
          <input
            id="ws-bind-name"
            className="glass-input"
            placeholder="默认使用文件夹名"
            value={bindName}
            onChange={(e) => setBindName(e.target.value)}
          />
        </div>
        <div className="kv-row">
          <div>
            <div className="ws-switch-title">严格纯 ASCII 空气闸门</div>
            <div className="card-sub" style={{ fontSize: 11.5 }}>非 ASCII 路径或内容一律拦截，杜绝编码与隐藏字符注入</div>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={bindStrict}
            aria-label="严格纯 ASCII 空气闸门"
            className={`ios-switch ${bindStrict ? 'on' : ''}`}
            onClick={() => setBindStrict((v) => !v)}
          />
        </div>
        <div className="field">
          <label htmlFor="ws-bind-ignores">自定义忽略规则（每行一条）</label>
          <textarea
            id="ws-bind-ignores"
            className="glass-input mono ws-pattern-input"
            rows={3}
            placeholder={'logs/\n*.log\nsecrets/**'}
            value={bindIgnores}
            spellCheck={false}
            onChange={(e) => setBindIgnores(e.target.value)}
          />
          <span className="ws-hint">内置始终忽略：.git/ · node_modules/ · .env* · 私钥与证书文件</span>
        </div>
        <div className="confirm-popover-actions">
          <button type="button" className="btn btn-sm" onClick={() => setBindOpen(false)}>
            取消
          </button>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            disabled={busy === 'bind' || !bindPath.trim()}
            onClick={() => void submitBind()}
          >
            {busy === 'bind' ? <RefreshCw size={13} className="spin" /> : <FolderPlus size={13} />}
            <span>绑定</span>
          </button>
        </div>
      </GlassPopover>

      {/* Rules popover */}
      <GlassPopover
        open={rulesOpen && Boolean(selected)}
        anchorRef={rulesBtnRef}
        onClose={() => setRulesOpen(false)}
        align="end"
        width={388}
        ariaLabel="同步规则设置"
      >
        <div className="ws-pop-head">
          <span className="ws-pop-title">
            <SlidersHorizontal size={14} color="var(--accent)" /> 同步规则 · {selected?.name}
          </span>
          <button type="button" className="icon-btn" onClick={() => setRulesOpen(false)} aria-label="关闭">
            <X size={14} />
          </button>
        </div>
        <div className="field">
          <label htmlFor="ws-rules-name">显示名称</label>
          <input id="ws-rules-name" className="glass-input" value={rulesName} onChange={(e) => setRulesName(e.target.value)} />
        </div>
        <div className="kv-row">
          <div>
            <div className="ws-switch-title">严格纯 ASCII 空气闸门</div>
            <div className="card-sub" style={{ fontSize: 11.5 }}>关闭后非 ASCII 内容仅作提示，不再拦截</div>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={rulesStrict}
            aria-label="严格纯 ASCII 空气闸门"
            className={`ios-switch ${rulesStrict ? 'on' : ''}`}
            onClick={() => setRulesStrict((v) => !v)}
          />
        </div>
        <div className="field">
          <label htmlFor="ws-rules-ignores">自定义忽略规则（每行一条，支持 * / ** / 目录/）</label>
          <textarea
            id="ws-rules-ignores"
            className="glass-input mono ws-pattern-input"
            rows={4}
            value={rulesIgnores}
            spellCheck={false}
            placeholder={'docs/\nsrc/i18n/\n*.log'}
            onChange={(e) => setRulesIgnores(e.target.value)}
          />
          <span className="ws-hint">保存后若已有安检报告，会自动重新扫描。</span>
        </div>
        <div className="confirm-popover-actions">
          <button type="button" className="btn btn-sm" onClick={() => setRulesOpen(false)}>
            取消
          </button>
          <button type="button" className="btn btn-sm btn-primary" disabled={busy === 'rules'} onClick={() => void saveRules()}>
            {busy === 'rules' ? <RefreshCw size={13} className="spin" /> : <CheckCircle2 size={13} />}
            <span>保存规则</span>
          </button>
        </div>
      </GlassPopover>

      <ConfirmPopover
        open={unbindOpen && Boolean(selected)}
        anchorRef={unbindBtnRef}
        onClose={() => setUnbindOpen(false)}
        onConfirm={() => void unbind()}
        title={`解绑「${selected?.name ?? ''}」？`}
        description="将移除本地影子副本与未合入的改动记录；宿主机项目目录中的文件不会被删除。"
        confirmLabel="解绑"
        width={292}
      />

      {/* ================= Pre-sync scan card ================= */}
      <AnimatePresence initial={false}>
        {scanVisible && scan && selected && (
          <motion.section
            key={`scan-${selected.id}`}
            className="glass-surface glass-card ws-scan-card"
            initial={{ opacity: 0, y: -6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -6, transition: { duration: 0.14 } }}
            transition={SPRING_SURFACE}
          >
            <ScanSummary
              scan={scan}
              collapsed={scanCollapsed}
              violationsOpen={violationsOpen}
              rescanning={busy === 'scan'}
              disabled={disabled}
              onToggleCollapsed={() => setScanCollapsed((v) => !v)}
              onToggleViolations={() => setViolationsOpen((v) => !v)}
              onRescan={() => void runScan(selected)}
              onClose={() => setScanHidden((prev) => ({ ...prev, [selected.id]: true }))}
            />
          </motion.section>
        )}
      </AnimatePresence>

      {/* ================= Main split workbench ================= */}
      <div className="ws-split">
        {/* ---- Console ---- */}
        <section className="glass-surface glass-card ws-console-card">
          <div className="card-head">
            <div style={{ minWidth: 0 }}>
              <div className="card-title">
                <Terminal size={16} color="var(--accent)" />
                <span>Claude Code 转发控制台</span>
                {runStatus && (
                  <span className={`badge ${runStatus.tone}`}>
                    {runActive && <span className={`dot ${runStatus.tone === 'accent' ? 'info' : runStatus.tone} ws-pulse`} />}
                    {runStatus.text}
                  </span>
                )}
                {runProjectName && (
                  <span className="badge idle" title="控制台当前显示的是另一个项目的任务">
                    <FolderCode size={11} /> {runProjectName}
                  </span>
                )}
              </div>
              <div className="card-sub tabular">
                {run ? (
                  <>
                    {run.model} · {run.effort} · 用时 {formatElapsed(run.started_at, run.finished_at, now)} · 同步 {run.synced_count} 个文件 ·
                    会话 <span className="mono">{shortId(run.session_id)}</span>
                  </>
                ) : (
                  '同步并执行后，Claude Code 的思考、工具调用与输出会实时流式显示在这里。'
                )}
              </div>
            </div>
            <button
              type="button"
              className="btn btn-xs"
              disabled={runActive || (!events.length && !submittedPrompt)}
              onClick={clearTimeline}
              title="清空控制台记录"
            >
              <Eraser size={12} />
              <span>清空</span>
            </button>
          </div>

          <div className="ws-timeline-wrap">
            <div className="ws-timeline" ref={timelineRef} onScroll={onTimelineScroll} aria-live="polite">
              {!events.length && !submittedPrompt && (
                <div className="ws-empty">
                  <Terminal size={22} />
                  <div className="ws-empty-title">控制台空闲</div>
                  <div className="card-sub">
                    {selected ? `在下方输入任务，按 Ctrl+Enter 同步「${selected.name}」并执行。` : '请先绑定或选择一个项目。'}
                  </div>
                </div>
              )}
              {submittedPrompt && (
                <div className="ws-event ws-kind-user">
                  <span className="ws-event-time tabular">{run ? formatClock(run.started_at) : ''}</span>
                  <span className="ws-event-rail"><User size={13} /></span>
                  <div className="ws-event-body">
                    <div className="ws-event-head"><span className="badge idle">你</span></div>
                    <div className="ws-event-text">{submittedPrompt}</div>
                  </div>
                </div>
              )}
              {timelineItems.map(({ key, event, live }) => (
                <TimelineEvent
                  key={key}
                  event={event}
                  live={live}
                  expanded={expandedResults.has(event.seq)}
                  onToggle={() =>
                    setExpandedResults((prev) => {
                      const next = new Set(prev);
                      if (next.has(event.seq)) next.delete(event.seq);
                      else next.add(event.seq);
                      return next;
                    })
                  }
                />
              ))}
              {runActive && !streamingLive && (
                <div className="ws-typing" aria-hidden="true">
                  <span /><span /><span />
                </div>
              )}
            </div>
            <AnimatePresence>
              {showJump && (
                <motion.button
                  type="button"
                  className="glass-pill ws-jump"
                  onClick={jumpToLatest}
                  initial={{ opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: 6 }}
                  transition={SPRING_PILL}
                >
                  <ArrowDown size={13} /> 跳到最新
                </motion.button>
              )}
            </AnimatePresence>
          </div>

          <div className="ws-composer">
            <textarea
              className="glass-input ws-prompt"
              rows={3}
              placeholder={
                selected
                  ? '描述要让 Claude Code 在隔离副本中完成的任务…（Ctrl+Enter 同步并执行）'
                  : '请先绑定一个本地项目'
              }
              value={prompt}
              disabled={!selected}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  void startRun();
                }
              }}
            />
            <div className="ws-composer-bar">
              <div className="ws-composer-opts">
                <GlassSegmented
                  value={model}
                  options={MODEL_OPTIONS}
                  onChange={setModel}
                  layoutId="ws-model-thumb"
                  ariaLabel="模型"
                />
                <label className="ws-inline-field" title="思考强度">
                  <Sparkles size={13} />
                  <select
                    className="btn btn-sm"
                    value={effort}
                    onChange={(e) => setEffort(e.target.value as ThinkingEffort)}
                    aria-label="思考强度"
                  >
                    {THINKING_EFFORTS.map((value) => (
                      <option key={value} value={value}>{value}</option>
                    ))}
                  </select>
                </label>
                <label className="ws-inline-field" title="任务时长上限（不限时 = 长任务模式，仍可随时中止）">
                  <Hourglass size={13} />
                  <select
                    className="btn btn-sm"
                    value={timeoutSec}
                    onChange={(e) => setTimeoutSec(Number(e.target.value))}
                    aria-label="任务时长上限"
                  >
                    {WORKSPACE_TIMEOUT_OPTIONS.map((value) => (
                      <option key={value} value={value}>{TIMEOUT_LABEL[value] ?? `${Math.round(value / 60)} 分钟`}</option>
                    ))}
                  </select>
                </label>
                <label className="ws-inline-field" title="最大对话轮数（--max-turns，上限 500）">
                  <Repeat size={13} />
                  <select
                    className="btn btn-sm tabular"
                    value={maxTurns}
                    onChange={(e) => setMaxTurns(Number(e.target.value))}
                    aria-label="最大轮数"
                  >
                    {WORKSPACE_MAX_TURNS_OPTIONS.map((value) => (
                      <option key={value} value={value}>{value} 轮</option>
                    ))}
                  </select>
                </label>
                <label className="ws-inline-field ws-switch-field">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={allowBash}
                    aria-label="允许 Bash"
                    className={`ios-switch ws-switch-sm ${allowBash ? 'on' : ''}`}
                    onClick={() => setAllowBash((v) => !v)}
                  />
                  <span>允许 Bash</span>
                </label>
                <span title={selected?.last_session_id ? `可续接会话 ${selected.last_session_id}` : '该项目尚无可续接会话，将自动新建'}>
                  <GlassSegmented
                    value={resumeMode}
                    options={RESUME_OPTIONS}
                    onChange={setResumeMode}
                    layoutId="ws-resume-thumb"
                    ariaLabel="会话模式"
                  />
                </span>
              </div>
              <div className="ws-composer-actions">
                {runActive && (
                  <button type="button" className="btn btn-sm btn-danger" disabled={cancelRequested} onClick={() => void cancelRun()}>
                    {cancelRequested ? <RefreshCw size={13} className="spin" /> : <Square size={12} />}
                    <span>{cancelRequested ? '正在中止…' : '中止任务'}</span>
                  </button>
                )}
                <button type="button" className="btn btn-sm btn-primary" disabled={!canRun} onClick={() => void startRun()}>
                  {busy === 'run' || runActive ? <RefreshCw size={13} className="spin" /> : <Play size={13} />}
                  <span>{runActive ? '执行中…' : '同步并执行'}</span>
                </button>
              </div>
            </div>
          </div>
        </section>

        {/* ---- Diff review ---- */}
        <section className="glass-surface glass-card ws-diff-card">
          <div className="card-head">
            <div style={{ minWidth: 0 }}>
              <div className="card-title">
                <FileDiff size={16} color="var(--accent)" />
                <span>产物 Diff 审核与合入</span>
                {files.length > 0 && <span className="badge warn tabular">{files.length} 个文件</span>}
              </div>
              <div className="card-sub">
                {files.length ? (
                  <span className="tabular">
                    共 <span className="ws-add">+{totals.add}</span> / <span className="ws-del">−{totals.del}</span> 行 · 合入前宿主机文件保持不变
                  </span>
                ) : (
                  '客机副本中的改动会在这里逐文件审核，确认后才写回宿主机。'
                )}
              </div>
            </div>
            <button
              type="button"
              className="icon-btn"
              disabled={!selected}
              onClick={() => selected && void loadDiff(selected.id)}
              title="刷新 Diff"
              aria-label="刷新 Diff"
            >
              <RefreshCw size={15} className={diffLoading ? 'spin' : undefined} />
            </button>
          </div>

          {files.length === 0 ? (
            <div className="ws-empty ws-diff-empty">
              <GitMerge size={22} />
              <div className="ws-empty-title">{diffLoading ? '正在读取改动…' : '暂无待审核改动'}</div>
              <div className="card-sub">任务完成后，客机隔离副本中的新增 / 修改 / 删除会出现在这里。</div>
            </div>
          ) : (
            <>
              <div className="ws-file-list" role="list">
                <label className="ws-file-row ws-file-head">
                  <input type="checkbox" className="ws-check" checked={allChecked} onChange={toggleAll} />
                  <span className="tabular">全选（{checkedFiles.length}/{files.length}）</span>
                </label>
                {files.map((file) => {
                  const op = OP_META[file.op] ?? OP_META.modified;
                  const slash = file.path.lastIndexOf('/');
                  const dir = slash >= 0 ? file.path.slice(0, slash + 1) : '';
                  const base = slash >= 0 ? file.path.slice(slash + 1) : file.path;
                  return (
                    <div
                      key={file.path}
                      role="listitem"
                      className={`ws-file-row ${activeFile?.path === file.path ? 'active' : ''}`}
                      onClick={() => setActivePath(file.path)}
                    >
                      <input
                        type="checkbox"
                        className="ws-check"
                        checked={checked.has(file.path)}
                        aria-label={`选择 ${file.path}`}
                        onClick={(e) => e.stopPropagation()}
                        onChange={() => toggleChecked(file.path)}
                      />
                      <span className={`ws-op ${file.op}`} title={op.text}>
                        <b>{op.letter}</b>
                        {op.text}
                      </span>
                      <span className="ws-file-path mono" title={file.path}>
                        <span className="ws-file-dir">{dir}</span>
                        <strong>{base}</strong>
                      </span>
                      {file.conflict && (
                        <span className="badge warn" title={file.conflict_reason || '宿主机文件已变化'}>
                          <AlertTriangle size={11} /> 冲突
                        </span>
                      )}
                      <span className="ws-stat tabular">
                        <span className="ws-add">+{file.stats.additions}</span>
                        <span className="ws-del">−{file.stats.deletions}</span>
                      </span>
                    </div>
                  );
                })}
              </div>

              {activeFile && <DiffViewer file={activeFile} />}

              <div className="ws-diff-footer">
                <span className="card-sub tabular">
                  已选 {checkedFiles.length} 个文件
                  {checkedConflicts.length > 0 && <span className="ws-warn-text"> · 含 {checkedConflicts.length} 个冲突</span>}
                </span>
                <div className="ws-quick-actions">
                  <button
                    ref={discardBtnRef}
                    type="button"
                    className={`btn btn-sm btn-danger ${discardOpen ? 'btn-active-danger' : ''}`}
                    disabled={disabled || runActive}
                    onClick={() => setDiscardOpen((v) => !v)}
                  >
                    <Trash2 size={13} />
                    <span>丢弃改动</span>
                  </button>
                  <button
                    ref={applyBtnRef}
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={disabled || runActive || checkedFiles.length === 0}
                    onClick={() => {
                      setForceConflicts(false);
                      setApplyOpen((v) => !v);
                    }}
                  >
                    {busy === 'apply' ? <RefreshCw size={13} className="spin" /> : <GitMerge size={13} />}
                    <span>一键合入选中改动</span>
                  </button>
                </div>
              </div>
            </>
          )}
        </section>
      </div>

      <GlassPopover
        open={applyOpen && checkedFiles.length > 0}
        anchorRef={applyBtnRef}
        onClose={() => {
          setApplyOpen(false);
          setForceConflicts(false);
        }}
        align="end"
        placement="top"
        width={318}
        ariaLabel="确认合入改动"
        role="alertdialog"
        className="confirm-popover"
      >
        <div className="confirm-popover-title">合入 {checkedFiles.length} 个文件到宿主机？</div>
        <div className="confirm-popover-desc">
          将把客机隔离副本中的改动写回 <span className="mono">{selected?.host_path}</span>。
        </div>
        {checkedConflicts.length > 0 && (
          <div className="ws-conflict-box">
            <div className="ws-conflict-head">
              <AlertTriangle size={13} /> {checkedConflicts.length} 个文件存在冲突
            </div>
            <ul>
              {checkedConflicts.map((f) => (
                <li key={f.path}>
                  <span className="mono">{f.path}</span>
                  {f.conflict_reason && <small>{f.conflict_reason}</small>}
                </li>
              ))}
            </ul>
            <label className="ws-force-row">
              <input
                type="checkbox"
                className="ws-check"
                checked={forceConflicts}
                onChange={(e) => setForceConflicts(e.target.checked)}
              />
              <span>强制覆盖冲突文件（宿主机上的本地改动将丢失）</span>
            </label>
          </div>
        )}
        <div className="confirm-popover-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              setApplyOpen(false);
              setForceConflicts(false);
            }}
          >
            取消
          </button>
          <button
            type="button"
            className={`btn btn-sm ${checkedConflicts.length && forceConflicts ? 'btn-danger-solid' : 'btn-primary'}`}
            disabled={busy === 'apply'}
            onClick={() => void applySelected()}
          >
            {checkedConflicts.length && !forceConflicts ? '合入（跳过冲突）' : '确认合入'}
          </button>
        </div>
      </GlassPopover>

      <ConfirmPopover
        open={discardOpen && files.length > 0}
        anchorRef={discardBtnRef}
        onClose={() => setDiscardOpen(false)}
        onConfirm={() => void discardChanges()}
        title={checkedFiles.length ? `丢弃 ${checkedFiles.length} 个选中改动？` : `丢弃全部 ${files.length} 个改动？`}
        description="仅删除客机隔离副本中的产物，宿主机项目不受影响；此操作无法撤销。"
        confirmLabel="丢弃"
        placement="top"
        width={292}
      />
    </div>
  );
}

/* ==========================================================================
   Sub-components
   ========================================================================== */

function ScanSummary({
  scan,
  collapsed,
  violationsOpen,
  rescanning,
  disabled,
  onToggleCollapsed,
  onToggleViolations,
  onRescan,
  onClose,
}: {
  scan: WorkspaceScanResult;
  collapsed: boolean;
  violationsOpen: boolean;
  rescanning: boolean;
  disabled: boolean;
  onToggleCollapsed: () => void;
  onToggleViolations: () => void;
  onRescan: () => void;
  onClose: () => void;
}) {
  const blocks = scan.violations.filter((v) => v.severity === 'block');
  const warns = scan.violations.length - blocks.length;
  const ignored = Object.entries(scan.ignored_summary ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1]);
  const status = blocks.length
    ? { tone: 'danger', text: `发现 ${blocks.length} 处拦截`, icon: <ShieldAlert size={12} /> }
    : warns
      ? { tone: 'warn', text: `通过 · ${warns} 条提示`, icon: <ShieldCheck size={12} /> }
      : { tone: 'ok', text: '安检通过', icon: <ShieldCheck size={12} /> };
  const sorted = [...scan.violations].sort((a, b) => (a.severity === b.severity ? 0 : a.severity === 'block' ? -1 : 1));

  return (
    <>
      <div className="card-head">
        <button type="button" className="ws-collapse-btn" onClick={onToggleCollapsed} aria-expanded={!collapsed}>
          <motion.span animate={{ rotate: collapsed ? 0 : 90 }} transition={SPRING_PILL} style={{ display: 'inline-flex' }}>
            <ChevronRight size={15} />
          </motion.span>
          <span className="card-title">
            <ShieldCheck size={16} color="var(--accent)" />
            <span>同步前安检报告</span>
            <span className={`badge ${status.tone}`}>{status.icon} {status.text}</span>
            <span className={`badge ${scan.strict_ascii ? 'accent' : 'idle'}`}>
              {scan.strict_ascii ? '严格 ASCII' : '宽松模式'}
            </span>
          </span>
        </button>
        <div className="ws-quick-actions">
          <button type="button" className="btn btn-xs" disabled={disabled} onClick={onRescan}>
            <RefreshCw size={12} className={rescanning ? 'spin' : undefined} />
            <span>重新扫描</span>
          </button>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="关闭安检报告" title="关闭安检报告">
            <X size={14} />
          </button>
        </div>
      </div>

      <AnimatePresence initial={false}>
        {!collapsed && (
          <motion.div
            className="ws-collapse-body"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={SPRING_SURFACE}
          >
            <div className="ws-scan-stats">
              <div className="inner-tile ws-stat-tile">
                <span className="kv-key">扫描文件</span>
                <strong className="tabular">{scan.scanned_files.toLocaleString('en-US')}</strong>
              </div>
              <div className="inner-tile ws-stat-tile">
                <span className="kv-key">待同步</span>
                <strong className="tabular ws-add">{scan.synced_candidates.toLocaleString('en-US')}</strong>
              </div>
              <div className="inner-tile ws-stat-tile">
                <span className="kv-key">自动忽略</span>
                <strong className="tabular">{scan.ignored_files.toLocaleString('en-US')}</strong>
              </div>
              <div className="inner-tile ws-stat-tile">
                <span className="kv-key">同步体积</span>
                <strong className="tabular">{formatBytes(scan.total_bytes)}</strong>
              </div>
            </div>

            {ignored.length > 0 && (
              <div className="ws-chip-row" aria-label="自动忽略明细">
                <span className="kv-key" style={{ fontSize: 12 }}>已忽略：</span>
                {ignored.map(([pattern, count]) => (
                  <span key={pattern} className="ws-chip" title={`${pattern} 匹配 ${count} 项，不会进入客机`}>
                    <span className="mono">{pattern}</span>
                    <b className="tabular">{count.toLocaleString('en-US')}</b>
                  </span>
                ))}
              </div>
            )}

            {scan.violations.length === 0 ? (
              <div className="ws-banner ok">
                <CheckCircle2 size={15} />
                <span>未发现拦截项或提示，可放心同步。</span>
              </div>
            ) : (
              <div className="ws-violations">
                <button type="button" className="ws-collapse-btn ws-violation-toggle" onClick={onToggleViolations} aria-expanded={violationsOpen}>
                  <ChevronDown size={14} style={{ transform: violationsOpen ? 'none' : 'rotate(-90deg)', transition: 'transform 220ms var(--ease-spring)' }} />
                  <span className="tabular">
                    {violationsOpen ? '收起' : '展开'}违规明细（{blocks.length} 拦截 · {warns} 提示）
                  </span>
                </button>
                {violationsOpen && (
                  <div className="ws-violation-table" role="table" aria-label="安检违规明细">
                    <div className="ws-violation-row head" role="row">
                      <span role="columnheader">级别</span>
                      <span role="columnheader">位置</span>
                      <span role="columnheader">规则</span>
                      <span role="columnheader">说明</span>
                    </div>
                    {sorted.map((v, i) => (
                      <div key={`${v.path}:${v.line}:${v.rule}:${i}`} className={`ws-violation-row ${v.severity}`} role="row">
                        <span role="cell">
                          <span className={`badge ${v.severity === 'block' ? 'danger' : 'warn'}`}>
                            {v.severity === 'block' ? '拦截' : '提示'}
                          </span>
                        </span>
                        <span role="cell" className="mono ws-violation-path" title={v.path}>
                          {v.path}
                          {v.line > 0 && <span className="ws-line tabular">:{v.line}</span>}
                        </span>
                        <span role="cell" className="ws-violation-rule">
                          {ruleLabel(v.rule)}
                          {ruleLabel(v.rule) !== v.rule && <small className="mono">{v.rule}</small>}
                        </span>
                        <span role="cell" className="ws-violation-msg">{v.message}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </>
  );
}

function TimelineEvent({
  event,
  expanded,
  onToggle,
  live = false,
}: {
  event: WorkspaceStreamEvent;
  expanded: boolean;
  onToggle: () => void;
  live?: boolean;
}) {
  const meta = event.meta ?? {};
  const tool =
    typeof meta.tool === 'string' && meta.tool
      ? meta.tool
      : typeof meta.name === 'string' && meta.name
        ? meta.name
        : event.title;
  const resultError = event.kind === 'tool_result' && meta.is_error === true;
  let icon: ReactNode;
  let badge: ReactNode = null;
  let tone = '';

  switch (event.kind) {
    case 'status':
      icon = <Activity size={13} />;
      badge = <span className="badge info">状态</span>;
      break;
    case 'sync':
      icon = <ArrowLeftRight size={13} />;
      badge = <span className="badge info">同步</span>;
      break;
    case 'text':
      icon = <Sparkles size={13} />;
      badge = <span className="badge accent">Claude</span>;
      break;
    case 'tool_use':
      icon = <Wrench size={13} />;
      badge = <span className="badge accent ws-tool-badge mono">{tool}</span>;
      break;
    case 'tool_result':
      icon = resultError ? <AlertTriangle size={13} /> : <CornerDownRight size={13} />;
      if (resultError) tone = 'danger';
      break;
    case 'stderr':
      icon = <AlertTriangle size={13} />;
      badge = <span className="badge danger">stderr</span>;
      tone = 'danger';
      break;
    case 'done': {
      const status = typeof meta.status === 'string' ? meta.status : 'completed';
      tone = status === 'completed' ? 'ok' : status === 'cancelled' ? 'warn' : 'danger';
      icon = status === 'completed' ? <CheckCircle2 size={13} /> : status === 'cancelled' ? <Ban size={13} /> : <AlertTriangle size={13} />;
      badge = <span className={`badge ${tone}`}>{status === 'completed' ? '完成' : status === 'cancelled' ? '已中止' : '失败'}</span>;
      break;
    }
    default:
      icon = <Activity size={13} />;
  }

  const resultLines = event.kind === 'tool_result' && event.text ? event.text.split('\n') : [];

  return (
    <motion.div
      className={`ws-event ws-kind-${event.kind} ${tone}`}
      initial={{ opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      transition={SPRING_SURFACE}
    >
      <span className="ws-event-time tabular">{formatClock(event.ts)}</span>
      <span className="ws-event-rail">{icon}</span>
      <div className="ws-event-body">
        {event.kind === 'tool_result' ? (
          <>
            <button type="button" className="ws-result-toggle" onClick={onToggle} aria-expanded={expanded}>
              <ChevronRight size={13} style={{ transform: expanded ? 'rotate(90deg)' : 'none', transition: 'transform 200ms var(--ease-spring)' }} />
              <span className="ws-result-title">{event.title || (tool ? `${tool} 结果` : '工具结果')}</span>
              {resultError && <span className="badge danger">错误</span>}
              {!expanded && resultLines.length > 0 && <span className="ws-result-preview mono">{resultLines[0]}</span>}
              {resultLines.length > 1 && <span className="ws-result-count tabular">{resultLines.length} 行</span>}
            </button>
            <AnimatePresence initial={false}>
              {expanded && (
                <motion.pre
                  className="ws-result-body mono"
                  initial={{ height: 0, opacity: 0 }}
                  animate={{ height: 'auto', opacity: 1 }}
                  exit={{ height: 0, opacity: 0 }}
                  transition={SPRING_SURFACE}
                >
                  {event.text}
                </motion.pre>
              )}
            </AnimatePresence>
          </>
        ) : (
          <>
            <div className="ws-event-head">
              {badge}
              {event.kind !== 'tool_use' && event.kind !== 'text' && event.title && <strong>{event.title}</strong>}
            </div>
            {(event.text || live) && (
              <div className={`ws-event-text ${event.kind === 'tool_use' || event.kind === 'stderr' ? 'mono' : ''}`}>
                {event.kind === 'text' ? renderInline(event.text) : event.text}
                {live && <span className="ws-caret" aria-hidden="true" />}
              </div>
            )}
          </>
        )}
      </div>
    </motion.div>
  );
}

function DiffViewer({ file }: { file: WorkspaceDiffFile }) {
  const lines = useMemo(() => parseUnifiedDiff(file.unified_diff || ''), [file.unified_diff]);
  const truncated = lines.length > MAX_DIFF_LINES;
  const visible = truncated ? lines.slice(0, MAX_DIFF_LINES) : lines;
  const op = OP_META[file.op] ?? OP_META.modified;

  return (
    <div className="ws-diff-viewer">
      <div className="ws-diff-viewer-head">
        <span className={`ws-op ${file.op}`}><b>{op.letter}</b>{op.text}</span>
        <span className="mono ws-diff-viewer-path" title={file.path}>{file.path}</span>
        <span className="ws-sha mono" title={`基线 ${file.base_sha256 || '—'}\n新版 ${file.new_sha256 || '—'}`}>
          {file.base_sha256 ? file.base_sha256.slice(0, 7) : '0000000'} → {file.new_sha256 ? file.new_sha256.slice(0, 7) : '0000000'}
        </span>
      </div>
      {file.conflict && (
        <div className="ws-banner warn ws-diff-conflict">
          <AlertTriangle size={14} />
          <span>{file.conflict_reason || '宿主机文件在任务期间发生了变化，合入可能覆盖本地改动。'}</span>
        </div>
      )}
      <div className="ws-diff-code mono" role="region" aria-label={`${file.path} 的差异`}>
        {visible.length === 0 && <div className="ws-diff-line meta"><span className="ws-code">（无文本差异，可能是二进制文件）</span></div>}
        {visible.map((line, i) => (
          <div key={i} className={`ws-diff-line ${line.kind}`}>
            <span className="ws-ln tabular">{line.oldNo ?? ''}</span>
            <span className="ws-ln tabular">{line.newNo ?? ''}</span>
            <span className="ws-sign">{line.kind === 'add' ? '+' : line.kind === 'del' ? '−' : ''}</span>
            <span className="ws-code">{line.text || ' '}</span>
          </div>
        ))}
        {truncated && (
          <div className="ws-diff-line meta">
            <span className="ws-code">… 已截断，仅显示前 {MAX_DIFF_LINES} 行</span>
          </div>
        )}
      </div>
    </div>
  );
}

export default WorkspaceView;
