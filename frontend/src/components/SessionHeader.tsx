import { Bell, BellOff, FolderTree, GitBranch, Menu, PanelLeftOpen, RefreshCw, Square, WifiOff } from 'lucide-react';
import type { SessionDetail, SseConnectionState } from '../types';

interface SessionHeaderProps {
  title: string;
  session: SessionDetail | null;
  isRunning: boolean;
  changedCount: number;
  drawerOpen: boolean;
  sidebarCollapsed: boolean;
  connectionState: SseConnectionState;
  alertsEnabled: boolean;
  onReconnect: () => void;
  onToggleAlerts: () => void;
  onOpenMobileSidebar: () => void;
  onExpandDesktopSidebar: () => void;
  onToggleDrawer: () => void;
  onAbort: () => void;
}

export function SessionHeader({
  title,
  session,
  isRunning,
  changedCount,
  drawerOpen,
  sidebarCollapsed,
  connectionState,
  alertsEnabled,
  onReconnect,
  onToggleAlerts,
  onOpenMobileSidebar,
  onExpandDesktopSidebar,
  onToggleDrawer,
  onAbort,
}: SessionHeaderProps) {
  const cwdShort = session?.cwd ? session.cwd.split(/[\\/]/).filter(Boolean).pop() || session.cwd : '';
  const showConnPill = connectionState === 'reconnecting' || connectionState === 'offline';

  return (
    <header className="stage-header">
      <div className="header-left">
        <button
          type="button"
          className="icon-btn mobile-menu-trigger"
          aria-label="打开会话栏"
          onClick={onOpenMobileSidebar}
        >
          <Menu size={17} />
        </button>

        {sidebarCollapsed ? (
          <button
            type="button"
            className="icon-btn desktop-expand-trigger"
            title="展开侧边栏"
            aria-label="展开侧边栏"
            onClick={onExpandDesktopSidebar}
          >
            <PanelLeftOpen size={17} />
          </button>
        ) : null}

        <div className="header-title-wrap">
          <h2 className="header-title">{title}</h2>
          {cwdShort ? (
            <span className="header-cwd" title={session?.cwd}>
              {cwdShort}
              {session?.git_branch ? ` · ${session.git_branch}` : ''}
            </span>
          ) : null}
        </div>
      </div>

      <div className="header-right">
        {showConnPill ? (
          <button
            type="button"
            className="header-pill-btn conn-warn"
            title="连接中断，点击立即重连"
            onClick={onReconnect}
          >
            {connectionState === 'offline' ? <WifiOff size={13} /> : <RefreshCw size={13} className="spin" />}
            <span>{connectionState === 'offline' ? '已离线' : '重连中'}</span>
          </button>
        ) : null}

        <button
          type="button"
          className={`icon-btn${alertsEnabled ? ' alert-active' : ''}`}
          aria-pressed={alertsEnabled}
          title={alertsEnabled ? '已完成/报错提醒已开启（点击关闭）' : '开启任务完成与报错提醒'}
          aria-label={alertsEnabled ? '关闭完成提醒' : '开启完成提醒'}
          onClick={onToggleAlerts}
        >
          {alertsEnabled ? <Bell size={15} /> : <BellOff size={15} />}
        </button>

        {isRunning ? (
          <button
            type="button"
            className="header-pill-btn danger"
            onClick={onAbort}
          >
            <Square size={12} fill="currentColor" />
            <span>停止</span>
          </button>
        ) : null}

        <button
          type="button"
          className={`header-pill-btn${drawerOpen ? ' active' : ''}`}
          aria-expanded={drawerOpen}
          onClick={onToggleDrawer}
        >
          {changedCount > 0 ? <GitBranch size={14} /> : <FolderTree size={14} />}
          <span>工作区</span>
          {changedCount > 0 ? <span className="count-text tabular">{changedCount}</span> : null}
        </button>
      </div>
    </header>
  );
}
