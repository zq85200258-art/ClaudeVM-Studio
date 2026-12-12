import { useEffect, useRef, useState } from 'react';
import { elapsedSeconds, remainingSeconds } from '../services/bridge';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronRight,
  Copy,
  Infinity as InfinityIcon,
  RefreshCw,
  RotateCcw,
  Shield,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import { motion } from 'motion/react';
import { ConfirmPopover, GlassPopover } from '../components/GlassPopover';
import { THINKING_EFFORTS, type CockpitSnapshot, type PlanSettingsPayload, type ThinkingEffort } from '../types/api';
import {
  formatElapsedCompact,
  formatQuotaSourceKind,
  formatResetCountdown,
  formatSampleAge,
  isSampleStale,
  translateBridgeError,
} from '../utils/configAi';
import { SPRING_SURFACE } from '../utils/springs';

interface BridgeViewProps {
  snapshot: CockpitSnapshot;
  now: number;
  pendingAction: string | null;
  onResetBreaker: () => void;
  onResetSession: (slug: string) => void;
  onRestartDaemon: () => void;
  onRefreshQuota: () => void;
  onUpdatePlanSettings: (payload: PlanSettingsPayload) => void;
  onCopyText: (text: string, label: string) => void;
}

const PLAN_PRESETS: Array<{ label: string; has5h: boolean; hasWeekly: boolean; hasOpus: boolean }> = [
  { label: 'Claude Pro', has5h: true, hasWeekly: true, hasOpus: false },
  { label: 'Claude Max 5x', has5h: true, hasWeekly: true, hasOpus: true },
  { label: 'Claude Max 20x', has5h: true, hasWeekly: true, hasOpus: true },
  { label: '无 5 小时限制账号', has5h: false, hasWeekly: true, hasOpus: false },
];

export function BridgeView({
  snapshot,
  now,
  pendingAction,
  onResetBreaker,
  onResetSession,
  onRestartDaemon,
  onRefreshQuota,
  onUpdatePlanSettings,
  onCopyText,
}: BridgeViewProps) {
  const { bridge } = snapshot;
  const { quota } = bridge;
  const guard = quota.local_guard;
  const cooldown = remainingSeconds(guard.cooldown_until, guard.cooldown_remaining_sec, now);
  const heartbeatAge = elapsedSeconds(bridge.heartbeat_at, bridge.heartbeat_age_sec, now);
  const daemonOnline = bridge.daemon_healthy && !bridge.daemon_stale;
  const daemonBusy =
    !bridge.daemon_stale &&
    ((bridge.queues?.running ?? 0) > 0 || Boolean(bridge.active_job_id));
  const isSwitchingProfile = pendingAction === 'switch_profile';
  const bridgeErrorText = translateBridgeError(bridge.last_error);

  const [showPlanConfig, setShowPlanConfig] = useState(false);
  const [confirmClearAll, setConfirmClearAll] = useState(false);
  const [showBreakerDetail, setShowBreakerDetail] = useState(false);

  const planBtnRef = useRef<HTMLButtonElement | null>(null);
  const clearAllBtnRef = useRef<HTMLButtonElement | null>(null);
  const breakerBadgeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!bridge.circuit_breaker.tripped && showBreakerDetail) {
      setShowBreakerDetail(false);
    }
  }, [bridge.circuit_breaker.tripped, showBreakerDetail]);

  useEffect(() => {
    if (bridge.sessions.length === 0 && confirmClearAll) {
      setConfirmClearAll(false);
    }
  }, [bridge.sessions.length, confirmClearAll]);

  const gaugeTone = (pct: number) => (pct >= 85 ? 'danger' : pct >= 60 ? 'warn' : 'ok');

  const sourceKindText = quota.source === 'official_sync' ? formatQuotaSourceKind(quota.source_kind) : '';
  const sourceLabel =
    quota.source === 'official_sync'
      ? sourceKindText
        ? `官方同步 · ${sourceKindText}`
        : '官方同步'
      : quota.source === 'manual'
        ? '手动校准'
        : '本地桥接统计';
  const sampleAgeText = quota.source === 'official_sync' ? formatSampleAge(quota.sampled_at) : '';
  const sampleStale = quota.source === 'official_sync' && isSampleStale(quota.sampled_at, 15);
  const overallFresh =
    quota.source === 'official_sync' &&
    Boolean(quota.sampled_at) &&
    !sampleStale;
  const fiveHourStaleHint =
    overallFresh &&
    Boolean(quota.five_hour.sampled_at) &&
    isSampleStale(quota.five_hour.sampled_at, 15)
      ? formatSampleAge(quota.five_hour.sampled_at)
      : '';
  const weeklyStaleHint =
    overallFresh &&
    Boolean(quota.weekly.sampled_at) &&
    isSampleStale(quota.weekly.sampled_at, 15)
      ? formatSampleAge(quota.weekly.sampled_at)
      : '';

  const effortSource = { bridge: '桥接配置', studio: '仅 Studio', unavailable: '桥接配置不可用' }[bridge.effort_source];
  const effortLabel = '默认思考强度（' + effortSource + '）';
  const canEditEffort = bridge.effort_source === 'studio' || (bridge.effort_source === 'bridge' && !!bridge.effort_revision);
  const applyPlanPatch = (patch: Partial<Extract<PlanSettingsPayload, { plan_label: string }>>) => {
    onUpdatePlanSettings({
      plan_label: patch.plan_label ?? quota.plan_label,
      has_five_hour_limit: patch.has_five_hour_limit ?? quota.five_hour.enabled,
      has_weekly_limit: patch.has_weekly_limit ?? quota.weekly.enabled,
      has_weekly_opus_limit: patch.has_weekly_opus_limit ?? quota.weekly.opus_enabled,
    });
  };

  return (
    <div className="view-scroll">
      {/* 1. Official Claude Subscription Quota (5-hour optional + Weekly) */}
      <section className="glass-surface glass-card">
        <div className="card-head">
          <div>
            <div className="card-title">
              <Sparkles size={17} color="var(--accent)" />
              <span>官方套餐额度（{quota.plan_label}）</span>
              <span className={`badge ${quota.source === 'official_sync' ? 'ok' : 'info'}`}>{sourceLabel}</span>
              {sampleAgeText && (
                <span
                  className={`badge ${sampleStale ? 'warn' : 'info'} tabular`}
                  title={
                    sampleStale
                      ? '缓存已超过 15 分钟未更新：仅被动读取客机 Claude Desktop / Claude Code 原生落盘数据，零额外 API 请求'
                      : '被动读取客机原生落盘数据，零额外 API 请求'
                  }
                >
                  {sampleStale ? `偏旧 · ${sampleAgeText}` : sampleAgeText}
                </span>
              )}
            </div>
            <div className="card-sub">
              被动合并客机原生 5 小时与每周额度缓存（零额外接口请求；未落盘前可能略滞后于网页或桌面端即时数值）。
            </div>
          </div>

          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
            <button
              type="button"
              className="btn btn-sm"
              disabled={pendingAction === 'bridge_refresh_quota' || isSwitchingProfile}
              onClick={onRefreshQuota}
              title="触发桥接守护进程立即复读客机本地原生额度缓存"
            >
              <RefreshCw size={13} className={pendingAction === 'bridge_refresh_quota' ? 'spin' : undefined} />
              <span>刷新额度</span>
            </button>
            <button
              ref={planBtnRef}
              type="button"
              className={`btn btn-sm ${showPlanConfig ? 'btn-active-icon' : ''}`}
              aria-expanded={showPlanConfig}
              aria-haspopup="dialog"
              disabled={isSwitchingProfile}
              onClick={() => setShowPlanConfig((v) => !v)}
            >
              <SlidersHorizontal size={13} />
              <span>调整套餐规则</span>
            </button>
          </div>
        </div>

        <GlassPopover
          open={showPlanConfig}
          anchorRef={planBtnRef}
          onClose={() => setShowPlanConfig(false)}
          align="end"
          width={376}
          ariaLabel="调整官方套餐规则"
        >
          <div className="card-head" style={{ gap: 8 }}>
            <div style={{ display: 'inline-flex', alignItems: 'center', gap: 7, fontWeight: 660, fontSize: 13.5 }}>
              <SlidersHorizontal size={14} color="var(--accent)" />
              <span>官方套餐规则</span>
            </div>
            <button
              type="button"
              className="icon-btn"
              onClick={() => setShowPlanConfig(false)}
              aria-label="关闭套餐规则气泡"
            >
              <X size={14} />
            </button>
          </div>

          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {PLAN_PRESETS.map((p) => (
              <button
                key={p.label}
                type="button"
                className={`btn btn-sm ${quota.plan_label === p.label ? 'btn-primary' : ''}`}
                disabled={pendingAction === 'bridge_update_plan_settings' || isSwitchingProfile}
                onClick={() =>
                  applyPlanPatch({
                    plan_label: p.label,
                    has_five_hour_limit: p.has5h,
                    has_weekly_limit: p.hasWeekly,
                    has_weekly_opus_limit: p.hasOpus,
                  })
                }
              >
                {p.label}
              </button>
            ))}
          </div>

          <div className="divider-line" />

          <div className="kv-list">
            <label className="kv-row">
              <span className="kv-key">{effortLabel}{canEditEffort ? '' : '（只读）'}</span>
              <select
                className="btn btn-sm"
                value={bridge.default_effort}
                disabled={!canEditEffort || pendingAction === 'bridge_update_plan_settings' || isSwitchingProfile}
                onChange={(event) => onUpdatePlanSettings({
                  default_effort: event.target.value as ThinkingEffort,
                  ...(bridge.effort_revision ? { effort_revision: bridge.effort_revision } : {}),
                })}
              >
                {THINKING_EFFORTS.map((effort) => <option key={effort} value={effort}>{effort}</option>)}
              </select>
            </label>
            <div className="kv-row">
              <div>
                <div style={{ fontWeight: 600, fontSize: 12.5 }}>启用 5 小时滚动限制显示</div>
                <div className="card-sub" style={{ fontSize: 11.5 }}>无 5 小时限制的账号关闭此项即可只看周限额</div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={quota.five_hour.enabled}
                className={`ios-switch ${quota.five_hour.enabled ? 'on' : ''}`}
                disabled={pendingAction === 'bridge_update_plan_settings' || isSwitchingProfile}
                onClick={() => applyPlanPatch({ has_five_hour_limit: !quota.five_hour.enabled })}
              />
            </div>

            <div className="kv-row">
              <div>
                <div style={{ fontWeight: 600, fontSize: 12.5 }}>启用每周总限额显示</div>
                <div className="card-sub" style={{ fontSize: 11.5 }}>7 天滚动 / 周期总额度与重置倒计时</div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={quota.weekly.enabled}
                className={`ios-switch ${quota.weekly.enabled ? 'on' : ''}`}
                disabled={pendingAction === 'bridge_update_plan_settings' || isSwitchingProfile}
                onClick={() => applyPlanPatch({ has_weekly_limit: !quota.weekly.enabled })}
              />
            </div>

            <div className="kv-row">
              <div>
                <div style={{ fontWeight: 600, fontSize: 12.5 }}>显示 Opus 独立周占比</div>
                <div className="card-sub" style={{ fontSize: 11.5 }}>区分 Opus 与全模型周额度时开启</div>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={quota.weekly.opus_enabled}
                className={`ios-switch ${quota.weekly.opus_enabled ? 'on' : ''}`}
                disabled={pendingAction === 'bridge_update_plan_settings' || isSwitchingProfile}
                onClick={() => applyPlanPatch({ has_weekly_opus_limit: !quota.weekly.opus_enabled })}
              />
            </div>
          </div>
        </GlassPopover>

        <div className="card-grid">
          {/* 5-Hour Rolling Window Card */}
          <div className="inner-tile">
            <div className="card-head">
              <span style={{ fontWeight: 650, fontSize: 13.5 }}>5 小时滚动限额</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                {quota.five_hour.enabled && fiveHourStaleHint && (
                  <span
                    className="badge warn tabular"
                    title="该窗口采样时间早于整体额度同步时间，可能尚未被最新落盘刷新"
                  >
                    窗口采样 · {fiveHourStaleHint}
                  </span>
                )}
                {quota.five_hour.enabled ? (
                  <span className="badge accent tabular">
                    {quota.five_hour.used_percent !== null ? `已用 ${quota.five_hour.used_percent}%` : '未同步百分比'}
                  </span>
                ) : (
                  <span className="badge ok">
                    <InfinityIcon size={13} /> 无 5 小时限制
                  </span>
                )}
              </span>
            </div>

            {quota.five_hour.enabled ? (
              <>
                {quota.five_hour.used_percent !== null ? (
                  <div className="gauge-track">
                    <motion.div
                      className={`gauge-fill ${gaugeTone(quota.five_hour.used_percent)}`}
                      initial={false}
                      animate={{ width: `${Math.min(100, Math.max(0, quota.five_hour.used_percent))}%` }}
                      transition={SPRING_SURFACE}
                    />
                  </div>
                ) : (
                  <div className="card-sub">
                    当前暂无 5 小时有效百分比（打开客机桌面端后会自动被动同步本地缓存），先展示本地 5h 调用计数。
                  </div>
                )}
                <div className="kv-row" style={{ fontSize: 12 }}>
                  <span className="kv-key">
                    {formatResetCountdown(quota.five_hour.resets_at, quota.source === 'official_sync')}
                  </span>
                  <span className="tabular" style={{ color: 'var(--text-secondary)' }}>
                    近 5h 本地调用 {quota.five_hour.calls_count} 次
                  </span>
                </div>
              </>
            ) : (
              <div className="card-sub">
                已标记为无 5 小时窗口限制账号（近 5h 本地桥接调用 <strong className="tabular">{quota.five_hour.calls_count}</strong> 次，仅作参考）。
              </div>
            )}
          </div>

          {/* Weekly Limit Card */}
          <div className="inner-tile">
            <div className="card-head">
              <span style={{ fontWeight: 650, fontSize: 13.5 }}>每周总额度（7 天）</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                {quota.weekly.enabled && weeklyStaleHint && (
                  <span
                    className="badge warn tabular"
                    title="该窗口采样时间早于整体额度同步时间，可能尚未被最新落盘刷新"
                  >
                    窗口采样 · {weeklyStaleHint}
                  </span>
                )}
                {quota.weekly.enabled ? (
                  <span className="badge info tabular">
                    {quota.weekly.used_percent !== null ? `已用 ${quota.weekly.used_percent}%` : '未同步百分比'}
                  </span>
                ) : (
                  <span className="badge ok">
                    <InfinityIcon size={13} /> 未启用周限制
                  </span>
                )}
              </span>
            </div>

            {quota.weekly.enabled ? (
              <>
                {quota.weekly.used_percent !== null ? (
                  <div className="gauge-track">
                    <motion.div
                      className={`gauge-fill ${gaugeTone(quota.weekly.used_percent)}`}
                      initial={false}
                      animate={{ width: `${Math.min(100, Math.max(0, quota.weekly.used_percent))}%` }}
                      transition={SPRING_SURFACE}
                    />
                  </div>
                ) : (
                  <div className="card-sub">
                    打开客机桌面端后会自动被动同步本地周额度缓存，当前仅记录本地 7 天桥接调用次数。
                  </div>
                )}

                {quota.weekly.opus_enabled && (
                  <div style={{ marginTop: 4 }}>
                    <div className="kv-row" style={{ fontSize: 12, marginBottom: 4 }}>
                      <span className="kv-key">其中 Opus 独立周占比</span>
                      <span className="tabular" style={{ fontWeight: 600 }}>
                        {quota.weekly.opus_used_percent !== null ? `${quota.weekly.opus_used_percent}%` : '待同步'}
                      </span>
                    </div>
                    {quota.weekly.opus_used_percent !== null && (
                      <div className="gauge-track" style={{ height: 6 }}>
                        <motion.div
                          className={`gauge-fill ${gaugeTone(quota.weekly.opus_used_percent)}`}
                          initial={false}
                          animate={{ width: `${Math.min(100, Math.max(0, quota.weekly.opus_used_percent))}%` }}
                          transition={SPRING_SURFACE}
                        />
                      </div>
                    )}
                  </div>
                )}

                <div className="kv-row" style={{ fontSize: 12 }}>
                  <span className="kv-key">
                    {formatResetCountdown(quota.weekly.resets_at, quota.source === 'official_sync')}
                  </span>
                  <span className="tabular" style={{ color: 'var(--text-secondary)' }}>
                    近 7 天本地调用 {quota.weekly.calls_count} 次
                  </span>
                </div>
              </>
            ) : (
              <div className="card-sub">近 7 天本地调用 {quota.weekly.calls_count} 次。</div>
            )}
          </div>
        </div>
      </section>

      {/* 2. Daemon Status & Separated Local Bridge Guard */}
      <div className="card-grid">
        <section className="glass-surface glass-card">
          <div className="card-head">
            <div className="card-title">
              <Activity size={17} color="var(--accent)" />
              <span>VMBus 守护进程与登录态</span>
              {daemonBusy && (
                <span
                  className="badge warn"
                  title="有桥接任务正在执行，完成后才可重启守护"
                >
                  任务执行中{bridge.active_job_stage ? ` · ${bridge.active_job_stage}` : ''}
                </span>
              )}
            </div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={onRestartDaemon}
              disabled={pendingAction === 'bridge_restart_daemon' || daemonBusy || isSwitchingProfile}
              title={daemonBusy ? '有桥接任务正在执行，完成后才可重启守护' : '重启 VMBus 桥接守护进程'}
            >
              <RotateCcw size={13} className={pendingAction === 'bridge_restart_daemon' ? 'spin' : undefined} />
              <span>重启守护</span>
            </button>
          </div>

          <div className="kv-list">
            <div className="kv-row">
              <span className="kv-key">守护进程心跳</span>
              <span className={`badge ${daemonOnline ? 'ok' : 'danger'} tabular`}>
                {daemonOnline
                  ? `在线 · ${formatElapsedCompact(heartbeatAge)} 前`
                  : bridge.heartbeat_at
                    ? `心跳超时 · ${formatElapsedCompact(heartbeatAge)} 前`
                    : '未运行'}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">客机 Claude Code</span>
              <span className={`badge ${bridge.guest_claude_logged_in ? 'ok' : 'warn'}`}>
                {bridge.guest_claude_logged_in ? '已登录 OAuth' : '需进客机登录'}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">默认路由模型</span>
              <span className="badge accent">
                <Sparkles size={12} />
                {bridge.default_model.toUpperCase()} · {bridge.effort_source === 'unavailable' ? effortSource : bridge.default_effort + ' · ' + effortSource}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">客机核验出口</span>
              <span className="kv-val mono">{bridge.guest_exit_ip || '--'}</span>
            </div>
            <div className="kv-row">
              <span className="kv-key">任务队列（排队 / 执行 / 已完）</span>
              <span className="kv-val tabular">
                {bridge.queues.queued} / {bridge.queues.running} / {bridge.queues.completed}
              </span>
            </div>
          </div>

          {bridgeErrorText && (
            <div className={`bridge-diagnostic-banner ${daemonOnline ? 'warn' : 'danger'}`} role="status">
              <AlertTriangle size={14} className="bridge-diagnostic-icon" />
              <span>最近诊断：{bridgeErrorText}</span>
            </div>
          )}
        </section>

        <section className="glass-surface glass-card">
          <div className="card-head">
            <div>
              <div className="card-title">
                <Shield size={17} color="var(--ok-dot)" />
                <span>本地防突发保护（非官方限额）</span>
              </div>
              <div className="card-sub">仅用于防止脚本异常连发，与官方套餐额度独立</div>
            </div>
            {bridge.circuit_breaker.tripped ? (
              <button
                type="button"
                className="btn btn-sm btn-danger"
                onClick={onResetBreaker}
                disabled={pendingAction === 'bridge_reset_breaker' || isSwitchingProfile}
              >
                <RotateCcw size={13} /> 复位熔断器
              </button>
            ) : (
              <span className="badge ok">
                <CheckCircle2 size={13} /> 正常放行
              </span>
            )}
          </div>

          <div className="kv-list">
            <div className="kv-row">
              <span className="kv-key">请求最小随机冷却</span>
              <span className="kv-val tabular">
                {quota.local_guard.cooldown_min_sec === quota.local_guard.cooldown_max_sec
                  ? `${quota.local_guard.cooldown_min_sec} 秒`
                  : `${quota.local_guard.cooldown_min_sec}–${quota.local_guard.cooldown_max_sec} 秒`}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">当前冷却状态</span>
              <span className="badge ok tabular">
                {cooldown > 0
                  ? `冷却中 ${cooldown}s`
                  : '立即可调用'}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">零中文 / 密钥死闸</span>
              <span className="badge ok">已强制开启</span>
            </div>
            <div className="kv-row">
              <span className="kv-key">熔断保护状态</span>
              {bridge.circuit_breaker.tripped ? (
                <button
                  ref={breakerBadgeRef}
                  type="button"
                  className="badge badge-btn danger"
                  aria-expanded={showBreakerDetail}
                  aria-haspopup="dialog"
                  onClick={() => setShowBreakerDetail((v) => !v)}
                >
                  <AlertTriangle size={12} />
                  <span>已触发 · 查看原因</span>
                  <ChevronRight size={12} />
                </button>
              ) : (
                <span className="badge ok">
                  <CheckCircle2 size={12} /> 未触发
                </span>
              )}
            </div>
          </div>

          <GlassPopover
            open={bridge.circuit_breaker.tripped && showBreakerDetail}
            anchorRef={breakerBadgeRef}
            onClose={() => setShowBreakerDetail(false)}
            align="end"
            width={308}
            ariaLabel="熔断器触发原因"
          >
            <div className="card-head" style={{ gap: 8 }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 650, fontSize: 13, color: 'var(--danger)' }}>
                <AlertTriangle size={14} /> 已触发本地熔断
              </span>
              <button
                type="button"
                className="icon-btn"
                onClick={() => setShowBreakerDetail(false)}
                aria-label="关闭熔断原因"
              >
                <X size={13} />
              </button>
            </div>
            <div className="card-sub">
              原因：{bridge.circuit_breaker.reason || '账号鉴权或限流（本地已暂停自动放行）'}
            </div>
            {bridge.circuit_breaker.until && (
              <div className="card-sub mono" style={{ fontSize: 11.5 }}>
                预计解除：{bridge.circuit_breaker.until}
              </div>
            )}
            <div className="confirm-popover-actions">
              <button type="button" className="btn btn-sm" onClick={() => setShowBreakerDetail(false)}>
                关闭
              </button>
              <button
                type="button"
                className="btn btn-sm btn-danger-solid"
                disabled={pendingAction === 'bridge_reset_breaker' || isSwitchingProfile}
                onClick={() => {
                  setShowBreakerDetail(false);
                  onResetBreaker();
                }}
              >
                <RotateCcw size={12} /> 立即复位
              </button>
            </div>
          </GlassPopover>
        </section>
      </div>

      {/* 3. Active Sessions */}
      <section className="glass-surface glass-card">
        <div className="card-head">
          <div>
            <div className="card-title">活跃项目会话（Sessions）</div>
            <div className="card-sub">自动按项目复用上下文，需要开全新对话时可重置对应会话</div>
          </div>

          {bridge.sessions.length > 0 && (
            <button
              ref={clearAllBtnRef}
              type="button"
              className={`btn btn-sm btn-danger ${confirmClearAll ? 'btn-active-danger' : ''}`}
              aria-expanded={confirmClearAll}
              aria-haspopup="dialog"
              disabled={isSwitchingProfile}
              onClick={() => setConfirmClearAll((v) => !v)}
            >
              <Trash2 size={13} /> 清空全部会话
            </button>
          )}
        </div>

        <ConfirmPopover
          open={confirmClearAll && bridge.sessions.length > 0}
          anchorRef={clearAllBtnRef}
          onClose={() => setConfirmClearAll(false)}
          onConfirm={() => onResetSession('*')}
          title={`清空全部 ${bridge.sessions.length} 个会话？`}
          description="清空后下次调用将重新建立全新上下文，不会影响客机内的文件。"
          confirmLabel="确认清空"
          cancelLabel="取消"
          tone="danger"
          align="end"
          placement="top"
          width={272}
          disabled={isSwitchingProfile}
        />

        {bridge.sessions.length === 0 ? (
          <div className="card-sub">暂无保存的会话记录。</div>
        ) : (
          <div className="kv-list">
            {bridge.sessions.map((s) => (
              <div key={s.slug} className="inner-tile" style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }}>
                <div>
                  <div style={{ fontWeight: 620, fontSize: 13.5 }}>{s.slug}</div>
                  <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <span className="mono card-sub">{s.session_id}</span>
                    <button
                      type="button"
                      className="icon-btn"
                      style={{ width: 22, height: 22 }}
                      onClick={() => onCopyText(s.session_id, '会话 UUID')}
                      title="复制会话 UUID"
                    >
                      <Copy size={11} />
                    </button>
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => onResetSession(s.slug)}
                  disabled={pendingAction === `session:${s.slug}` || isSwitchingProfile}
                >
                  重置
                </button>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
