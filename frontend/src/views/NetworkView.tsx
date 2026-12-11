import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Bot,
  Check,
  CheckCircle2,
  ChevronRight,
  Code2,
  Copy,
  Download,
  Globe,
  Info,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Server,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { ConfirmPopover, GlassPopover } from '../components/GlassPopover';
import { GlassSegmented } from '../components/GlassSegmented';
import type {
  CockpitSnapshot,
  CompanionServiceConfig,
  EditableConfig,
  ProfileCatalog,
  PortConfigItem,
} from '../types/api';
import {
  buildAiConfigPrompt,
  translateGatewayState,
  validateAiConfigText,
} from '../utils/configAi';

type ConfigEditorMode = 'ai' | 'form' | 'json';

interface NetworkViewProps {
  snapshot: CockpitSnapshot;
  config: EditableConfig | null;
  catalog: ProfileCatalog | null;
  snapshotEpoch: string;
  pendingAction: string | null;
  onVerifyNetwork: () => void;
  onRestartGateway: () => void;
  onServiceAction: (id: string, action: 'inspect' | 'start' | 'stop') => void;
  onSaveConfig: (patch: Partial<EditableConfig>, message: string, epoch: string) => Promise<boolean>;
  onCopyText: (text: string, label: string) => void;
  onImportError: (message: string) => void;
}

const EDITOR_MODE_OPTIONS: ReadonlyArray<{ value: ConfigEditorMode; label: React.ReactNode }> = [
  { value: 'ai', label: <><Bot size={13} /> AI 自动填写</> },
  { value: 'form', label: <><SlidersHorizontal size={13} /> 手动表单</> },
  { value: 'json', label: <><Code2 size={13} /> 原始 JSON</> },
];

export function NetworkView({
  snapshot,
  config,
  catalog,
  snapshotEpoch,
  pendingAction,
  onVerifyNetwork,
  onRestartGateway,
  onServiceAction,
  onSaveConfig: saveConfig,
  onCopyText,
  onImportError,
}: NetworkViewProps) {
  const { network, companion_services } = snapshot;
  const onSaveConfig = (patch: Partial<EditableConfig>, message: string) => saveConfig(patch, message, snapshotEpoch);
  const sharedGateway = catalog?.warnings.includes('Restarting a shared gateway affects its profiles.');
  const lastChecked = Date.parse(network.last_checked_at);

  // Default to "AI-assisted fill" as requested
  const [restartAnchor, setRestartAnchor] = useState<HTMLButtonElement | null>(null);
  const [editorMode, setEditorMode] = useState<ConfigEditorMode>('ai');
  const [aiRawText, setAiRawText] = useState('');
  const [copiedPrompt, setCopiedPrompt] = useState(false);
  const [rawJsonText, setRawJsonText] = useState('');
  const [formDraft, setFormDraft] = useState<EditableConfig | null>(null);
  const [aiBubbleOpen, setAiBubbleOpen] = useState(false);
  const [jsonBubbleOpen, setJsonBubbleOpen] = useState(false);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const aiStatusBtnRef = useRef<HTMLButtonElement | null>(null);
  const jsonStatusBtnRef = useRef<HTMLButtonElement | null>(null);
  const lastAiInvalidKeyRef = useRef<string>('');

  useEffect(() => {
    if (!config) return;
    setFormDraft(structuredClone(config));
    setRawJsonText(JSON.stringify(config, null, 2));
  }, [config]);

  const aiValidation = useMemo(() => {
    if (!aiRawText.trim()) return null;
    return validateAiConfigText(aiRawText);
  }, [aiRawText]);

  const rawJsonValidation = useMemo(() => {
    if (!rawJsonText.trim()) return null;
    return validateAiConfigText(rawJsonText);
  }, [rawJsonText]);

  // Close bubbles cleanly when text becomes empty or tab switches
  useEffect(() => {
    if (!aiValidation) {
      setAiBubbleOpen(false);
      lastAiInvalidKeyRef.current = '';
      return;
    }
    if (!aiValidation.valid) {
      const key = aiValidation.errors.join('|');
      if (key !== lastAiInvalidKeyRef.current) {
        lastAiInvalidKeyRef.current = key;
      }
    } else {
      lastAiInvalidKeyRef.current = '';
    }
  }, [aiValidation]);

  useEffect(() => {
    setAiBubbleOpen(false);
    setJsonBubbleOpen(false);
  }, [editorMode]);

  const handleCopyPrompt = () => {
    if (!config) return;
    const prompt = buildAiConfigPrompt(config);
    onCopyText(prompt, 'AI 自动填写提示词');
    setCopiedPrompt(true);
    window.setTimeout(() => setCopiedPrompt(false), 2000);
  };

  const handleFillSample = () => {
    const sample = {
      schema_version: '1.1',
      network: {
        gateway_name: 'My-Local-Gateway',
        expected_exit_ip: '198.51.100.24',
        expected_country: 'US',
        trace_url: 'https://www.cloudflare.com/cdn-cgi/trace',
        probe_ports: [
          { id: 'socks', label: '本地网关 SOCKS', host: '127.0.0.1', port: 1080 },
          { id: 'vm_relay', label: '虚拟机隔离转发', host: '172.16.0.1', port: 8080 },
          { id: 'rdp_relay', label: '本地 RDP 转发', host: '127.0.0.1', port: 13389 },
        ],
      },
      companion_services: [
        {
          id: 'companion-egress',
          name: '伴随固定出口服务',
          description: '由 AI 自动生成的本地伴随服务示例',
          enabled: true,
          probe_host: '127.0.0.1',
          probe_port: 0,
          inspect_command: [],
          start_command: [],
          stop_command: [],
        },
      ],
    };
    setAiRawText('```json\n' + JSON.stringify(sample, null, 2) + '\n```');
    setAiBubbleOpen(true);
  };

  const handleImportFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (file.size > 1024 * 1024) {
      onImportError('导入失败：JSON 文件超过 1 MiB。');
      e.target.value = '';
      return;
    }
    const text = await file.text();
    setAiRawText(text);
    setEditorMode('ai');
    setAiBubbleOpen(true);
    e.target.value = '';
  };

  const handleExportConfig = () => {
    if (!config) return;
    const blob = new Blob([JSON.stringify(config, null, 2)], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'config.local.json';
    a.click();
    URL.revokeObjectURL(url);
  };

  const updatePort = (idx: number, patch: Partial<PortConfigItem>) => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.network.probe_ports[idx] = { ...next.network.probe_ports[idx], ...patch };
    setFormDraft(next);
  };

  const addPort = () => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.network.probe_ports.push({
      id: `port-${Date.now().toString(36).slice(-4)}`,
      label: '新转发端口',
      host: '127.0.0.1',
      port: 10808,
    });
    setFormDraft(next);
  };

  const removePort = (idx: number) => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.network.probe_ports.splice(idx, 1);
    setFormDraft(next);
  };

  const updateService = (idx: number, patch: Partial<CompanionServiceConfig>) => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.companion_services[idx] = { ...next.companion_services[idx], ...patch };
    setFormDraft(next);
  };

  const addService = () => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.companion_services.push({
      id: `svc-${Date.now().toString(36).slice(-4)}`,
      name: '新伴随服务',
      description: '本地伴随代理或守护进程',
      enabled: true,
      probe_host: '127.0.0.1',
      probe_port: 0,
      inspect_command: [],
      start_command: [],
      stop_command: [],
    });
    setFormDraft(next);
  };

  const removeService = (idx: number) => {
    if (!formDraft) return;
    const next = structuredClone(formDraft);
    next.companion_services.splice(idx, 1);
    setFormDraft(next);
  };

  const isVerifying = pendingAction === 'network_verify';
  const isRestartingGw = pendingAction === 'network_restart_gateway';
  const isSaving = pendingAction === 'save_config';

  const aiTone = !aiValidation
    ? 'idle'
    : !aiValidation.valid
      ? 'danger'
      : aiValidation.warnings.length > 0
        ? 'warn'
        : 'ok';

  return (
    <div className="view-scroll">
      {/* 1. Three-hop live egress topology */}
      <section className="glass-surface glass-card">
        <div className="card-head">
          <div>
            <div className="card-title">
              <Globe size={17} color="var(--accent)" />
              <span>三跳隔离链路与出口核验</span>
            </div>
            <div className="card-sub">
              上次核验：<span className="mono">{Number.isFinite(lastChecked) ? new Date(lastChecked).toLocaleTimeString() : '--'}</span>
            </div>
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" className="btn" onClick={onVerifyNetwork} disabled={isVerifying}>
              <RefreshCw size={14} className={isVerifying ? 'spin' : undefined} />
              <span>{isVerifying ? '核验中…' : '立即核验出口'}</span>
            </button>
            <button type="button" className="btn" onClick={(event) => {
              if (sharedGateway) setRestartAnchor(event.currentTarget);
              else onRestartGateway();
            }} disabled={isRestartingGw}>
              <RotateCcw size={14} className={isRestartingGw ? 'spin' : undefined} />
              <span>{isRestartingGw ? '重启中…' : '重启网关'}</span>
            </button>
          </div>
        </div>

        <ConfirmPopover
          open={restartAnchor !== null}
          anchorEl={restartAnchor}
          onClose={() => setRestartAnchor(null)}
          onConfirm={onRestartGateway}
          title="重启共享网关？"
          description="重启会影响使用该网关的所有工作区。"
          confirmLabel="确认重启"
          disabled={isRestartingGw}
        />
        <div className="topology-strip">
          <div className="hop-node">
            <span className="card-sub">1. 宿主机网关</span>
            <strong style={{ fontSize: 14 }}>{network.gateway_name}</strong>
            <span className={`badge ${network.gateway_state === 'online' ? 'ok' : 'danger'}`} style={{ width: 'fit-content' }}>
              <span className={`dot ${network.gateway_state === 'online' ? 'ok' : 'danger'}`} />
              {translateGatewayState(network.gateway_state)}
            </span>
          </div>

          <ArrowRight className="hop-arrow" size={18} />

          <div className="hop-node">
            <span className="card-sub">2. 隔离交换机 / 客机隧道</span>
            <strong style={{ fontSize: 14 }}>{snapshot.vm.name}</strong>
            <span className="badge info tabular" style={{ width: 'fit-content' }}>
              延迟 {network.latency_ms} ms
            </span>
          </div>

          <ArrowRight className="hop-arrow" size={18} />

          <div className="hop-node">
            <span className="card-sub">3. 核验落地出口</span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <strong className="mono" style={{ fontSize: 14 }}>
                {network.actual_exit_ip || '未配置'}
              </strong>
              {network.actual_exit_ip && (
                <button
                  type="button"
                  className="icon-btn"
                  style={{ width: 24, height: 24 }}
                  onClick={() => onCopyText(network.actual_exit_ip, '出口 IP')}
                  title="复制当前出口 IP"
                >
                  <Copy size={12} />
                </button>
              )}
            </div>
            <span className={`badge ${network.exit_verified ? 'ok' : 'danger'}`} style={{ width: 'fit-content' }}>
              <ShieldCheck size={12} />
              {network.actual_country || '--'} · {network.colo || '--'} {network.exit_verified ? '匹配预期' : '出口偏移'}
            </span>
          </div>
        </div>
      </section>

      {/* 2. Network & Environment Configurator (Defaults to AI-Assisted Fill!) */}
      <section className="glass-surface glass-card">
        <div className="card-head">
          <div>
            <div className="card-title">
              <Bot size={18} color="var(--accent)" />
              <span>网络与环境配置</span>
              <span className="badge accent">默认交给 AI 填写</span>
            </div>
            <div className="card-sub">
              自动保存至本机 <span className="mono">config.local.json</span>（已列入 <span className="mono">.gitignore</span>，绝不提交到开源仓库）
            </div>
          </div>

          <GlassSegmented
            value={editorMode}
            options={EDITOR_MODE_OPTIONS}
            onChange={setEditorMode}
            layoutId="network-editor-seg"
            ariaLabel="配置方式"
            role="tablist"
          />
        </div>

        {/* Hidden file input for .json upload */}
        <input
          ref={fileInputRef}
          type="file"
          accept=".json,application/json,text/plain"
          style={{ display: 'none' }}
          onChange={(e) => void handleImportFile(e)}
        />

        {editorMode === 'ai' && (
          <div className="kv-list">
            <div className="step-strip">
              <div className="step-pill">
                <span className="step-num">1</span>
                <span>复制带 Schema 的提示词，直接丢给 AI（如 Antigravity / GPT / Codex）</span>
              </div>
              <div className="step-pill">
                <span className="step-num">2</span>
                <span>把 AI 生成的回复整段粘进下方（自动剥离代码块并拦截明文密码）</span>
              </div>
              <div className="step-pill">
                <span className="step-num">3</span>
                <span>点击气泡核对解析摘要后，一键应用保存到本机</span>
              </div>
            </div>

            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button type="button" className="btn btn-primary" onClick={handleCopyPrompt}>
                {copiedPrompt ? <Check size={14} /> : <Copy size={14} />}
                <span>{copiedPrompt ? '已复制提示词' : '复制 AI 填写提示词'}</span>
              </button>
              <button type="button" className="btn" onClick={() => fileInputRef.current?.click()}>
                <Upload size={14} />
                <span>导入 .json 文件</span>
              </button>
              <button type="button" className="btn" onClick={handleFillSample}>
                <span>填入示例体验</span>
              </button>
              <button
                type="button"
                className="btn"
                disabled={!aiRawText}
                onClick={() => {
                  setAiRawText('');
                  setAiBubbleOpen(false);
                }}
              >
                清空
              </button>
            </div>

            <div className="field">
              <label htmlFor="ai-config-paste">粘贴 AI 输出的配置（支持整段含 ```json 代码块，支持仅局部更新 network）</label>
              <textarea
                id="ai-config-paste"
                className="glass-textarea"
                value={aiRawText}
                onChange={(e) => setAiRawText(e.target.value)}
                onPaste={() => {
                  window.setTimeout(() => setAiBubbleOpen(true), 40);
                }}
                placeholder={'{\n  "network": {\n    "gateway_name": "VM-Gateway",\n    "expected_exit_ip": "203.0.113.10",\n    "expected_country": "US"\n  }\n}'}
              />
            </div>

            {/* Fixed-height status & action bar: never pushes cards below */}
            <div className="config-status-bar">
              <div className="config-status-left">
                {!aiValidation ? (
                  <span className="config-status-hint">
                    <Info size={13} />
                    <span>粘贴 JSON 或点击“填入示例体验”，校验结果将以悬浮气泡呈现</span>
                  </span>
                ) : (
                  <>
                    <button
                      ref={aiStatusBtnRef}
                      type="button"
                      className={`badge badge-btn ${aiTone === 'idle' ? 'info' : aiTone}`}
                      aria-expanded={aiBubbleOpen}
                      aria-haspopup="dialog"
                      onClick={() => setAiBubbleOpen((v) => !v)}
                    >
                      {aiValidation.valid ? <CheckCircle2 size={13} /> : <AlertTriangle size={13} />}
                      <span>
                        {!aiValidation.valid
                          ? `校验未通过（${aiValidation.errors.length} 项）· 查看详情`
                          : aiValidation.warnings.length > 0
                            ? `校验通过（含 ${aiValidation.warnings.length} 条提示）· 查看摘要`
                            : '校验通过 · 查看摘要'}
                      </span>
                      <ChevronRight size={12} />
                    </button>
                    {aiValidation.valid && aiValidation.summary && (
                      <span className="config-status-meta mono">
                        {aiValidation.summary.gatewayName} → {aiValidation.summary.expectedExit}
                      </span>
                    )}
                  </>
                )}
              </div>

              <button
                type="button"
                className={`btn btn-sm ${aiValidation?.valid ? 'btn-primary' : ''}`}
                disabled={isSaving || !aiValidation?.valid || !aiValidation.parsed}
                onClick={() => {
                  if (!aiValidation?.parsed) return;
                  setAiBubbleOpen(false);
                  void onSaveConfig(aiValidation.parsed, '已应用 AI 生成的配置并保存至 config.local.json').then(
                    (saved) => { if (saved) setAiRawText(''); }
                  );
                }}
              >
                <Save size={13} />
                <span>{isSaving ? '保存中…' : '应用并保存配置'}</span>
              </button>
            </div>

            <GlassPopover
              open={aiBubbleOpen && aiValidation !== null}
              anchorRef={aiStatusBtnRef}
              onClose={() => setAiBubbleOpen(false)}
              align="start"
              placement="top"
              width={392}
              ariaLabel="AI 配置校验结果"
            >
              {aiValidation && (
                <>
                  <div className="card-head" style={{ gap: 8 }}>
                    <span
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        fontWeight: 650,
                        fontSize: 13,
                        color: !aiValidation.valid
                          ? 'var(--danger)'
                          : aiValidation.warnings.length > 0
                            ? 'var(--warn)'
                            : 'var(--ok)',
                      }}
                    >
                      {aiValidation.valid ? <CheckCircle2 size={14} /> : <AlertTriangle size={14} />}
                      {aiValidation.valid ? '校验通过（零明文密钥检测通过）' : '校验未通过，请让 AI 修正以下问题'}
                    </span>
                    <button
                      type="button"
                      className="icon-btn"
                      onClick={() => setAiBubbleOpen(false)}
                      aria-label="关闭校验气泡"
                    >
                      <X size={13} />
                    </button>
                  </div>

                  {!aiValidation.valid && (
                    <div className="popover-list danger">
                      {aiValidation.errors.map((err, i) => (
                        <div key={i}>• {err}</div>
                      ))}
                    </div>
                  )}

                  {aiValidation.warnings.length > 0 && (
                    <div className="popover-list warn">
                      {aiValidation.warnings.map((w, i) => (
                        <div key={i}>• 提示：{w}</div>
                      ))}
                    </div>
                  )}

                  {aiValidation.valid && aiValidation.summary && (
                    <div className="kv-list" style={{ gap: 6, fontSize: 12 }}>
                      <div className="kv-row" style={{ fontSize: 12 }}>
                        <span className="kv-key">网关名称</span>
                        <span className="kv-val">{aiValidation.summary.gatewayName}</span>
                      </div>
                      <div className="kv-row" style={{ fontSize: 12 }}>
                        <span className="kv-key">预期出口</span>
                        <span className="kv-val mono">{aiValidation.summary.expectedExit}</span>
                      </div>
                      <div className="kv-row" style={{ fontSize: 12 }}>
                        <span className="kv-key">探测端口 / 伴随服务</span>
                        <span className="kv-val tabular">
                          {aiValidation.summary.portCount} 项 / {aiValidation.summary.serviceCount} 项
                        </span>
                      </div>
                      {aiValidation.summary.rdpTarget && (
                        <div className="kv-row" style={{ fontSize: 12 }}>
                          <span className="kv-key">RDP 目标地址</span>
                          <span className="kv-val mono">{aiValidation.summary.rdpTarget}</span>
                        </div>
                      )}
                      {aiValidation.summary.credentialRef && (
                        <div className="kv-row" style={{ fontSize: 12 }}>
                          <span className="kv-key">凭据文件路径</span>
                          <span className="kv-val mono" style={{ wordBreak: 'break-all' }}>
                            {aiValidation.summary.credentialRef}
                          </span>
                        </div>
                      )}
                      {(aiValidation.summary.hasVmSection || aiValidation.summary.hasBridgeSection || (aiValidation.summary.commandCount ?? 0) > 0) && (
                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 2 }}>
                          {aiValidation.summary.hasVmSection && <span className="badge info">含虚拟机段</span>}
                          {aiValidation.summary.hasBridgeSection && <span className="badge accent">含桥接 / 套餐段</span>}
                          {(aiValidation.summary.commandCount ?? 0) > 0 && (
                            <span className="badge warn">含 {aiValidation.summary.commandCount} 组命令（需手改）</span>
                          )}
                        </div>
                      )}
                    </div>
                  )}

                  {aiValidation.valid && aiValidation.parsed && (
                    <div className="confirm-popover-actions">
                      <button type="button" className="btn btn-sm" onClick={() => setAiBubbleOpen(false)}>
                        稍后
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={isSaving}
                        onClick={() => {
                          setAiBubbleOpen(false);
                          void onSaveConfig(aiValidation.parsed!, '已应用 AI 生成的配置并保存至 config.local.json').then(
                            (saved) => { if (saved) setAiRawText(''); }
                          );
                        }}
                      >
                        <Save size={12} /> {isSaving ? '保存中…' : '立即应用'}
                      </button>
                    </div>
                  )}
                </>
              )}
            </GlassPopover>
          </div>
        )}

        {editorMode === 'form' && formDraft && (
          <div className="kv-list">
            <div className="form-grid">
              <div className="field">
                <label>网关名称</label>
                <input
                  className="glass-input"
                  value={formDraft.network.gateway_name}
                  onChange={(e) =>
                    setFormDraft({
                      ...formDraft,
                      network: { ...formDraft.network, gateway_name: e.target.value },
                    })
                  }
                />
              </div>
              <div className="field">
                <label>网关计划任务名（用于重启）</label>
                <input
                  className="glass-input mono"
                  value={formDraft.network.gateway_task_name}
                  onChange={(e) =>
                    setFormDraft({
                      ...formDraft,
                      network: { ...formDraft.network, gateway_task_name: e.target.value },
                    })
                  }
                  placeholder="留空则禁用一键重启"
                />
              </div>
              <div className="field">
                <label>预期落地出口 IPv4 / IPv6</label>
                <input
                  className="glass-input mono"
                  value={formDraft.network.expected_exit_ip}
                  onChange={(e) =>
                    setFormDraft({
                      ...formDraft,
                      network: { ...formDraft.network, expected_exit_ip: e.target.value },
                    })
                  }
                  placeholder="例如 203.0.113.10"
                />
              </div>
              <div className="field">
                <label>预期国家码</label>
                <input
                  className="glass-input mono"
                  maxLength={2}
                  value={formDraft.network.expected_country}
                  onChange={(e) =>
                    setFormDraft({
                      ...formDraft,
                      network: { ...formDraft.network, expected_country: e.target.value.toUpperCase() },
                    })
                  }
                  placeholder="US"
                />
              </div>
            </div>

            <div className="inner-tile">
              <div className="card-head">
                <span style={{ fontWeight: 620, fontSize: 13 }}>本地转发端口列表</span>
                <button type="button" className="btn btn-sm" onClick={addPort}>
                  <Plus size={12} /> 新增端口
                </button>
              </div>
              {formDraft.network.probe_ports.map((p, idx) => (
                <div key={p.id + idx} className="port-edit-row">
                  <input
                    className="glass-input"
                    value={p.label}
                    onChange={(e) => updatePort(idx, { label: e.target.value })}
                    placeholder="显示名称"
                  />
                  <input
                    className="glass-input mono"
                    value={p.host}
                    onChange={(e) => updatePort(idx, { host: e.target.value })}
                    placeholder="127.0.0.1"
                  />
                  <input
                    className="glass-input mono"
                    type="number"
                    min={1}
                    max={65535}
                    value={p.port}
                    onChange={(e) => updatePort(idx, { port: Number(e.target.value) || 0 })}
                    placeholder="端口"
                  />
                  <button
                    type="button"
                    className="icon-btn"
                    onClick={() => removePort(idx)}
                    title="删除该端口"
                  >
                    <Trash2 size={14} />
                  </button>
                </div>
              ))}
            </div>

            <div className="inner-tile">
              <div className="card-head">
                <span style={{ fontWeight: 620, fontSize: 13 }}>伴随服务插槽（Companion Services）</span>
                <button type="button" className="btn btn-sm" onClick={addService}>
                  <Plus size={12} /> 新增服务
                </button>
              </div>
              {formDraft.companion_services.length === 0 ? (
                <div className="card-sub">暂无伴随服务，可按需添加。</div>
              ) : (
                formDraft.companion_services.map((svc, idx) => (
                  <div key={svc.id + idx} className="port-edit-row">
                    <input
                      className="glass-input"
                      value={svc.name}
                      onChange={(e) => updateService(idx, { name: e.target.value })}
                      placeholder="服务名称"
                    />
                    <input
                      className="glass-input mono"
                      value={svc.probe_host}
                      onChange={(e) => updateService(idx, { probe_host: e.target.value })}
                      placeholder="127.0.0.1"
                    />
                    <input
                      className="glass-input mono"
                      type="number"
                      min={0}
                      max={65535}
                      value={svc.probe_port}
                      onChange={(e) => updateService(idx, { probe_port: Number(e.target.value) || 0 })}
                      placeholder="探测端口"
                    />
                    <button
                      type="button"
                      className="icon-btn"
                      onClick={() => removeService(idx)}
                      title="删除该服务"
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                ))
              )}
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                className="btn"
                onClick={() => config && setFormDraft(structuredClone(config))}
              >
                撤销修改
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={isSaving}
                onClick={() =>
                  void onSaveConfig(
                    {
                      network: formDraft.network,
                      companion_services: formDraft.companion_services,
                    },
                    '网络与伴随服务配置已保存'
                  )
                }
              >
                <Save size={14} />
                <span>{isSaving ? '保存中…' : '保存网络配置'}</span>
              </button>
            </div>
          </div>
        )}

        {editorMode === 'json' && (
          <div className="kv-list">
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button
                type="button"
                className="btn btn-sm"
                title={
                  snapshot.vm.policies.clipboard_enabled
                    ? '注意：当前已开启 RDP 剪贴板互通，复制后客机也可读取完整本地配置'
                    : '复制完整 JSON 配置到剪贴板'
                }
                onClick={() =>
                  onCopyText(
                    rawJsonText,
                    snapshot.vm.policies.clipboard_enabled
                      ? '完整 JSON 配置（注意：RDP 剪贴板当前已互通）'
                      : '完整 JSON 配置'
                  )
                }
              >
                <Copy size={12} /> {snapshot.vm.policies.clipboard_enabled ? '复制 JSON（互通）' : '复制 JSON'}
              </button>
              <button type="button" className="btn btn-sm" onClick={handleExportConfig}>
                <Download size={12} /> 导出 config.local.json
              </button>
            </div>
            <textarea
              className="glass-textarea"
              style={{ minHeight: 220 }}
              value={rawJsonText}
              onChange={(e) => setRawJsonText(e.target.value)}
            />

            {/* Fixed-height status & save bar for raw JSON mode */}
            <div className="config-status-bar">
              <div className="config-status-left">
                {!rawJsonValidation ? (
                  <span className="config-status-hint">
                    <Info size={13} />
                    <span>请输入合法的 JSON 配置对象</span>
                  </span>
                ) : rawJsonValidation.valid ? (
                  <span className="badge ok">
                    <CheckCircle2 size={12} /> JSON 格式有效 · 零明文密钥
                  </span>
                ) : (
                  <button
                    ref={jsonStatusBtnRef}
                    type="button"
                    className="badge badge-btn danger"
                    aria-expanded={jsonBubbleOpen}
                    aria-haspopup="dialog"
                    onClick={() => setJsonBubbleOpen((v) => !v)}
                  >
                    <AlertTriangle size={12} />
                    <span>发现 {rawJsonValidation.errors.length} 项错误 · 查看详情</span>
                    <ChevronRight size={12} />
                  </button>
                )}
              </div>

              <button
                type="button"
                className={`btn btn-sm ${rawJsonValidation?.valid ? 'btn-primary' : ''}`}
                disabled={isSaving || !rawJsonValidation?.valid}
                onClick={() =>
                  rawJsonValidation?.parsed &&
                  void onSaveConfig(rawJsonValidation.parsed, '已保存 JSON 配置')
                }
              >
                <Save size={13} />
                <span>{isSaving ? '保存中…' : '保存 JSON'}</span>
              </button>
            </div>

            <GlassPopover
              open={jsonBubbleOpen && Boolean(rawJsonValidation && !rawJsonValidation.valid)}
              anchorRef={jsonStatusBtnRef}
              onClose={() => setJsonBubbleOpen(false)}
              align="start"
              placement="top"
              width={360}
              ariaLabel="JSON 校验错误详情"
            >
              <div className="card-head" style={{ gap: 8 }}>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 650, fontSize: 13, color: 'var(--danger)' }}>
                  <AlertTriangle size={14} /> JSON 校验未通过
                </span>
                <button
                  type="button"
                  className="icon-btn"
                  onClick={() => setJsonBubbleOpen(false)}
                  aria-label="关闭错误详情"
                >
                  <X size={13} />
                </button>
              </div>
              <div className="popover-list danger">
                {rawJsonValidation?.errors.map((err, i) => (
                  <div key={i}>• {err}</div>
                ))}
              </div>
            </GlassPopover>
          </div>
        )}
      </section>

      {/* 3. Live Ports & Companion Services */}
      <div className="card-grid">
        <section className="glass-surface glass-card">
          <div className="card-head">
            <div className="card-title">
              <Server size={16} />
              <span>本地转发端口探测</span>
            </div>
            <span className="badge info tabular">{network.ports.length} 项</span>
          </div>

          <div className="kv-list">
            {network.ports.map((p) => (
              <div key={p.id} className="kv-row">
                <span className="kv-key">{p.label}</span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                  <span className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                    {p.host}:{p.port}
                  </span>
                  <span className={`badge ${p.open ? 'ok' : 'danger'}`}>
                    <span className={`dot ${p.open ? 'ok' : 'danger'}`} />
                    {p.open ? '监听中' : '断开'}
                  </span>
                </span>
              </div>
            ))}
          </div>
        </section>

        <section className="glass-surface glass-card">
          <div className="card-head">
            <div>
              <div className="card-title">
                <ShieldCheck size={16} />
                <span>伴随服务实时状态</span>
              </div>
              <div className="card-sub">按本机配置动态挂载</div>
            </div>
          </div>

          {companion_services.length === 0 ? (
            <div className="card-sub">当前未配置伴随服务，可在上方“网络与环境配置”中添加。</div>
          ) : (
            <div className="kv-list">
              {companion_services.map((svc) => (
                <div key={svc.id} className="inner-tile">
                  <div className="card-head">
                    <div>
                      <div style={{ fontWeight: 620, fontSize: 13.5 }}>{svc.name}</div>
                      <div className="card-sub">{svc.summary || svc.description}</div>
                    </div>
                    <span className={`badge ${svc.healthy ? 'ok' : svc.running ? 'warn' : 'danger'}`}>
                      <span className={`dot ${svc.healthy ? 'ok' : svc.running ? 'warn' : 'danger'}`} />
                      {svc.healthy ? '健康' : svc.running ? '运行中' : '已停止'}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => onServiceAction(svc.id, 'inspect')}
                      disabled={pendingAction === `service:${svc.id}:inspect`}
                    >
                      <RefreshCw size={12} className={pendingAction === `service:${svc.id}:inspect` ? 'spin' : undefined} /> 巡检
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => onServiceAction(svc.id, 'start')}
                      disabled={pendingAction === `service:${svc.id}:start`}
                    >
                      <Play size={12} /> 启动
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm btn-danger"
                      onClick={() => onServiceAction(svc.id, 'stop')}
                      disabled={pendingAction === `service:${svc.id}:stop`}
                    >
                      <Square size={12} /> 停止
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
