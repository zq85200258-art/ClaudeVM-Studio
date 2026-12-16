import {
  Activity,
  Cpu,
  FolderCode,
  Globe,
  Monitor,
  PanelLeftClose,
  PanelLeftOpen,
  Settings,
} from 'lucide-react';
import { motion } from 'motion/react';
import type { CockpitSnapshot, NavTab, ProfileCatalog, TransportKind, WorkspaceActivity } from '../types/api';
import { SPRING_PILL } from '../utils/springs';

interface GlassSidebarProps {
  activeTab: NavTab;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onSelectTab: (tab: NavTab) => void;
  snapshot: CockpitSnapshot;
  transport: TransportKind;
  catalog: ProfileCatalog | null;
  switching: boolean;
  onSwitch: (id: string) => void;
  workspaceActivity?: WorkspaceActivity;
}

const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof Monitor }> = [
  { id: 'desktop', label: '远程桌面', icon: Monitor },
  { id: 'workspace', label: '工作台', icon: FolderCode },
  { id: 'network', label: '网络与配置', icon: Globe },
  { id: 'bridge', label: 'Claude 桥接', icon: Activity },
  { id: 'settings', label: '虚拟机设置', icon: Settings },
];

export function GlassSidebar({
  activeTab,
  collapsed,
  onToggleCollapse,
  onSelectTab,
  snapshot,
  transport,
  catalog,
  switching,
  onSwitch,
  workspaceActivity,
}: GlassSidebarProps) {
  const activeProfileName = catalog?.profiles.find(({ id }) => id === catalog.active_profile_id)?.profile_name;
  const ramGb = (snapshot.vm.memory_assigned_mb / 1024).toFixed(1);
  const maxGb = (snapshot.vm.memory_max_mb / 1024).toFixed(0);
  const hostFreeGb = (snapshot.vm.host_ram_free_mb / 1024).toFixed(1);

  return (
    <aside className={`glass-surface sidebar ${collapsed ? 'collapsed' : ''}`}>
      <div className="brand-header" style={collapsed ? { justifyContent: 'center', flexDirection: 'column' } : undefined}>
        <div className="brand-left">
          <div className="brand-orb brand-orb-img" title="ClaudeVM Studio">
            <img src="./app-icon.png" alt="ClaudeVM Studio" className="brand-icon-img" draggable={false} />
          </div>
          {!collapsed && (
            <div style={{ minWidth: 0 }}>
              <div className="brand-title">ClaudeVM Studio</div>
              <div className="brand-sub">液态玻璃控制台</div>
            </div>
          )}
        </div>
        <button
          type="button"
          className="icon-btn"
          onClick={onToggleCollapse}
          title={collapsed ? '展开侧边栏' : '收起侧边栏（扩大桌面视口）'}
          aria-label={collapsed ? '展开侧边栏' : '收起侧边栏'}
        >
          {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
        </button>
      </div>

      {catalog?.schema_version === '2.0' && (
        <select
          className="profile-selector"
          aria-label="当前工作区"
          title={activeProfileName ?? '切换工作区'}
          value={catalog.active_profile_id}
          disabled={switching || catalog.profiles.length < 2}
          onChange={(event) => onSwitch(event.target.value)}
        >
          {catalog.profiles.map((profile) => (
            <option key={profile.id} value={profile.id}>
              {profile.profile_name}
            </option>
          ))}
        </select>
      )}

      <nav className="nav-list" aria-label="主导航">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const isActive = activeTab === item.id;
          const wsRunning = item.id === 'workspace' && Boolean(workspaceActivity?.running);
          const wsPending = item.id === 'workspace' ? Math.max(0, workspaceActivity?.pending ?? 0) : 0;
          const activityTitle = wsRunning
            ? '工作台任务执行中'
            : wsPending > 0
              ? `${wsPending} 个改动待审核合入`
              : undefined;
          return (
            <motion.button
              key={item.id}
              type="button"
              className={`nav-item ${isActive ? 'active' : ''}`}
              onClick={() => onSelectTab(item.id)}
              title={collapsed ? (activityTitle ? `${item.label} · ${activityTitle}` : item.label) : activityTitle}
              aria-current={isActive ? 'page' : undefined}
              whileTap={{ scale: 0.975 }}
              transition={SPRING_PILL}
            >
              {isActive && (
                <motion.span
                  layoutId="sidebar-active-pill"
                  className="nav-active-pill"
                  transition={SPRING_PILL}
                  aria-hidden="true"
                />
              )}
              <span className="nav-item-content nav-icon-wrap">
                <Icon size={18} strokeWidth={2} style={{ flexShrink: 0 }} />
                {(wsRunning || wsPending > 0) && (
                  <span
                    className={`nav-badge-dot ${wsRunning ? 'running' : 'pending'}`}
                    aria-label={activityTitle}
                  />
                )}
              </span>
              {!collapsed && <span className="nav-item-content">{item.label}</span>}
              {!collapsed && wsPending > 0 && (
                <span className="nav-item-content nav-count tabular" aria-hidden="true">
                  {wsPending > 99 ? '99+' : wsPending}
                </span>
              )}
            </motion.button>
          );
        })}
      </nav>

      {!collapsed ? (
        <div className="sidebar-footer">
          <div className="sidebar-metric-row">
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
              <Cpu size={13} /> 客机内存
            </span>
            <span className="tabular" style={{ fontWeight: 650 }}>
              {ramGb} / {maxGb} GB
            </span>
          </div>
          <div className="sidebar-metric-row">
            <span>宿主机可用</span>
            <span className="tabular">{hostFreeGb} GB</span>
          </div>
          <div className="sidebar-metric-row">
            <span>连接通道</span>
            <span className={`badge ${transport === 'pywebview' ? 'ok' : transport === 'http' ? 'info' : 'accent'}`}>
              {transport === 'pywebview'
                ? snapshot.mode === 'mock'
                  ? '桌面试看'
                  : '桌面直连'
                : transport === 'http'
                  ? 'HTTP 调试'
                  : 'Mock 预览'}
            </span>
          </div>
        </div>
      ) : (
        <div className="sidebar-footer" style={{ alignItems: 'center', padding: '8px 4px' }} title={`客机内存 ${ramGb}/${maxGb} GB`}>
          <Cpu size={14} color="var(--text-secondary)" />
          <span className="tabular" style={{ fontSize: 10.5, fontWeight: 650 }}>
            {ramGb}G
          </span>
        </div>
      )}
    </aside>
  );
}
