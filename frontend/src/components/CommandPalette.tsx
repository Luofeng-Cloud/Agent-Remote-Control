import { useEffect, useMemo, useRef, useState } from 'react';
import { FolderTree, MessageSquare, Monitor, Moon, Plus, Search, Sun, X } from 'lucide-react';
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
  agentIcon?: string;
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
  const listRef = useRef<HTMLDivElement | null>(null);
  const [query, setQuery] = useState('');
  const [selectedIdx, setSelectedIdx] = useState(0);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      setQuery('');
      setSelectedIdx(0);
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
          agentIcon: ag.icon,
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

  useEffect(() => {
    const firstEnabled = actions.findIndex((a) => !a.disabled);
    setSelectedIdx(firstEnabled >= 0 ? firstEnabled : 0);
  }, [query, open, actions.length]);

  const moveSelection = (delta: 1 | -1) => {
    if (actions.length === 0) return;
    let next = selectedIdx;
    for (let step = 0; step < actions.length; step++) {
      next = (next + delta + actions.length) % actions.length;
      if (!actions[next]?.disabled) {
        setSelectedIdx(next);
        const btn = listRef.current?.children[next] as HTMLElement | undefined;
        btn?.scrollIntoView({ block: 'nearest' });
        return;
      }
    }
  };

  const runItem = (item: PaletteAction | undefined) => {
    if (!item || item.disabled) return;
    onClose();
    item.run();
  };

  return (
    <dialog
      ref={dialogRef}
      className="cmd-dialog"
      aria-label="命令面板"
      aria-modal="true"
      {...({ closedby: 'any' } as Record<string, string>)}
      onClose={onClose}
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          moveSelection(1);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          moveSelection(-1);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          onClose();
        } else if (e.key === 'Enter') {
          e.preventDefault();
          runItem(actions[selectedIdx]);
        }
      }}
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
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.preventDefault();
              onClose();
            }
          }}
        />
        {query ? (
          <button
            type="button"
            className="icon-btn"
            style={{ width: 24, height: 24 }}
            aria-label="清除搜索"
            onClick={() => setQuery('')}
          >
            <X size={14} />
          </button>
        ) : null}
      </div>
      <div className="cmd-list" ref={listRef}>
        {actions.length === 0 ? (
          <div className="cmd-empty">暂无匹配结果</div>
        ) : null}
        {actions.map((item, idx) => (
          <button
            key={item.id}
            type="button"
            className={`cmd-item${item.disabled ? ' disabled' : ''}${idx === selectedIdx && !item.disabled ? ' selected' : ''}`}
            aria-disabled={item.disabled || undefined}
            onMouseMove={() => {
              if (!item.disabled && selectedIdx !== idx) setSelectedIdx(idx);
            }}
            onClick={() => runItem(item)}
          >
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 9, minWidth: 0 }}>
              {item.icon === 'plus' ? <Plus size={14} style={{ flexShrink: 0 }} /> : null}
              {item.icon === 'drawer' ? <FolderTree size={14} style={{ flexShrink: 0 }} /> : null}
              {item.icon === 'theme' ? (
                item.id.endsWith('light') ? (
                  <Sun size={14} style={{ flexShrink: 0 }} />
                ) : item.id.endsWith('dark') ? (
                  <Moon size={14} style={{ flexShrink: 0 }} />
                ) : (
                  <Monitor size={14} style={{ flexShrink: 0 }} />
                )
              ) : null}
              {item.icon === 'agent' ? (
                item.agentIcon ? (
                  <img
                    src={item.agentIcon}
                    alt=""
                    width={14}
                    height={14}
                    style={{ borderRadius: 3, flexShrink: 0, objectFit: 'cover' }}
                  />
                ) : (
                  <span style={{ width: 14, height: 14, flexShrink: 0 }} />
                )
              ) : null}
              {item.icon === 'session' ? <MessageSquare size={14} style={{ flexShrink: 0 }} /> : null}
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
