import { useEffect, useState } from 'react';
import {
  Archive,
  ArchiveRestore,
  ChevronDown,
  LogOut,
  Monitor,
  Moon,
  MoreHorizontal,
  PanelLeftClose,
  Pencil,
  Pin,
  PinOff,
  Plus,
  Search,
  Sun,
  X,
} from 'lucide-react';
import type {
  AgentId,
  AgentMeta,
  AppConfig,
  ColorSchemeMode,
  SessionSummary,
} from '../types';
import { formatRelativeTime } from '../lib/markdown';

interface SidebarProps {
  config: AppConfig | null;
  agents: AgentMeta[];
  activeAgent: AgentId;
  sessions: SessionSummary[];
  activeSessionId: string | null;
  runningIds: Set<string>;
  sessionsLoading?: boolean;
  searchQuery: string;
  filterKey: string;
  user: string;
  authMethod?: string;
  colorScheme: ColorSchemeMode;
  mobileOpen: boolean;
  onCloseMobile: () => void;
  onCollapseDesktop: () => void;
  onRefreshAgents?: () => void;
  onSwitchAgent: (id: AgentId) => void;
  onSelectSession: (sid: string) => void;
  onNewChat: () => void;
  onSearchChange: (q: string) => void;
  onFilterChange: (f: string) => void;
  onRenameSession: (sid: string, currentTitle: string) => void;
  onPinSession: (sid: string, pinned: boolean) => void;
  onArchiveSession: (sid: string, archived: boolean) => void;
  onCycleTheme: () => void;
  onOpenCmdPalette: () => void;
  onLogout: () => void;
}

export function Sidebar({
  config,
  agents,
  activeAgent,
  sessions,
  activeSessionId,
  runningIds,
  sessionsLoading = false,
  searchQuery,
  filterKey,
  user,
  authMethod,
  colorScheme,
  mobileOpen,
  onCloseMobile,
  onCollapseDesktop,
  onRefreshAgents,
  onSwitchAgent,
  onSelectSession,
  onNewChat,
  onSearchChange,
  onFilterChange,
  onRenameSession,
  onPinSession,
  onArchiveSession,
  onCycleTheme,
  onOpenCmdPalette,
  onLogout,
}: SidebarProps) {
  const [switcherOpen, setSwitcherOpen] = useState(false);
  const [switcherHint, setSwitcherHint] = useState('');
  const [menuSid, setMenuSid] = useState<string | null>(null);
  const [menuOpenUp, setMenuOpenUp] = useState(false);

  const isSingle = config?.mode === 'single';
  const sortedAgents = [...agents].sort((a, b) => {
    const ra = a.status?.ok !== false ? 0 : 1;
    const rb = b.status?.ok !== false ? 0 : 1;
    if (ra !== rb) return ra - rb;
    return (a.label || a.id).localeCompare(b.label || b.id, 'en', { sensitivity: 'base' });
  });
  const currentAgent = sortedAgents.find((a) => a.id === activeAgent) || sortedAgents[0];
  const fallbackBrand = config?.brands.find((b) => b.id === activeAgent);
  const brandIcon = currentAgent?.icon || fallbackBrand?.icon || '';
  const brandLabel = currentAgent?.label || fallbackBrand?.label || activeAgent;
  const canSwitch = !isSingle && sortedAgents.length > 1;

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target?.closest('.session-menu, .session-more-btn')) {
        setMenuSid(null);
        setMenuOpenUp(false);
      }
      if (!target?.closest('.agent-switcher-menu, .brand-btn')) {
        setSwitcherOpen(false);
        setSwitcherHint('');
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setMenuSid(null);
        setMenuOpenUp(false);
        setSwitcherOpen(false);
        setSwitcherHint('');
        if (mobileOpen) onCloseMobile();
      }
    };
    document.addEventListener('click', onDocClick);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('click', onDocClick);
      document.removeEventListener('keydown', onKey);
    };
  }, [mobileOpen, onCloseMobile]);

  const isArchivedView = filterKey === 'archived';
  const runningList = isArchivedView
    ? []
    : sessions.filter((s) => s.status === 'running' || runningIds.has(s.id));
  const normalList = isArchivedView
    ? sessions
    : sessions.filter((s) => !(s.status === 'running' || runningIds.has(s.id)));
  const hasRowActions =
    currentAgent?.capabilities.rename !== false ||
    Boolean(currentAgent?.capabilities.pin) ||
    Boolean(currentAgent?.capabilities.archive);

  const filterOptions = currentAgent?.capabilities.filters || [
    { id: 'active', label: '活跃' },
    { id: 'archived', label: '已归档' },
  ];
  const activeFilter = filterKey || filterOptions[0]?.id || 'active';

  const renderThemeIcon = () => {
    if (colorScheme === 'light') return <Sun size={16} />;
    if (colorScheme === 'dark') return <Moon size={16} />;
    return <Monitor size={16} />;
  };

  const renderRow = (s: SessionSummary) => {
    const isRunning = s.status === 'running' || runningIds.has(s.id);
    const isActive = s.id === activeSessionId;
    const cwdName = s.cwd ? s.cwd.split(/[\\/]/).filter(Boolean).pop() || s.cwd : '';
    const menuOpen = menuSid === s.id;

    return (
      <div
        key={s.id}
        className={`session-row${isActive ? ' active' : ''}`}
      >
        <button
          type="button"
          className="session-row-btn"
          onClick={() => {
            onSelectSession(s.id);
            onCloseMobile();
          }}
        >
          <div className="session-row-top">
            <span
              className={`status-dot${isRunning ? ' running' : s.status === 'error' ? ' error' : ''}`}
              aria-hidden="true"
            />
            <span className="session-title">{s.title || '(未命名会话)'}</span>
          </div>
          <div className="session-sub tabular">
            {s.pinned ? <Pin size={11} aria-label="已置顶" /> : null}
            {cwdName ? <span>{cwdName}</span> : null}
            {s.last_activity_at ? <span>· {formatRelativeTime(s.last_activity_at)}</span> : null}
          </div>
        </button>

        {hasRowActions ? (
          <button
            type="button"
            className="session-more-btn"
            aria-label="会话操作"
            aria-expanded={menuOpen}
            onClick={(e) => {
              e.stopPropagation();
              if (menuOpen) {
                setMenuSid(null);
                setMenuOpenUp(false);
                return;
              }
              const btnRect = e.currentTarget.getBoundingClientRect();
              const scrollRect = e.currentTarget.closest('.session-scroll')?.getBoundingClientRect();
              const bottomBound = scrollRect ? Math.min(scrollRect.bottom, window.innerHeight) : window.innerHeight;
              const topBound = scrollRect ? Math.max(scrollRect.top, 0) : 0;
              const spaceBelow = bottomBound - btnRect.bottom;
              const spaceAbove = btnRect.top - topBound;
              setMenuOpenUp(spaceBelow < 140 && spaceAbove > spaceBelow);
              setMenuSid(s.id);
            }}
          >
            <MoreHorizontal size={15} />
          </button>
        ) : null}

        {hasRowActions && menuOpen ? (
          <div className={`session-menu${menuOpenUp ? ' open-up' : ''}`} role="menu" onClick={(e) => e.stopPropagation()}>
            {currentAgent?.capabilities.rename !== false ? (
              <button
                type="button"
                className="menu-action"
                role="menuitem"
                onClick={() => {
                  setMenuSid(null);
                  setMenuOpenUp(false);
                  onRenameSession(s.id, s.title);
                }}
              >
                <Pencil size={14} />
                <span>重命名</span>
              </button>
            ) : null}
            {currentAgent?.capabilities.pin ? (
              <button
                type="button"
                className="menu-action"
                role="menuitem"
                onClick={() => {
                  setMenuSid(null);
                  setMenuOpenUp(false);
                  onPinSession(s.id, !s.pinned);
                }}
              >
                {s.pinned ? <PinOff size={14} /> : <Pin size={14} />}
                <span>{s.pinned ? '取消置顶' : '置顶会话'}</span>
              </button>
            ) : null}
            {currentAgent?.capabilities.archive ? (
              <button
                type="button"
                className="menu-action"
                role="menuitem"
                onClick={() => {
                  setMenuSid(null);
                  setMenuOpenUp(false);
                  onArchiveSession(s.id, !s.archived);
                }}
              >
                {s.archived ? <ArchiveRestore size={14} /> : <Archive size={14} />}
                <span>{s.archived ? '恢复会话' : '归档'}</span>
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
    );
  };

  return (
    <>
      <div
        className={`mobile-backdrop${mobileOpen ? ' open' : ''}`}
        onClick={onCloseMobile}
        aria-hidden="true"
      />
      <aside
        className={`left-sidebar${mobileOpen ? ' mobile-open' : ''}`}
        aria-label="会话导航栏"
      >
        <div className="sidebar-head">
          <button
            type="button"
            className={`brand-btn${canSwitch ? ' interactive' : ''}`}
            disabled={!canSwitch}
            onClick={() => {
              const next = !switcherOpen;
              setSwitcherOpen(next);
              setSwitcherHint('');
              if (next) onRefreshAgents?.();
            }}
            aria-expanded={canSwitch ? switcherOpen : undefined}
          >
            {brandIcon ? (
              <img
                className="brand-icon"
                src={brandIcon}
                alt=""
                width={24}
                height={24}
              />
            ) : (
              <span className="brand-icon" aria-hidden="true" />
            )}
            <span className="brand-title">{brandLabel}</span>
            {canSwitch ? <ChevronDown size={14} className="brand-caret" /> : null}
          </button>

          <button
            type="button"
            className="icon-btn"
            title="收起侧边栏"
            aria-label="收起侧边栏"
            onClick={() => {
              if (mobileOpen) onCloseMobile();
              else onCollapseDesktop();
            }}
          >
            <PanelLeftClose size={16} />
          </button>
        </div>

        {switcherOpen && canSwitch ? (
          <div className="agent-switcher-menu" role="menu">
            {sortedAgents.map((ag) => {
              const isReady = ag.status?.ok !== false;
              const unreadyLabel =
                ag.status?.cli === false
                  ? '未安装'
                  : ag.status?.logged_in === false
                    ? '未登录'
                    : '未就绪';
              const unreadyReason =
                typeof ag.status?.error === 'string' && ag.status.error
                  ? ag.status.error
                  : `${ag.label} 尚未就绪`;
              return (
                <button
                  key={ag.id}
                  type="button"
                  role="menuitem"
                  aria-disabled={!isReady}
                  title={!isReady ? unreadyReason : undefined}
                  className={`agent-option${ag.id === activeAgent ? ' active' : ''}${!isReady ? ' unavailable' : ''}`}
                  onClick={() => {
                    if (!isReady) {
                      setSwitcherHint(unreadyReason);
                      return;
                    }
                    setSwitcherHint('');
                    setSwitcherOpen(false);
                    onSwitchAgent(ag.id);
                  }}
                >
                  <img src={ag.icon} alt="" width={18} height={18} style={{ borderRadius: 4 }} />
                  <span>{ag.label}</span>
                  {!isReady ? (
                    <span className="agent-option-badge">{unreadyLabel}</span>
                  ) : ag.id === activeAgent ? (
                    <span className="agent-option-meta">当前</span>
                  ) : null}
                </button>
              );
            })}
            {switcherHint ? (
              <div className="agent-switcher-hint">{switcherHint}</div>
            ) : null}
          </div>
        ) : null}

        <div className="sidebar-actions">
          <button
            type="button"
            className="new-chat-btn"
            onClick={() => {
              onNewChat();
              onCloseMobile();
            }}
          >
            <span className="new-chat-left">
              <Plus size={15} />
              <span>新建任务</span>
            </span>
            <span className="kbd-hint">Ctrl+Alt+N</span>
          </button>

          <div className="search-box">
            <Search size={14} className="search-box-icon" />
            <input
              type="search"
              className="search-input"
              aria-label="搜索会话"
              placeholder="搜索标题或工作区..."
              value={searchQuery}
              onChange={(e) => onSearchChange(e.target.value)}
            />
            {searchQuery ? (
              <button
                type="button"
                className="search-clear"
                aria-label="清除搜索"
                onClick={() => onSearchChange('')}
              >
                <X size={13} />
              </button>
            ) : null}
          </div>
        </div>

        {(currentAgent?.capabilities.archive || currentAgent?.capabilities.filters) ? (
          <div className="filter-tabs" role="tablist" aria-label="会话筛选">
            {filterOptions.map((opt) => (
              <button
                key={opt.id}
                type="button"
                role="tab"
                aria-selected={activeFilter === opt.id}
                className={`filter-tab${activeFilter === opt.id ? ' active' : ''}`}
                onClick={() => onFilterChange(opt.id)}
              >
                {opt.label}
              </button>
            ))}
          </div>
        ) : null}

        <div className="session-scroll">
          {!isArchivedView && runningList.length > 0 ? (
            <>
              <div className="session-group-title">
                <span>正在运行</span>
                <span className="tabular">{runningList.length}</span>
              </div>
              {runningList.map(renderRow)}
            </>
          ) : null}

          <div className="session-group-title">
            <span>{isArchivedView ? '已归档' : '最近会话'}</span>
            <span className="tabular">
              {sessionsLoading && normalList.length === 0 && runningList.length === 0 ? '...' : normalList.length}
            </span>
          </div>
          {normalList.length > 0 ? (
            normalList.map(renderRow)
          ) : sessionsLoading && runningList.length === 0 ? (
            <div style={{ padding: '14px 10px', fontSize: 'var(--text-sm)', color: 'var(--fg-faint)' }}>
              加载会话中...
            </div>
          ) : (
            <div style={{ padding: '14px 10px', fontSize: 'var(--text-sm)', color: 'var(--fg-faint)' }}>
              暂无匹配会话
            </div>
          )}
        </div>

        <footer className="sidebar-footer">
          <div
            className="user-pill"
            title={
              authMethod === 'tailscale'
                ? `Tailscale 免密认证：${user || 'tailnet'}`
                : `已登录账号：${user || 'admin'}`
            }
          >
            {brandIcon ? (
              <img
                className="brand-icon"
                src={brandIcon}
                alt=""
                width={22}
                height={22}
              />
            ) : (
              <span className="brand-icon" aria-hidden="true" />
            )}
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {brandLabel}
            </span>
          </div>
          <div className="footer-tools">
            <button
              type="button"
              className="icon-btn"
              title="切换颜色主题（跟随系统 / 浅色 / 深色）"
              aria-label="切换颜色主题"
              onClick={onCycleTheme}
            >
              {renderThemeIcon()}
            </button>
            <button
              type="button"
              className="icon-btn"
              title="命令面板 (Ctrl+K)"
              aria-label="打开命令面板"
              onClick={onOpenCmdPalette}
            >
              <Search size={15} />
            </button>
            {authMethod !== 'tailscale' ? (
              <button
                type="button"
                className="icon-btn"
                title="退出登录"
                aria-label="退出登录"
                onClick={onLogout}
              >
                <LogOut size={15} />
              </button>
            ) : null}
          </div>
        </footer>
      </aside>
    </>
  );
}
