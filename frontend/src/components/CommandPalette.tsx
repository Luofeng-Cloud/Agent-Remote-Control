import { useEffect, useMemo, useRef, useState } from 'react';
import { FolderTree, Monitor, Moon, Plus, Search, Sun } from 'lucide-react';
import type { AgentId, AgentMeta, ColorSchemeMode, SessionSummary } from '../types';

interface CommandPaletteProps {
  open: boolean;
  isMulti: boolean;
  agents: AgentMeta[];
  sessions: SessionSummary[];
  onClose: () => void;
  onNewChat: () => void;
  onSelectSession: (sid: string) => void;
  onSwitchAgent: (id: AgentId) => void;
  onSetTheme: (mode: ColorSchemeMode) => void;
  onToggleDrawer: () => void;
}

interface PaletteAction {
  id: string;
  label: string;
  hint: string;
  icon: 'plus' | 'theme' | 'drawer' | 'agent' | 'session';
  disabled?: boolean;
  run: () => void;
}

export function CommandPalette({
  open,
  isMulti,
  agents,
  sessions,
  onClose,
  onNewChat,
  onSelectSession,
  onSwitchAgent,
  onSetTheme,
  onToggleDrawer,
}: CommandPaletteProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [query, setQuery] = useState('');

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      setQuery('');
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  // Safari fallback for closedby="any"
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || 'closedBy' in HTMLDialogElement.prototype) return;
    let outsideDown = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => { outsideDown = isOutside(e); };
    const onUp = (e: PointerEvent) => {
      if (outsideDown && isOutside(e)) dlg.close();
    };
    dlg.addEventListener('pointerdown', onDown);
    dlg.addEventListener('pointerup', onUp);
    return () => {
      dlg.removeEventListener('pointerdown', onDown);
      dlg.removeEventListener('pointerup', onUp);
    };
  }, []);

  const actions = useMemo<PaletteAction[]>(() => {
    const base: PaletteAction[] = [
      { id: 'new', label: '新建任务会话', hint: '操作', icon: 'plus', run: onNewChat },
      { id: 'drawer', label: '打开 / 收起工作区改动与文件', hint: '面板', icon: 'drawer', run: onToggleDrawer },
      { id: 'theme-sys', label: '主题：跟随系统', hint: '外观', icon: 'theme', run: () => onSetTheme('system') },
      { id: 'theme-light', label: '主题：暖纸浅色', hint: '外观', icon: 'theme', run: () => onSetTheme('light') },
      { id: 'theme-dark', label: '主题：石墨深色', hint: '外观', icon: 'theme', run: () => onSetTheme('dark') },
    ];
    if (isMulti) {
      for (const ag of agents) {
        const isReady = ag.status?.ok !== false;
        const badge = isReady
          ? 'Agent'
          : ag.status?.cli === false
            ? '未安装'
            : ag.status?.logged_in === false
              ? '未登录'
              : '未就绪';
        base.push({
          id: `ag-${ag.id}`,
          label: `切换至 ${ag.label}`,
          hint: badge,
          icon: 'agent',
          disabled: !isReady,
          run: () => {
            if (isReady) onSwitchAgent(ag.id);
          },
        });
      }
    }
    for (const s of sessions.slice(0, 25)) {
      base.push({
        id: `s-${s.id}`,
        label: s.title || s.id.slice(0, 12),
        hint: '会话',
        icon: 'session',
        run: () => onSelectSession(s.id),
      });
    }
    const q = query.trim().toLowerCase();
    if (!q) return base.slice(0, 16);
    return base.filter((a) => a.label.toLowerCase().includes(q) || a.hint.toLowerCase().includes(q)).slice(0, 20);
  }, [query, isMulti, agents, sessions, onNewChat, onToggleDrawer, onSetTheme, onSwitchAgent, onSelectSession]);

  return (
    <dialog
      ref={dialogRef}
      className="cmd-dialog"
      aria-label="命令面板"
      {...({ closedby: 'any' } as Record<string, string>)}
      onClose={onClose}
    >
      <div className="cmd-search-row">
        <Search size={16} style={{ color: 'var(--fg-muted)' }} />
        <input
          type="search"
          className="cmd-search-input"
          autoFocus
          placeholder="搜索会话、切换 Agent 或执行操作..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      </div>
      <div className="cmd-list">
        {actions.map((item) => (
          <button
            key={item.id}
            type="button"
            className={`cmd-item${item.disabled ? ' disabled' : ''}`}
            aria-disabled={item.disabled || undefined}
            onClick={() => {
              if (item.disabled) return;
              onClose();
              item.run();
            }}
          >
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 9, minWidth: 0 }}>
              {item.icon === 'plus' ? <Plus size={14} /> : null}
              {item.icon === 'drawer' ? <FolderTree size={14} /> : null}
              {item.icon === 'theme' ? (
                item.id.endsWith('light') ? <Sun size={14} /> : item.id.endsWith('dark') ? <Moon size={14} /> : <Monitor size={14} />
              ) : null}
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {item.label}
              </span>
            </span>
            <span style={{ color: 'var(--fg-faint)', flexShrink: 0 }}>{item.hint}</span>
          </button>
        ))}
      </div>
    </dialog>
  );
}
