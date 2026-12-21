import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  AgentId,
  AgentMeta,
  AppConfig,
  ChatMessage,
  ColorSchemeMode,
  DrawerTab,
  EffortOption,
  ModelGroup,
  PendingAttachment,
  PreviewTarget,
  SessionDetail,
  SessionSummary,
  WorkspaceChanges,
  WorkspaceOption,
} from './types';
import { api, UnauthorizedError } from './lib/api';
import { connectGlobalEvents, connectSessionEvents } from './lib/sse';
import { setupIosViewport } from './lib/iosViewport';
import { applyColorScheme, readStoredColorScheme, subscribeSystemTheme } from './lib/theme';
import { LoginView } from './components/LoginView';
import { Sidebar } from './components/Sidebar';
import { SessionHeader } from './components/SessionHeader';
import { MessageStream } from './components/MessageStream';
import { Composer } from './components/Composer';
import { WorkspaceDrawer } from './components/WorkspaceDrawer';
import { CommandPalette } from './components/CommandPalette';
import { RenameDialog } from './components/RenameDialog';

const EMPTY_RUNNING_SET = new Set<string>();

export function App() {
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [authState, setAuthState] = useState<'loading' | 'login' | 'ready'>('loading');
  const [user, setUser] = useState('');

  const [colorScheme, setColorScheme] = useState<ColorSchemeMode>(() => readStoredColorScheme());
  const [agents, setAgents] = useState<AgentMeta[]>([]);
  const [activeAgent, setActiveAgent] = useState<AgentId>('hermes');

  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [runningByAgent, setRunningByAgent] = useState<Record<string, Set<string>>>({});
  const [searchQuery, setSearchQuery] = useState('');
  const [filterKey, setFilterKey] = useState('');

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [sessionDetail, setSessionDetail] = useState<SessionDetail | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [liveText, setLiveText] = useState('');
  const [liveReasoning, setLiveReasoning] = useState('');
  const [isSessionRunning, setIsSessionRunning] = useState(false);

  const [modelGroups, setModelGroups] = useState<ModelGroup[]>([]);
  const [selectedModel, setSelectedModel] = useState('');
  const [effortOptions, setEffortOptions] = useState<EffortOption[]>([]);
  const [selectedEffort, setSelectedEffort] = useState('high');
  const [selectedPermission, setSelectedPermission] = useState('bypassPermissions');
  const [workspaces, setWorkspaces] = useState<WorkspaceOption[]>([]);
  const [selectedWorkspace, setSelectedWorkspace] = useState('');

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>('changes');
  const [changes, setChanges] = useState<WorkspaceChanges | null>(null);
  const [changesLoading, setChangesLoading] = useState(false);
  const [previewTarget, setPreviewTarget] = useState<PreviewTarget | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState<{ sid: string; title: string } | null>(null);

  const activeAgentRef = useRef(activeAgent);
  activeAgentRef.current = activeAgent;
  const searchQueryRef = useRef(searchQuery);
  searchQueryRef.current = searchQuery;
  const filterKeyRef = useRef(filterKey);
  filterKeyRef.current = filterKey;

  const runningIds = useMemo(
    () => runningByAgent[activeAgent] ?? EMPTY_RUNNING_SET,
    [runningByAgent, activeAgent]
  );

  // Viewport & theme setup
  useEffect(() => setupIosViewport(), []);

  useEffect(() => {
    applyColorScheme(colorScheme);
  }, [colorScheme]);

  useEffect(() => {
    return subscribeSystemTheme(() => {
      const next = readStoredColorScheme();
      setColorScheme(next);
      applyColorScheme(next);
    });
  }, []);

  // Align permission mode when switching agents
  useEffect(() => {
    const meta = agents.find((a) => a.id === activeAgent);
    const modes = meta?.capabilities.permission_modes;
    if (modes && modes.length > 0 && !modes.includes(selectedPermission)) {
      setSelectedPermission(modes[0]);
    }
  }, [activeAgent, agents, selectedPermission]);

  // Sync html[data-agent] and document.title
  useEffect(() => {
    document.documentElement.dataset.agent = activeAgent;
    const meta = agents.find((a) => a.id === activeAgent) || config?.brands.find((b) => b.id === activeAgent);
    if (meta) {
      document.title = config?.mode === 'single' ? `${meta.label} Remote` : `${meta.label} · ARC`;
    }
  }, [activeAgent, agents, config]);

  // Register Service Worker if supported
  useEffect(() => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('sw.js').catch(() => {});
    }
  }, []);

  // Global keyboard shortcuts
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCmdOpen((v) => !v);
      } else if ((e.ctrlKey || e.metaKey) && e.altKey && e.key.toLowerCase() === 'n') {
        e.preventDefault();
        setActiveSessionId(null);
        setSessionDetail(null);
        setMessages([]);
        setLiveText('');
        setLiveReasoning('');
        setIsSessionRunning(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Bootstrap config & auth
  useEffect(() => {
    let cancelled = false;
    const init = async () => {
      try {
        const [cfg, me] = await Promise.all([api.getConfig(), api.getMe()]);
        if (cancelled) return;
        setConfig(cfg);
        if (me.authenticated) {
          setUser(me.user);
          setAuthState('ready');
        } else {
          setActiveAgent(cfg.default_agent || 'hermes');
          setAuthState('login');
        }
      } catch {
        if (!cancelled) setAuthState('login');
      }
    };
    void init();
    return () => {
      cancelled = true;
    };
  }, []);

  const loadAgentData = useCallback(async (agentId: AgentId, q: string, f: string) => {
    try {
      const [sessRes, modRes, wsRes] = await Promise.all([
        api.listSessions(agentId, q, f),
        api.listModels(agentId),
        api.listWorkspaces(agentId),
      ]);
      setSessions(sessRes.sessions || []);
      setModelGroups(modRes.groups || []);
      setSelectedModel((prev) => modRes.default || modRes.current_model || prev);
      setEffortOptions(modRes.effort_levels || modRes.efforts || []);
      setSelectedEffort(modRes.current_effort || 'high');
      setWorkspaces(wsRes.workspaces || []);
      setSelectedWorkspace(wsRes.default || wsRes.workspaces?.[0]?.path || '');
    } catch (err) {
      if (err instanceof UnauthorizedError) setAuthState('login');
    }
  }, []);

  const refreshAgents = useCallback(async () => {
    try {
      const res = await api.getAgents();
      setAgents(res.agents || []);
    } catch (err) {
      if (err instanceof UnauthorizedError) setAuthState('login');
    }
  }, []);

  // Load agents once authenticated
  useEffect(() => {
    if (authState !== 'ready') return;
    let cancelled = false;
    const boot = async () => {
      try {
        const res = await api.getAgents();
        if (cancelled) return;
        const list = res.agents || [];
        setAgents(list);

        const pathSeg = location.pathname.replace(/^\/v2\/?/, '/').split('/').filter(Boolean)[0];
        const saved = localStorage.getItem('arc2-active-agent');
        const readyFirst = list.find((a) => a.status?.ok !== false)?.id;
        let initial: AgentId = (readyFirst || list[0]?.id || 'hermes') as AgentId;
        if (res.mode === 'single' && res.single_agent) {
          initial = res.single_agent as AgentId;
        } else if (pathSeg && list.some((a) => a.id === pathSeg && a.status?.ok !== false)) {
          initial = pathSeg as AgentId;
        } else if (saved && list.some((a) => a.id === saved && a.status?.ok !== false)) {
          initial = saved as AgentId;
        }
        setActiveAgent(initial);
      } catch (err) {
        if (err instanceof UnauthorizedError) setAuthState('login');
      }
    };
    void boot();
    return () => {
      cancelled = true;
    };
  }, [authState]);

  // Reload sessions/models whenever agent/filter/search changes
  useEffect(() => {
    if (authState !== 'ready' || agents.length === 0) return;
    const t = window.setTimeout(() => {
      void loadAgentData(activeAgent, searchQuery, filterKey);
    }, searchQuery ? 180 : 0);
    return () => window.clearTimeout(t);
  }, [authState, agents.length, activeAgent, searchQuery, filterKey, loadAgentData]);

  // Global SSE for live running indicators
  useEffect(() => {
    if (authState !== 'ready') return;
    return connectGlobalEvents({
      onEvent: (ev, data) => {
        if (ev === 'connected') {
          const activeMap = (data.active || {}) as Record<string, string[]>;
          const nextMap: Record<string, Set<string>> = {};
          for (const [ag, ids] of Object.entries(activeMap)) {
            nextMap[ag] = new Set(Array.isArray(ids) ? ids : []);
          }
          setRunningByAgent(nextMap);
          return;
        }
        if (ev === 'session_status') {
          const ag = String(data.agent || '');
          const sid = String(data.session_id || '');
          const st = String(data.status || 'idle');
          if (ag && sid) {
            setRunningByAgent((prev) => {
              const curSet = prev[ag] ?? EMPTY_RUNNING_SET;
              const nextSet = new Set(curSet);
              if (st === 'running') nextSet.add(sid);
              else nextSet.delete(sid);
              return { ...prev, [ag]: nextSet };
            });
            if (ag === activeAgentRef.current && st !== 'running') {
              void api
                .listSessions(activeAgentRef.current, searchQueryRef.current, filterKeyRef.current)
                .then((r) => setSessions(r.sessions || []))
                .catch(() => {});
            }
          }
        }
      },
    });
  }, [authState]);

  const refreshChanges = useCallback(async (ag: AgentId, sid: string | null) => {
    if (!sid) {
      setChanges(null);
      return;
    }
    setChangesLoading(true);
    try {
      const res = await api.getChanges(ag, sid);
      setChanges(res);
    } catch {
      setChanges(null);
    } finally {
      setChangesLoading(false);
    }
  }, []);

  // Active session SSE stream
  useEffect(() => {
    if (authState !== 'ready' || !activeSessionId) return;
    let cancelled = false;
    setLiveText('');
    setLiveReasoning('');

    const refreshFull = async () => {
      try {
        const res = await api.getSession(activeAgent, activeSessionId);
        if (cancelled) return;
        setSessionDetail(res.session);
        setMessages(res.messages || []);
        setIsSessionRunning(res.session.status === 'running' || Boolean(res.session.active_job_id));
        if (res.session.model) setSelectedModel(res.session.model);
        if (res.session.effort) setSelectedEffort(res.session.effort);
        if (res.session.permission_mode) setSelectedPermission(res.session.permission_mode);
      } catch (err) {
        if (err instanceof UnauthorizedError) setAuthState('login');
      }
    };

    void refreshFull();
    void refreshChanges(activeAgent, activeSessionId);

    const disconnect = connectSessionEvents(activeAgent, activeSessionId, {
      onEvent: (ev, data) => {
        if (cancelled) return;
        if (ev === 'snapshot') {
          const snapSess = data.session as SessionDetail | undefined;
          const snapMsgs = (data.messages || []) as ChatMessage[];
          if (snapSess) {
            setSessionDetail(snapSess);
            setIsSessionRunning(snapSess.status === 'running' || Boolean(snapSess.active_job_id));
          }
          setMessages(snapMsgs);
          return;
        }
        if (ev === 'status') {
          setIsSessionRunning(data.status === 'running');
          return;
        }
        if (ev === 'text_delta') {
          setLiveText(String(data.content || ''));
          return;
        }
        if (ev === 'reasoning_delta') {
          setLiveReasoning(String(data.reasoning || ''));
          return;
        }
        if (ev === 'session_updated' || ev === 'tool_event') {
          void refreshFull();
          return;
        }
        if (ev === 'done' || ev === 'error') {
          setIsSessionRunning(false);
          setLiveText('');
          setLiveReasoning('');
          void refreshFull();
          void refreshChanges(activeAgent, activeSessionId);
        }
      },
    });

    return () => {
      cancelled = true;
      disconnect();
    };
  }, [authState, activeAgent, activeSessionId, refreshChanges]);

  const currentAgentMeta = useMemo(
    () => agents.find((a) => a.id === activeAgent),
    [agents, activeAgent]
  );

  const handleSwitchAgent = (id: AgentId) => {
    if (id === activeAgent) return;
    localStorage.setItem('arc2-active-agent', id);
    setActiveAgent(id);
    setActiveSessionId(null);
    setSessionDetail(null);
    setMessages([]);
    setChanges(null);
    setFilterKey('');
    setSearchQuery('');
    setIsSessionRunning(false);
  };

  const handleNewChat = () => {
    setActiveSessionId(null);
    setSessionDetail(null);
    setMessages([]);
    setLiveText('');
    setLiveReasoning('');
    setIsSessionRunning(false);
    setChanges(null);
  };

  const handleSend = async (text: string, atts: PendingAttachment[]) => {
    const imgAtt = atts.find((a) => a.is_image);
    const fileAtt = atts.find((a) => !a.is_image);
    const tempId = `temp-${Date.now()}`;

    if (!activeSessionId) {
      setIsSessionRunning(true);
      setMessages([
        {
          id: tempId,
          role: 'user',
          content: text,
          files: atts.map((a) => ({ name: a.name, path: a.path, is_image: a.is_image })),
        },
      ]);
      try {
        const res = await api.newConversation(activeAgent, {
          text,
          model: selectedModel,
          effort: selectedEffort,
          permission_mode: selectedPermission,
          cwd: selectedWorkspace,
          image: imgAtt?.path || '',
          file: fileAtt?.path || '',
        });
        if (res.session_id) {
          setActiveSessionId(res.session_id);
        } else {
          // Poll briefly for newly discovered session id (Hermes / Claude / Codex / Kimi)
          const prevTop = sessions[0]?.id;
          let found = false;
          for (let i = 0; i < 12; i++) {
            await new Promise((r) => setTimeout(r, 700));
            const lr = await api.listSessions(activeAgent, '', filterKey);
            const list = lr.sessions || [];
            setSessions(list);
            const running = list.find((s) => s.status === 'running') || (list[0] && list[0].id !== prevTop ? list[0] : null);
            if (running) {
              setActiveSessionId(running.id);
              found = true;
              break;
            }
          }
          if (!found) {
            setIsSessionRunning(false);
          }
        }
      } catch (err) {
        setIsSessionRunning(false);
        setMessages((prev) => prev.filter((m) => m.id !== tempId));
        throw err;
      }
      return;
    }

    setIsSessionRunning(true);
    setMessages((prev) => [
      ...prev,
      {
        id: tempId,
        role: 'user',
        content: text,
        files: atts.map((a) => ({ name: a.name, path: a.path, is_image: a.is_image })),
      },
    ]);
    try {
      await api.sendMessage(activeAgent, activeSessionId, {
        text,
        permission_mode: selectedPermission,
        image: imgAtt?.path || '',
        file: fileAtt?.path || '',
      });
    } catch (err) {
      setIsSessionRunning(false);
      setMessages((prev) => prev.filter((m) => m.id !== tempId));
      throw err;
    }
  };

  const handleAbort = async () => {
    if (!activeSessionId) return;
    await api.abortSession(activeAgent, activeSessionId).catch(() => {});
    setIsSessionRunning(false);
  };

  const handleCycleTheme = () => {
    const order: ColorSchemeMode[] = ['system', 'light', 'dark'];
    const next = order[(order.indexOf(colorScheme) + 1) % order.length];
    setColorScheme(next);
  };

  if (authState === 'loading') {
    return <div className="login-screen" aria-busy="true" />;
  }

  if (authState === 'login') {
    return (
      <LoginView
        config={config}
        onSuccess={(u) => {
          setUser(u);
          setAuthState('ready');
        }}
      />
    );
  }

  return (
    <div className={`app-shell${sidebarCollapsed ? ' sidebar-collapsed' : ''}`}>
      <Sidebar
        config={config}
        agents={agents}
        activeAgent={activeAgent}
        sessions={sessions}
        activeSessionId={activeSessionId}
        runningIds={runningIds}
        searchQuery={searchQuery}
        filterKey={filterKey}
        user={user}
        colorScheme={colorScheme}
        mobileOpen={mobileSidebarOpen}
        onCloseMobile={() => setMobileSidebarOpen(false)}
        onCollapseDesktop={() => setSidebarCollapsed(true)}
        onRefreshAgents={() => void refreshAgents()}
        onSwitchAgent={handleSwitchAgent}
        onSelectSession={(sid) => setActiveSessionId(sid)}
        onNewChat={handleNewChat}
        onSearchChange={setSearchQuery}
        onFilterChange={setFilterKey}
        onRenameSession={(sid, title) => setRenameTarget({ sid, title })}
        onPinSession={async (sid, pinned) => {
          await api.pinSession(activeAgent, sid, pinned);
          await loadAgentData(activeAgent, searchQuery, filterKey);
        }}
        onArchiveSession={async (sid, archived) => {
          await api.archiveSession(activeAgent, sid, archived);
          if (sid === activeSessionId) handleNewChat();
          await loadAgentData(activeAgent, searchQuery, filterKey);
        }}
        onCycleTheme={handleCycleTheme}
        onOpenCmdPalette={() => setCmdOpen(true)}
        onLogout={async () => {
          await api.logout().catch(() => {});
          setAuthState('login');
        }}
      />

      <main className="main-stage">
        <SessionHeader
          title={sessionDetail?.title || (activeSessionId ? '加载会话中...' : '新建任务')}
          session={sessionDetail}
          isRunning={isSessionRunning}
          changedCount={changes?.summary.files || 0}
          drawerOpen={drawerOpen}
          sidebarCollapsed={sidebarCollapsed}
          onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          onExpandDesktopSidebar={() => setSidebarCollapsed(false)}
          onToggleDrawer={() => setDrawerOpen((v) => !v)}
          onAbort={() => void handleAbort()}
        />

        <MessageStream
          agent={currentAgentMeta}
          agentId={activeAgent}
          messages={messages}
          liveText={liveText}
          liveReasoning={liveReasoning}
          isRunning={isSessionRunning}
          onPreviewFile={(target) => {
            setPreviewTarget(target);
            setDrawerTab('preview');
            setDrawerOpen(true);
          }}
        />

        <Composer
          agent={currentAgentMeta}
          isNewSession={!activeSessionId}
          isRunning={isSessionRunning}
          modelGroups={modelGroups}
          selectedModel={selectedModel}
          effortOptions={effortOptions}
          selectedEffort={selectedEffort}
          selectedPermission={selectedPermission}
          workspaces={workspaces}
          selectedWorkspace={selectedWorkspace}
          onModelChange={async (m) => {
            setSelectedModel(m);
            if (activeSessionId) {
              await api.switchModel(activeAgent, activeSessionId, m).catch(() => {});
            }
          }}
          onEffortChange={async (ef) => {
            setSelectedEffort(ef);
            if (activeSessionId) {
              await api.switchEffort(activeAgent, activeSessionId, { effort: ef }).catch(() => {});
            }
          }}
          onPermissionChange={async (pm) => {
            setSelectedPermission(pm);
            if (activeSessionId) {
              await api.switchEffort(activeAgent, activeSessionId, { permission_mode: pm }).catch(() => {});
            }
          }}
          onWorkspaceChange={setSelectedWorkspace}
          onSend={handleSend}
          onAbort={() => void handleAbort()}
        />
      </main>

      <WorkspaceDrawer
        open={drawerOpen}
        tab={drawerTab}
        agentId={activeAgent}
        sessionId={activeSessionId}
        cwd={sessionDetail?.cwd || selectedWorkspace}
        changes={changes}
        changesLoading={changesLoading}
        previewTarget={previewTarget}
        onTabChange={setDrawerTab}
        onClose={() => setDrawerOpen(false)}
        onRefreshChanges={() => void refreshChanges(activeAgent, activeSessionId)}
        onSelectPreview={(t) => setPreviewTarget(t)}
      />

      <CommandPalette
        open={cmdOpen}
        isMulti={config?.mode !== 'single'}
        agents={agents}
        sessions={sessions}
        onClose={() => setCmdOpen(false)}
        onNewChat={handleNewChat}
        onSelectSession={(sid) => setActiveSessionId(sid)}
        onSwitchAgent={handleSwitchAgent}
        onSetTheme={setColorScheme}
        onToggleDrawer={() => setDrawerOpen((v) => !v)}
      />

      <RenameDialog
        open={Boolean(renameTarget)}
        initialTitle={renameTarget?.title || ''}
        onClose={() => setRenameTarget(null)}
        onSubmit={async (newTitle) => {
          if (!renameTarget) return;
          await api.renameSession(activeAgent, renameTarget.sid, newTitle);
          if (renameTarget.sid === activeSessionId) {
            setSessionDetail((d) => (d ? { ...d, title: newTitle } : d));
          }
          await loadAgentData(activeAgent, searchQuery, filterKey);
        }}
      />
    </div>
  );
}
export default App;
