import { FolderTree, GitBranch, Menu, PanelLeftOpen, Square } from 'lucide-react';
import type { SessionDetail } from '../types';

interface SessionHeaderProps {
  title: string;
  session: SessionDetail | null;
  isRunning: boolean;
  changedCount: number;
  drawerOpen: boolean;
  sidebarCollapsed: boolean;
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
  onOpenMobileSidebar,
  onExpandDesktopSidebar,
  onToggleDrawer,
  onAbort,
}: SessionHeaderProps) {
  const cwdShort = session?.cwd ? session.cwd.split(/[\\/]/).filter(Boolean).pop() || session.cwd : '';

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
