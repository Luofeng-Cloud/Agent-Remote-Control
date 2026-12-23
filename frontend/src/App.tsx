import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { X } from 'lucide-react';
import type {
  AgentId,
  AgentMeta,
  AppConfig,
  ChatMessage,
  ColorSchemeMode,
  DrawerTab,
  EffortOption,
  LastSentPayload,
  ModelGroup,
  PendingAttachment,
  PreviewTarget,
  QueuedMessage,
  RewindPreview,
  SessionDetail,
  SessionQueueState,
  SessionSummary,
  ToastItem,
  WorkspaceChanges,
  WorkspaceOption,
} from './types';
import { api, apiUrl, UnauthorizedError } from './lib/api';
import { connectGlobalEvents, connectSessionEvents } from './lib/sse';
import { setupIosViewport } from './lib/iosViewport';
import { applyColorScheme, readStoredColorScheme, subscribeSystemTheme } from './lib/theme';
import { LoginView } from './components/LoginView';
import { Sidebar } from './components/Sidebar';
import { SessionHeader } from './components/SessionHeader';
import { MessageStream } from './components/MessageStream';
import { Composer } from './components/Composer';
import type { RestoreDraftPayload } from './components/Composer';
import { WorkspaceDrawer } from './components/WorkspaceDrawer';
import { CommandPalette } from './components/CommandPalette';
import { RenameDialog } from './components/RenameDialog';
import { RewindDialog } from './components/RewindDialog';

const EMPTY_RUNNING_SET = new Set<string>();
const EMPTY_QUEUE: SessionQueueState = {
  agent: '',
  session_id: '',
  items: [],
  paused: false,
  pause_reason: '',
  last_error: '',
  last_sent: null,
};
const SESSION_STORAGE_PREFIX = 'arc2-active-session:';

const KNOWN_AGENT_IDS: ReadonlySet<string> = new Set([
  'antigravity',
  'claude',
  'codex',
  'deepseek',
  'hermes',
  'kimi',
  'minimax',
  'mimo',
  'opencode',
  'workbuddy',
]);

function readQueryParam(key: string): string {
  try {
    return new URLSearchParams(location.search).get(key) || '';
  } catch {
    return '';
  }
}

function getPathAgentSeg(): string {
  try {
    return location.pathname.replace(/^\/v2\/?/, '/').split('/').filter(Boolean)[0] || '';
  } catch {
    return '';
  }
}

function readInitialAgent(): AgentId {
  try {
    const qAgent = readQueryParam('agent');
    if (qAgent && KNOWN_AGENT_IDS.has(qAgent)) {
      return qAgent as AgentId;
    }
    const pathSeg = getPathAgentSeg();
    if (pathSeg && KNOWN_AGENT_IDS.has(pathSeg)) {
      return pathSeg as AgentId;
    }
    const saved = localStorage.getItem('arc2-active-agent') || '';
    if (saved && KNOWN_AGENT_IDS.has(saved)) {
      return saved as AgentId;
    }
  } catch {
    // ignore storage/location errors
  }
  return 'antigravity';
}

function readSavedSession(agent: AgentId): string | null {
  try {
    const v = sessionStorage.getItem(`${SESSION_STORAGE_PREFIX}${agent}`) || '';
    return v || null;
  } catch {
    return null;
  }
}

function saveSavedSession(agent: AgentId, sid: string | null): void {
  try {
    const key = `${SESSION_STORAGE_PREFIX}${agent}`;
    if (sid) sessionStorage.setItem(key, sid);
    else sessionStorage.removeItem(key);
  } catch {
    // ignore storage errors
  }
}

function syncUrlState(agent: AgentId, sid: string | null, isSingle: boolean): void {
  try {
    const url = new URL(location.href);
    const rawPath = url.pathname;
    const hasV2 = rawPath === '/v2' || rawPath.startsWith('/v2/');
    const pathSeg = rawPath.replace(/^\/v2\/?/, '/').split('/').filter(Boolean)[0] || '';
    if (!isSingle) {
      if (pathSeg && KNOWN_AGENT_IDS.has(pathSeg)) {
        url.pathname = `${hasV2 ? '/v2' : ''}/${agent}/`;
        url.searchParams.delete('agent');
      } else {
        url.searchParams.set('agent', agent);
      }
    } else {
      url.searchParams.delete('agent');
    }
    if (sid) {
      url.searchParams.set('session', sid);
    } else {
      url.searchParams.delete('session');
    }
    const nextHref = `${url.pathname}${url.search}${url.hash}`;
    const curHref = `${location.pathname}${location.search}${location.hash}`;
    if (nextHref !== curHref) {
      window.history.replaceState(null, '', nextHref);
    }
  } catch {
    // ignore history errors
  }
}

function isMediumDesktopViewport(): boolean {
  try {
    return window.matchMedia('(min-width: 961px) and (max-width: 1159px)').matches;
  } catch {
    return false;
  }
}

function sortAgentList(list: AgentMeta[]): AgentMeta[] {
  return [...list].sort((a, b) => {
    const ra = a.status?.ok !== false ? 0 : 1;
    const rb = b.status?.ok !== false ? 0 : 1;
    if (ra !== rb) return ra - rb;
    return (a.label || a.id).localeCompare(b.label || b.id, 'en', { sensitivity: 'base' });
  });
}

let lastFaviconHref: string | null = null;

function updateFavicon(href: string): void {
  if (lastFaviconHref === null) {
    const existing = document.getElementById('app-favicon');
    lastFaviconHref = existing?.getAttribute('href') || '';
  }
  if (!href || href === lastFaviconHref) return;
  lastFaviconHref = href;
  const basePath = href.split('?')[0];
  const type = basePath.endsWith('.ico') ? 'image/x-icon' : 'image/png';
  document.querySelectorAll('link[rel~="icon"]').forEach((el) => el.remove());
  const link = document.createElement('link');
  link.id = 'app-favicon';
  link.rel = 'icon';
  link.type = type;
  link.href = href;
  document.head.appendChild(link);
  const apple = (document.getElementById('app-apple-icon') ||
    document.querySelector('link[rel="apple-touch-icon"]')) as HTMLLinkElement | null;
  if (apple) {
    apple.href = basePath === 'favicon.ico' ? 'icon-192.png' : href;
  }
}

function messageListSignature(msgs: ChatMessage[]): string {
  const last = msgs[msgs.length - 1];
  return `${msgs.length}:${last?.id ?? ''}:${last?.content?.length ?? 0}:${last?.reasoning?.length ?? 0}:${Array.isArray(last?.tool_calls) ? last.tool_calls.length : 0}:${last?.streaming ? 1 : 0}`;
}

export function App() {
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [authState, setAuthState] = useState<'loading' | 'login' | 'ready'>('loading');
  const [user, setUser] = useState('');
  const [authMethod, setAuthMethod] = useState('');

  const [colorScheme, setColorScheme] = useState<ColorSchemeMode>(() => readStoredColorScheme());
  const [agents, setAgents] = useState<AgentMeta[]>([]);
  const [activeAgent, setActiveAgent] = useState<AgentId>(() => readInitialAgent());

  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [runningByAgent, setRunningByAgent] = useState<Record<string, Set<string>>>({});
  const [searchQuery, setSearchQuery] = useState('');
  const [filterKey, setFilterKey] = useState('');

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [booted, setBooted] = useState(false);
  const [sessionDetail, setSessionDetail] = useState<SessionDetail | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [sessionLoading, setSessionLoading] = useState(false);
  const [liveText, setLiveText] = useState('');
  const [liveReasoning, setLiveReasoning] = useState('');
  const [isSessionRunning, setIsSessionRunning] = useState(false);
  const [isExternalRunning, setIsExternalRunning] = useState(false);
  const [sessionError, setSessionError] = useState('');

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

  const [sessionQueue, setSessionQueue] = useState<SessionQueueState>(EMPTY_QUEUE);
  const [restoreDraft, setRestoreDraft] = useState<RestoreDraftPayload | null>(null);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [tabDoneFlash, setTabDoneFlash] = useState(false);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState<{ sid: string; title: string } | null>(null);
  const [rewindTarget, setRewindTarget] = useState<{ msg: ChatMessage; removedCount: number; turnIndex: number } | null>(null);
  const [rewindPreview, setRewindPreview] = useState<RewindPreview | null>(null);
  const [rewindPreviewLoading, setRewindPreviewLoading] = useState(false);
  const [restoreFiles, setRestoreFiles] = useState(false);
  const [rewindError, setRewindError] = useState('');
  const [rewinding, setRewinding] = useState(false);

  const activeAgentRef = useRef(activeAgent);
  activeAgentRef.current = activeAgent;
  const activeSessionIdRef = useRef(activeSessionId);
  activeSessionIdRef.current = activeSessionId;
  const searchQueryRef = useRef(searchQuery);
  searchQueryRef.current = searchQuery;
  const filterKeyRef = useRef(filterKey);
  filterKeyRef.current = filterKey;
  const drawerOpenRef = useRef(drawerOpen);
  drawerOpenRef.current = drawerOpen;
  const drawerTabRef = useRef(drawerTab);
  drawerTabRef.current = drawerTab;
  const metaAbortRef = useRef<AbortController | null>(null);
  const sessionsAbortRef = useRef<AbortController | null>(null);
  const lastFocusSyncRef = useRef(0);
  const lastMsgSigRef = useRef('');
  const lastSentRef = useRef<{ agent: AgentId; sid: string; payload: LastSentPayload } | null>(null);
  const toastSeqRef = useRef(1);
  const restoreSeqRef = useRef(0);
  const lastQueuePausedReasonRef = useRef('');
  const wasRunningRef = useRef(false);
  const pendingOptimisticRef = useRef<{
    agent: AgentId;
    sid: string | null;
    msg: ChatMessage;
    baseUserCount: number;
  } | null>(null);
  const pendingNewJobRef = useRef<{ agent: AgentId; jobId: string; aborted: boolean } | null>(null);
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const changesSeqRef = useRef(0);
  const rewindPreviewSeqRef = useRef(0);
  const authCheckInFlightRef = useRef(false);
  const checkAuthAndRedirect = useCallback(() => {
    if (authCheckInFlightRef.current) return;
    authCheckInFlightRef.current = true;
    void api
      .getMe()
      .then((me) => {
        if (!me.authenticated) setAuthState('login');
      })
      .catch(() => {
        // ignore transient network errors
      })
      .finally(() => {
        authCheckInFlightRef.current = false;
      });
  }, []);
  const mergeWithOptimistic = useCallback(
    (agent: AgentId, sid: string, incoming: ChatMessage[]): ChatMessage[] => {
      const p = pendingOptimisticRef.current;
      if (!p || p.agent !== agent || (p.sid !== null && p.sid !== sid)) {
        return incoming;
      }
      const userCnt = incoming.filter((m) => m.role === 'user').length;
      if (userCnt > p.baseUserCount) {
        pendingOptimisticRef.current = null;
        return incoming;
      }
      return [...incoming, p.msg];
    },
    []
  );
  const sessionDetailRef = useRef<SessionDetail | null>(sessionDetail);
  sessionDetailRef.current = sessionDetail;
  const lastAppliedMetaRef = useRef<{ sid: string; model: string; effort: string; perm: string }>({
    sid: '',
    model: '',
    effort: '',
    perm: '',
  });

  const pushToast = useCallback(
    (message: string, opts?: { actionLabel?: string; onAction?: () => void; durationMs?: number }) => {
      const id = ++toastSeqRef.current;
      const durationMs = opts?.durationMs ?? (opts?.onAction ? 9000 : 3500);
      const item: ToastItem = {
        id,
        message,
        actionLabel: opts?.actionLabel,
        onAction: opts?.onAction,
        durationMs,
      };
      setToasts((prev) => [...prev.slice(-2), item]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, durationMs);
    },
    []
  );

  const triggerRestoreDraft = useCallback(
    (text: string, attachments?: PendingAttachment[], mode: 'append' | 'replace' = 'append') => {
      if (!text.trim() && (!attachments || attachments.length === 0)) return;
      setRestoreDraft({
        seq: ++restoreSeqRef.current,
        text,
        attachments,
        mode,
      });
    },
    []
  );

  const applySessionQueue = useCallback(
    (q?: SessionQueueState | null) => {
      if (!q) return;
      setSessionQueue(q);
      if (q.last_sent && q.agent && q.session_id) {
        lastSentRef.current = { agent: q.agent as AgentId, sid: q.session_id, payload: q.last_sent };
      }
      if (q.paused && q.pause_reason === 'error') {
        const key = `error:${q.session_id}:${q.last_error}`;
        if (lastQueuePausedReasonRef.current !== key) {
          lastQueuePausedReasonRef.current = key;
          pushToast(`待发队列已自动暂停：${q.last_error || '上一轮任务出错'}`, { durationMs: 5000 });
        }
      } else if (!q.paused) {
        lastQueuePausedReasonRef.current = '';
      }
    },
    [pushToast]
  );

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
    if (authState !== 'ready') {
      const singleBrand =
        config?.mode === 'single'
          ? config.brands.find((b) => b.id === config.single_agent) || config.brands[0]
          : undefined;
      if (authState === 'login') {
        document.title = singleBrand ? `${singleBrand.label} Remote` : 'Agent Remote Control';
        const loginBrand =
          singleBrand || config?.brands.find((b) => b.id === 'antigravity');
        const iconMap = (window as { __ARC_ICONS__?: Record<string, string> }).__ARC_ICONS__ || {};
        updateFavicon(loginBrand?.icon || iconMap.antigravity || 'icons/antigravity.png');
      } else if (authState === 'loading' && singleBrand) {
        document.title = `${singleBrand.label} Remote`;
        if (singleBrand.icon) updateFavicon(singleBrand.icon);
      }
      return;
    }
    const meta = agents.find((a) => a.id === activeAgent) || config?.brands.find((b) => b.id === activeAgent);
    const baseTitle = meta
      ? config?.mode === 'single'
        ? `${meta.label} Remote`
        : `${meta.label} · ARC`
      : 'Agent Remote Control';
    const prefix = isSessionRunning ? '● ' : tabDoneFlash ? '✓ ' : '';
    document.title = `${prefix}${baseTitle}`;
    const iconMap = (window as { __ARC_ICONS__?: Record<string, string> }).__ARC_ICONS__ || {};
    const iconHref = meta?.icon || iconMap[activeAgent] || `icons/${activeAgent}.png`;
    updateFavicon(iconHref);
  }, [authState, activeAgent, agents, config, isSessionRunning, tabDoneFlash]);

  // Tab status indicator when running / completed in background
  useEffect(() => {
    if (isSessionRunning) {
      wasRunningRef.current = true;
      setTabDoneFlash(false);
    } else if (wasRunningRef.current) {
      wasRunningRef.current = false;
      if (document.hidden) setTabDoneFlash(true);
    }
  }, [isSessionRunning]);

  useEffect(() => {
    const clearDone = () => setTabDoneFlash(false);
    document.addEventListener('visibilitychange', clearDone);
    window.addEventListener('focus', clearDone);
    return () => {
      document.removeEventListener('visibilitychange', clearDone);
      window.removeEventListener('focus', clearDone);
    };
  }, []);

  // Register Service Worker if supported
  useEffect(() => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register(apiUrl('/sw.js')).catch(() => {});
    }
  }, []);

  // Global keyboard shortcuts
  useEffect(() => {
    if (authState !== 'ready') return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCmdOpen((v) => !v);
      } else if ((e.ctrlKey || e.metaKey) && e.altKey && e.key.toLowerCase() === 'n') {
        e.preventDefault();
        pendingNewJobRef.current = null;
        setActiveSessionId(null);
        setSessionDetail(null);
        setMessages([]);
        setSessionLoading(false);
        setLiveText('');
        setLiveReasoning('');
        setIsSessionRunning(false);
        setIsExternalRunning(false);
        setSessionError('');
        pendingOptimisticRef.current = null;
        lastMsgSigRef.current = '';
        setChanges(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [authState]);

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
          setAuthMethod(me.auth_method || 'cookie');
          setAuthState('ready');
        } else {
          setAuthMethod('');
          setActiveAgent(cfg.default_agent || 'antigravity');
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

  const metaSeqRef = useRef(0);
  const sessionsSeqRef = useRef(0);

  const loadAgentMeta = useCallback(async (agentId: AgentId) => {
    const seq = ++metaSeqRef.current;
    if (metaAbortRef.current) metaAbortRef.current.abort();
    const ac = new AbortController();
    metaAbortRef.current = ac;
    try {
      const [modRes, wsRes] = await Promise.all([
        api.listModels(agentId, ac.signal),
        api.listWorkspaces(agentId, ac.signal),
      ]);
      if (seq !== metaSeqRef.current || ac.signal.aborted) return;
      setModelGroups(modRes.groups || []);
      const firstModel = modRes.groups?.[0]?.models?.[0]?.model || '';
      const defaultModel = modRes.default || modRes.current_model || firstModel;
      const nextEfforts = modRes.effort_levels || modRes.efforts || [];
      const defaultEffort = modRes.current_effort || nextEfforts[0]?.value || '';
      setEffortOptions(nextEfforts);
      if (!activeSessionIdRef.current) {
        setSelectedModel(defaultModel);
        setSelectedEffort(defaultEffort);
      } else {
        setSelectedModel((prev) => prev || defaultModel);
        setSelectedEffort((prev) => prev || defaultEffort);
      }
      setWorkspaces(wsRes.workspaces || []);
      setSelectedWorkspace(wsRes.default || wsRes.workspaces?.[0]?.path || '');
    } catch (err) {
      if (ac.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
      if (seq !== metaSeqRef.current) return;
      if (err instanceof UnauthorizedError) setAuthState('login');
    }
  }, []);

  const loadSessions = useCallback(
    async (agentId: AgentId, q: string, f: string, opts?: { silent?: boolean }) => {
      const seq = ++sessionsSeqRef.current;
      if (sessionsAbortRef.current) sessionsAbortRef.current.abort();
      const ac = new AbortController();
      sessionsAbortRef.current = ac;
      if (!opts?.silent) {
        setSessionsLoading(true);
      }
      try {
        const sessRes = await api.listSessions(agentId, q, f, ac.signal);
        if (seq !== sessionsSeqRef.current || ac.signal.aborted) return;
        setSessions(sessRes.sessions || []);
      } catch (err) {
        if (ac.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
        if (seq !== sessionsSeqRef.current) return;
        if (err instanceof UnauthorizedError) setAuthState('login');
      } finally {
        if (seq === sessionsSeqRef.current && !ac.signal.aborted) {
          setSessionsLoading(false);
        }
      }
    },
    []
  );

  const refreshAgents = useCallback(async () => {
    try {
      const res = await api.getAgents();
      setAgents(sortAgentList(res.agents || []));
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
        const list = sortAgentList(res.agents || []);
        setAgents(list);

        const pathSeg = getPathAgentSeg();
        const qAgent = readQueryParam('agent');
        const saved = localStorage.getItem('arc2-active-agent');
        const readyDefault =
          list.find((a) => a.id === 'antigravity' && a.status?.ok !== false)?.id ||
          list.find((a) => a.status?.ok !== false)?.id;
        let initial: AgentId = (readyDefault || list[0]?.id || 'antigravity') as AgentId;
        if (res.mode === 'single' && res.single_agent) {
          initial = res.single_agent as AgentId;
        } else if (qAgent && list.some((a) => a.id === qAgent && a.status?.ok !== false)) {
          initial = qAgent as AgentId;
        } else if (pathSeg && list.some((a) => a.id === pathSeg && a.status?.ok !== false)) {
          initial = pathSeg as AgentId;
        } else if (saved && list.some((a) => a.id === saved && a.status?.ok !== false)) {
          initial = saved as AgentId;
        }
        if (res.mode !== 'single') {
          try {
            localStorage.setItem('arc2-active-agent', initial);
          } catch {
            // ignore
          }
        }
        const urlSid = readQueryParam('session');
        let restoredSid: string | null = null;
        if (res.mode === 'single') {
          restoredSid = urlSid || readSavedSession(initial);
        } else if (urlSid && (!qAgent || qAgent === initial) && (!pathSeg || pathSeg === initial)) {
          restoredSid = urlSid;
        } else {
          restoredSid = readSavedSession(initial);
        }
        setActiveAgent(initial);
        setActiveSessionId(restoredSid);
        setBooted(true);
      } catch (err) {
        if (err instanceof UnauthorizedError) setAuthState('login');
      }
    };
    void boot();
    return () => {
      cancelled = true;
    };
  }, [authState]);

  // Reload models & workspaces only when switching agent
  useEffect(() => {
    if (authState !== 'ready' || agents.length === 0) return;
    void loadAgentMeta(activeAgent);
  }, [authState, agents.length, activeAgent, loadAgentMeta]);

  // Reload sessions whenever agent/filter/search changes (without resetting model/workspace)
  useEffect(() => {
    if (authState !== 'ready' || agents.length === 0) return;
    const t = window.setTimeout(() => {
      void loadSessions(activeAgent, searchQuery, filterKey);
    }, searchQuery ? 180 : 0);
    return () => window.clearTimeout(t);
  }, [authState, agents.length, activeAgent, searchQuery, filterKey, loadSessions]);

  // Sync URL query and sessionStorage after boot
  useEffect(() => {
    if (authState !== 'ready' || !booted) return;
    saveSavedSession(activeAgent, activeSessionId);
    syncUrlState(activeAgent, activeSessionId, config?.mode === 'single');
  }, [authState, booted, activeAgent, activeSessionId, config?.mode]);

  // Global SSE for live running indicators
  useEffect(() => {
    if (authState !== 'ready' || agents.length === 0) return;
    let sessionsDebounceTimer: number | null = null;
    const disconnect = connectGlobalEvents(activeAgent, {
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
        if (ev === 'sessions_changed') {
          const ag = String(data.agent || '');
          if (ag && ag !== activeAgentRef.current) return;
          if (sessionsDebounceTimer !== null) window.clearTimeout(sessionsDebounceTimer);
          sessionsDebounceTimer = window.setTimeout(() => {
            sessionsDebounceTimer = null;
            void loadSessions(activeAgentRef.current, searchQueryRef.current, filterKeyRef.current, { silent: true });
          }, 250);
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
              void loadSessions(activeAgentRef.current, searchQueryRef.current, filterKeyRef.current, { silent: true });
            }
          }
        }
      },
      onAuthCheck: checkAuthAndRedirect,
    });
    return () => {
      if (sessionsDebounceTimer !== null) window.clearTimeout(sessionsDebounceTimer);
      disconnect();
    };
  }, [authState, agents.length, activeAgent, loadSessions, checkAuthAndRedirect]);

  const refreshChanges = useCallback(async (ag: AgentId, sid: string | null) => {
    const seq = ++changesSeqRef.current;
    if (!sid) {
      setChanges(null);
      setChangesLoading(false);
      return;
    }
    setChangesLoading(true);
    try {
      const res = await api.getChanges(ag, sid);
      if (seq !== changesSeqRef.current) return;
      if (activeAgentRef.current !== ag || activeSessionIdRef.current !== sid) return;
      setChanges(res);
    } catch {
      if (seq !== changesSeqRef.current) return;
      if (activeAgentRef.current !== ag || activeSessionIdRef.current !== sid) return;
      setChanges(null);
    } finally {
      if (seq === changesSeqRef.current) setChangesLoading(false);
    }
  }, []);

  // Active session SSE stream
  useEffect(() => {
    if (authState !== 'ready' || !activeSessionId) {
      setSessionLoading(false);
      return;
    }
    let cancelled = false;
    let refreshSeq = 0;
    let refreshTimer: number | null = null;
    let changesTimer: number | null = null;
    let prevMsgSig = '';
    let gotInitialSnapshot = false;
    lastAppliedMetaRef.current = { sid: '', model: '', effort: '', perm: '' };
    lastMsgSigRef.current = '';
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    const pendingNow = pendingOptimisticRef.current;
    const keepOptimistic =
      pendingNow !== null &&
      pendingNow.agent === activeAgent &&
      pendingNow.sid === activeSessionId;
    if (keepOptimistic && pendingNow) {
      setMessages([pendingNow.msg]);
      setSessionLoading(false);
      setIsSessionRunning(true);
    } else {
      if (pendingNow && pendingNow.sid !== activeSessionId) {
        pendingOptimisticRef.current = null;
      }
      setMessages([]);
      setSessionLoading(true);
    }
    setLiveText('');
    setLiveReasoning('');
    setIsExternalRunning(false);
    setSessionError('');

    const scheduleChangesRefresh = () => {
      if (!drawerOpenRef.current || drawerTabRef.current !== 'changes') return;
      if (changesTimer !== null) return;
      changesTimer = window.setTimeout(() => {
        changesTimer = null;
        if (!cancelled) void refreshChanges(activeAgent, activeSessionId);
      }, 800);
    };

    const applySessionMeta = (sess: SessionDetail) => {
      setSessionDetail(sess);
      const arcRunning = Boolean(sess.active_job_id);
      const extRunning = Boolean(sess.external_running) || (sess.status === 'running' && !arcRunning);
      setIsSessionRunning(arcRunning);
      setIsExternalRunning(extRunning);
      const prev = lastAppliedMetaRef.current;
      const sameSid = prev.sid === sess.id;
      if (sess.model && (!sameSid || sess.model !== prev.model)) {
        setSelectedModel(sess.model);
      }
      if (sess.effort && (!sameSid || sess.effort !== prev.effort)) {
        setSelectedEffort(sess.effort);
      }
      if (sess.permission_mode && (!sameSid || sess.permission_mode !== prev.perm)) {
        setSelectedPermission(sess.permission_mode);
      }
      lastAppliedMetaRef.current = {
        sid: sess.id,
        model: sess.model || prev.model,
        effort: sess.effort || prev.effort,
        perm: sess.permission_mode || prev.perm,
      };
    };

    const refreshFull = async (opts?: { clearLive?: boolean }) => {
      const seq = ++refreshSeq;
      const clearLive = Boolean(opts?.clearLive);
      try {
        const res = await api.getSession(activeAgent, activeSessionId);
        if (cancelled) {
          if (clearLive) {
            setLiveText('');
            setLiveReasoning('');
          }
          return;
        }
        if (seq !== refreshSeq) {
          if (clearLive) {
            pendingOptimisticRef.current = null;
            setLiveText('');
            setLiveReasoning('');
            setIsSessionRunning(false);
          }
          return;
        }
        gotInitialSnapshot = true;
        applySessionMeta(res.session);
        if (res.queue) applySessionQueue(res.queue);
        const msgs = mergeWithOptimistic(activeAgent, activeSessionId, res.messages || []);
        const sig = messageListSignature(msgs);
        lastMsgSigRef.current = sig;
        prevMsgSig = sig;
        if (clearLive) {
          pendingOptimisticRef.current = null;
          setLiveText('');
          setLiveReasoning('');
          setIsSessionRunning(Boolean(res.session.active_job_id));
        }
        setMessages(msgs);
      } catch (err) {
        if (cancelled) {
          if (clearLive) {
            setLiveText('');
            setLiveReasoning('');
          }
          return;
        }
        if (seq !== refreshSeq) {
          if (clearLive) {
            pendingOptimisticRef.current = null;
            setLiveText('');
            setLiveReasoning('');
            setIsSessionRunning(false);
          }
          return;
        }
        if (err instanceof UnauthorizedError) setAuthState('login');
        if (!gotInitialSnapshot && !(err instanceof UnauthorizedError)) {
          const msg = err instanceof Error ? err.message : '';
          if (/不存在|not found|404/i.test(msg)) {
            saveSavedSession(activeAgent, null);
            syncUrlState(activeAgent, null, config?.mode === 'single');
            setActiveSessionId(null);
            setSessionDetail(null);
            setSessionLoading(false);
            return;
          }
        }
        if (clearLive) {
          pendingOptimisticRef.current = null;
          setLiveText('');
          setLiveReasoning('');
          setIsSessionRunning(false);
        }
      } finally {
        if (!cancelled && seq === refreshSeq) setSessionLoading(false);
      }
    };

    const scheduleRefreshFull = () => {
      if (refreshTimer !== null) return;
      refreshTimer = window.setTimeout(() => {
        refreshTimer = null;
        if (!cancelled) void refreshFull();
      }, 300);
    };

    void refreshChanges(activeAgent, activeSessionId);

    const disconnect = connectSessionEvents(activeAgent, activeSessionId, {
      onEvent: (ev, data) => {
        if (cancelled) return;
        if (ev === 'snapshot') {
          if (data.error && !gotInitialSnapshot) {
            saveSavedSession(activeAgent, null);
            syncUrlState(activeAgent, null, config?.mode === 'single');
            setActiveSessionId(null);
            setSessionDetail(null);
            setSessionLoading(false);
            return;
          }
          const snapSess = data.session as SessionDetail | undefined;
          const snapMsgs = mergeWithOptimistic(
            activeAgent,
            activeSessionId,
            (data.messages || []) as ChatMessage[]
          );
          const isInitial = !gotInitialSnapshot;
          gotInitialSnapshot = true;
          if (snapSess) {
            applySessionMeta(snapSess);
          }
          if (data.queue) {
            applySessionQueue(data.queue as SessionQueueState);
          }
          const sig = messageListSignature(snapMsgs);
          if (isInitial || sig !== lastMsgSigRef.current) {
            setMessages(snapMsgs);
          }
          lastMsgSigRef.current = sig;
          setSessionLoading(false);
          if (prevMsgSig && sig !== prevMsgSig) {
            scheduleChangesRefresh();
          }
          prevMsgSig = sig;
          return;
        }
        if (ev === 'status') {
          const arcRunning = Boolean(data.active_job_id) || data.status === 'running';
          setIsSessionRunning(arcRunning);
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
          scheduleRefreshFull();
          return;
        }
        if (ev === 'queue_updated') {
          applySessionQueue(data as unknown as SessionQueueState);
          return;
        }
        if (ev === 'done' || ev === 'error') {
          if (refreshTimer !== null) {
            window.clearTimeout(refreshTimer);
            refreshTimer = null;
          }
          if (ev === 'error') {
            pendingOptimisticRef.current = null;
            setIsSessionRunning(false);
            setLiveText('');
            setLiveReasoning('');
            const errText = String(data.error || '').trim();
            if (errText) setSessionError(errText);
            void refreshFull();
            void refreshChanges(activeAgent, activeSessionId);
          } else {
            setSessionError('');
            void refreshFull({ clearLive: true });
            void refreshChanges(activeAgent, activeSessionId);
          }
        }
      },
      onError: () => {
        if (!cancelled && !gotInitialSnapshot) {
          void refreshFull();
        }
      },
      onAuthCheck: checkAuthAndRedirect,
    });

    return () => {
      cancelled = true;
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      if (changesTimer !== null) window.clearTimeout(changesTimer);
      disconnect();
    };
  }, [authState, activeAgent, activeSessionId, refreshChanges, config?.mode, applySessionQueue, checkAuthAndRedirect]);

  // Visibility / Focus silent sync fallback
  useEffect(() => {
    if (authState !== 'ready') return;
    const silentSync = async () => {
      const now = Date.now();
      if (now - lastFocusSyncRef.current < 2000) return;
      lastFocusSyncRef.current = now;
      const ag = activeAgentRef.current;
      void loadSessions(ag, searchQueryRef.current, filterKeyRef.current, { silent: true });
      const sid = activeSessionIdRef.current;
      if (!sid) return;
      try {
        const res = await api.getSession(ag, sid);
        if (activeAgentRef.current !== ag || activeSessionIdRef.current !== sid) return;
        const sess = res.session;
        const prevSess = sessionDetailRef.current;
        const sessChanged =
          !prevSess ||
          prevSess.id !== sess.id ||
          prevSess.title !== sess.title ||
          prevSess.status !== sess.status ||
          prevSess.active_job_id !== sess.active_job_id ||
          prevSess.external_running !== sess.external_running ||
          prevSess.message_count !== sess.message_count;
        if (sessChanged) {
          setSessionDetail(sess);
        }
        const arcRunning = Boolean(sess.active_job_id);
        const extRunning =
          Boolean(sess.external_running) || (sess.status === 'running' && !arcRunning);
        const pOpt = pendingOptimisticRef.current;
        const hasPendingSend = Boolean(pOpt && pOpt.agent === ag && (pOpt.sid === null || pOpt.sid === sid));
        if (!hasPendingSend) {
          setIsSessionRunning(arcRunning);
        }
        setIsExternalRunning(extRunning);
        const nextMsgs = mergeWithOptimistic(ag, sid, res.messages || []);
        const nextSig = messageListSignature(nextMsgs);
        if (nextSig !== lastMsgSigRef.current) {
          setMessages(nextMsgs);
          lastMsgSigRef.current = nextSig;
        }
        if (res.queue) applySessionQueue(res.queue);
        if (drawerOpenRef.current && drawerTabRef.current === 'changes') {
          void refreshChanges(ag, sid);
        }
      } catch (err) {
        if (err instanceof UnauthorizedError) setAuthState('login');
      }
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') void silentSync();
    };
    const onFocus = () => {
      void silentSync();
    };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', onFocus);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', onFocus);
    };
  }, [authState, loadSessions, refreshChanges, applySessionQueue]);

  const currentAgentMeta = useMemo(
    () => agents.find((a) => a.id === activeAgent),
    [agents, activeAgent]
  );
  const currentBrand = useMemo(
    () => config?.brands.find((b) => b.id === activeAgent),
    [config, activeAgent]
  );

  const openWorkspaceDrawer = useCallback((nextTab?: DrawerTab) => {
    if (nextTab) setDrawerTab(nextTab);
    setDrawerOpen(true);
    if (isMediumDesktopViewport()) {
      setSidebarCollapsed(true);
    }
  }, []);

  const toggleWorkspaceDrawer = useCallback(() => {
    if (drawerOpenRef.current) {
      setDrawerOpen(false);
    } else {
      openWorkspaceDrawer();
    }
  }, [openWorkspaceDrawer]);

  const handleSwitchAgent = (id: AgentId) => {
    if (id === activeAgent) return;
    pendingOptimisticRef.current = null;
    pendingNewJobRef.current = null;
    localStorage.setItem('arc2-active-agent', id);
    setSessionsLoading(true);
    setActiveAgent(id);
    setActiveSessionId(null);
    setSessionDetail(null);
    setMessages([]);
    setSessions([]);
    setSessionLoading(false);
    setLiveText('');
    setLiveReasoning('');
    setChanges(null);
    setPreviewTarget(null);
    setModelGroups([]);
    setSelectedModel('');
    setEffortOptions([]);
    setSelectedEffort('');
    setWorkspaces([]);
    setSelectedWorkspace('');
    setFilterKey('');
    setSearchQuery('');
    setIsSessionRunning(false);
    setIsExternalRunning(false);
    setSessionError('');
    lastMsgSigRef.current = '';
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    setRewindTarget(null);
    setRewindError('');
  };

  const handleNewChat = () => {
    pendingOptimisticRef.current = null;
    pendingNewJobRef.current = null;
    setActiveSessionId(null);
    setSessionDetail(null);
    setMessages([]);
    setSessionLoading(false);
    setLiveText('');
    setLiveReasoning('');
    setIsSessionRunning(false);
    setIsExternalRunning(false);
    setSessionError('');
    lastMsgSigRef.current = '';
    setChanges(null);
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    setRewindTarget(null);
    setRewindError('');
  };

  const handleSend = async (text: string, atts: PendingAttachment[]) => {
    const sentAgent = activeAgent;
    setSessionError('');
    const imgAtt = atts.find((a) => a.is_image);
    const fileAtt = atts.find((a) => !a.is_image);
    const tempId = `temp-${Date.now()}`;
    const optimisticMsg: ChatMessage = {
      id: tempId,
      role: 'user',
      content: text,
      files: atts.map((a) => ({ name: a.name, path: a.path, is_image: a.is_image })),
    };
    const sentPayload: LastSentPayload = {
      text,
      image: imgAtt?.path || '',
      image_name: imgAtt?.name || '',
      file: fileAtt?.path || '',
      file_name: fileAtt?.name || '',
      permission_mode: selectedPermission,
      sent_at: Date.now() / 1000,
    };
    lastSentRef.current = {
      agent: sentAgent,
      sid: activeSessionId || '',
      payload: sentPayload,
    };

    if (!activeSessionId) {
      setIsSessionRunning(true);
      pendingOptimisticRef.current = {
        agent: sentAgent,
        sid: null,
        msg: optimisticMsg,
        baseUserCount: 0,
      };
      pendingNewJobRef.current = null;
      setMessages([optimisticMsg]);
      const prevIds = new Set(sessionsRef.current.map((s) => s.id));
      try {
        const res = await api.newConversation(sentAgent, {
          text,
          model: selectedModel,
          effort: selectedEffort,
          permission_mode: selectedPermission,
          cwd: selectedWorkspace,
          image: imgAtt?.path || '',
          image_name: imgAtt?.name || '',
          file: fileAtt?.path || '',
          file_name: fileAtt?.name || '',
        });
        if (activeAgentRef.current !== sentAgent) return;
        if (res.session_id) {
          lastSentRef.current = { agent: sentAgent, sid: res.session_id, payload: sentPayload };
          if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
            pendingOptimisticRef.current.sid = res.session_id;
          }
          pendingNewJobRef.current = null;
          if (activeSessionIdRef.current === null) {
            setActiveSessionId(res.session_id);
          }
        } else {
          const pj = { agent: sentAgent, jobId: res.job_id || '', aborted: false };
          if (res.job_id) {
            pendingNewJobRef.current = pj;
          }
          const isAborted = () => pj.aborted || pendingNewJobRef.current?.aborted === true;
          let found = false;
          for (let i = 0; i < 60; i++) {
            if (isAborted() || activeAgentRef.current !== sentAgent) {
              if (pj.aborted && res.job_id) {
                const lateJob = await api.getJob(sentAgent, res.job_id).catch(() => null);
                if (lateJob?.session_id) {
                  void api.abortSession(sentAgent, lateJob.session_id).catch(() => {});
                }
              }
              pendingNewJobRef.current = null;
              return;
            }
            await new Promise((r) => setTimeout(r, 750));
            if (isAborted() || activeAgentRef.current !== sentAgent) {
              if (pj.aborted && res.job_id) {
                const lateJob = await api.getJob(sentAgent, res.job_id).catch(() => null);
                if (lateJob?.session_id) {
                  void api.abortSession(sentAgent, lateJob.session_id).catch(() => {});
                }
              }
              pendingNewJobRef.current = null;
              return;
            }
            const job = res.job_id
              ? await api.getJob(sentAgent, res.job_id).catch(() => null)
              : null;
            if (isAborted() || activeAgentRef.current !== sentAgent) {
              if (pj.aborted && job?.session_id) {
                void api.abortSession(sentAgent, job.session_id).catch(() => {});
              }
              pendingNewJobRef.current = null;
              return;
            }
            if (job?.status === 'error') {
              pendingNewJobRef.current = null;
              throw new Error(job.error || '任务执行失败');
            }
            if (job?.session_id) {
              void loadSessions(sentAgent, searchQueryRef.current, filterKeyRef.current);
              if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
                pendingOptimisticRef.current.sid = job.session_id;
              }
              pendingNewJobRef.current = null;
              if (activeSessionIdRef.current === null) {
                setActiveSessionId(job.session_id);
              }
              lastSentRef.current = { agent: sentAgent, sid: job.session_id, payload: sentPayload };
              found = true;
              break;
            }
            if (!job || i % 2 === 1 || job.status === 'done') {
              const lr = await api.listSessions(sentAgent, '', filterKeyRef.current);
              if (isAborted() || activeAgentRef.current !== sentAgent) {
                pendingNewJobRef.current = null;
                return;
              }
              const list = lr.sessions || [];
              if (!searchQueryRef.current.trim()) {
                setSessions(list);
              }
              const fresh = list.find((s) => !prevIds.has(s.id)) || null;
              if (fresh) {
                if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
                  pendingOptimisticRef.current.sid = fresh.id;
                }
                pendingNewJobRef.current = null;
                if (activeSessionIdRef.current === null) {
                  setActiveSessionId(fresh.id);
                }
                lastSentRef.current = { agent: sentAgent, sid: fresh.id, payload: sentPayload };
                found = true;
                break;
              }
            }
            if (job?.status === 'done') {
              pendingNewJobRef.current = null;
              throw new Error('任务已结束，但未检测到新会话');
            }
          }
          pendingNewJobRef.current = null;
          if (!found && activeAgentRef.current === sentAgent) {
            throw new Error('等待后台启动会话超时，请稍后刷新左侧列表查看');
          }
        }
      } catch (err) {
        pendingNewJobRef.current = null;
        if (activeAgentRef.current === sentAgent) {
          pendingOptimisticRef.current = null;
          setIsSessionRunning(false);
          setMessages((prev) => prev.filter((m) => m.id !== tempId));
        }
        throw err;
      }
      return;
    }

    const originSid = activeSessionId;
    const baseUserCount = messages.filter(
      (m) => m.role === 'user' && !String(m.id).startsWith('temp-')
    ).length;
    pendingOptimisticRef.current = {
      agent: sentAgent,
      sid: activeSessionId,
      msg: optimisticMsg,
      baseUserCount,
    };
    setIsSessionRunning(true);
    setMessages((prev) => [...prev, optimisticMsg]);
    try {
      await api.sendMessage(sentAgent, activeSessionId, {
        text,
        permission_mode: selectedPermission,
        image: imgAtt?.path || '',
        image_name: imgAtt?.name || '',
        file: fileAtt?.path || '',
        file_name: fileAtt?.name || '',
      });
    } catch (err) {
      if (activeAgentRef.current === sentAgent && activeSessionIdRef.current === originSid) {
        pendingOptimisticRef.current = null;
        setIsSessionRunning(false);
        setMessages((prev) => prev.filter((m) => m.id !== tempId));
      }
      throw err;
    }
  };

  const handleAbort = async () => {
    const ag = activeAgent;
    const sid = activeSessionId;
    const hadQueued = sessionQueue.items.length > 0;
    if (sid) {
      let res: Awaited<ReturnType<typeof api.abortSession>> | null = null;
      try {
        res = await api.abortSession(ag, sid);
      } catch {
        // ignore
      }
      if (res?.queue) setSessionQueue(res.queue);
      setIsSessionRunning(false);
      let sent: LastSentPayload | null = res?.last_sent || null;
      if (!sent && lastSentRef.current && lastSentRef.current.agent === ag && lastSentRef.current.sid === sid) {
        sent = lastSentRef.current.payload;
      }
      if (!sent) {
        const lastUser = [...messages].reverse().find((m) => m.role === 'user' && m.content);
        if (lastUser) {
          const imgF = lastUser.files?.find((f) => f.is_image);
          const fileF = lastUser.files?.find((f) => !f.is_image);
          sent = {
            text: lastUser.content,
            image: imgF?.path || '',
            image_name: imgF?.name || '',
            file: fileF?.path || '',
            file_name: fileF?.name || '',
          };
        }
      }
      const restoreText = sent?.text || '';
      const restoreAtts: PendingAttachment[] = [];
      if (sent?.image) {
        restoreAtts.push({
          name: sent.image_name || sent.image.split(/[\\/]/).pop() || 'image',
          path: sent.image,
          is_image: true,
          size: 0,
        });
      }
      if (sent?.file) {
        restoreAtts.push({
          name: sent.file_name || sent.file.split(/[\\/]/).pop() || 'file',
          path: sent.file,
          is_image: false,
          size: 0,
        });
      }
      const canRestore = Boolean(restoreText.trim() || restoreAtts.length > 0);
      const msgBase = hadQueued ? '已停止当前任务，待发队列已暂停' : '已停止当前任务';
      if (canRestore) {
        pushToast(msgBase, {
          actionLabel: '撤回原文到输入框',
          onAction: () => {
            triggerRestoreDraft(restoreText, restoreAtts, 'append');
            pushToast('已撤回原输入内容');
          },
          durationMs: 9000,
        });
      } else if (hadQueued) {
        pushToast(msgBase);
      }
      return;
    }
    const pj = pendingNewJobRef.current;
    if (pj && pj.agent === ag) {
      pj.aborted = true;
      await api.abortJob(ag, pj.jobId).catch(() => {});
      pendingNewJobRef.current = null;
      pendingOptimisticRef.current = null;
      setIsSessionRunning(false);
    }
  };

  const handleEnqueue = async (text: string, atts: PendingAttachment[]) => {
    if (!activeSessionId) throw new Error('当前无法加入队列');
    const ag = activeAgent;
    const sid = activeSessionId;
    const imgAtt = atts.find((a) => a.is_image);
    const fileAtt = atts.find((a) => !a.is_image);
    const res = await api.enqueueMessage(ag, sid, {
      text,
      permission_mode: selectedPermission,
      image: imgAtt?.path || '',
      image_name: imgAtt?.name || '',
      file: fileAtt?.path || '',
      file_name: fileAtt?.name || '',
    });
    if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
      setSessionQueue(res.queue);
      pushToast(`已加入待发队列（共 ${res.queue.items.length} 条）`);
    }
  };

  const handleRemoveQueueItem = async (item: QueuedMessage, restore: boolean) => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.removeQueuedItem(ag, sid, item.id);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
      }
      if (restore) {
        const atts: PendingAttachment[] = [];
        if (item.image) {
          atts.push({
            name: item.image_name || item.image.split(/[\\/]/).pop() || 'image',
            path: item.image,
            is_image: true,
            size: 0,
          });
        }
        if (item.file) {
          atts.push({
            name: item.file_name || item.file.split(/[\\/]/).pop() || 'file',
            path: item.file,
            is_image: false,
            size: 0,
          });
        }
        triggerRestoreDraft(item.text || '', atts, 'append');
        pushToast('已撤回至输入框');
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '撤回失败');
    }
  };

  const handlePrioritizeQueueItem = async (itemId: string) => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.prioritizeQueuedItem(ag, sid, itemId);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '置顶失败');
    }
  };

  const handleSendNowQueueItem = async (itemId: string) => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.sendNowQueuedItem(ag, sid, itemId);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
        lastQueuePausedReasonRef.current = '';
        pushToast('已打断当前任务并立即发送队列项');
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '插队发送失败');
    }
  };

  const handlePauseQueue = async () => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.pauseQueue(ag, sid);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '暂停队列失败');
    }
  };

  const handleResumeQueue = async () => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.resumeQueue(ag, sid);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
        lastQueuePausedReasonRef.current = '';
        pushToast('已恢复自动发送队列');
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '恢复队列失败');
    }
  };

  const handleClearQueue = async () => {
    if (!activeSessionId) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    try {
      const res = await api.clearQueue(ag, sid);
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        setSessionQueue(res.queue);
        lastQueuePausedReasonRef.current = '';
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '清空队列失败');
    }
  };

  const canRetryLast = Boolean(
    !isSessionRunning &&
      (sessionQueue.last_sent?.text?.trim() ||
        (!activeSessionId && lastSentRef.current?.agent === activeAgent && lastSentRef.current.payload.text.trim()))
  );

  const handleRetryLast = async () => {
    const payload =
      sessionQueue.last_sent ||
      (lastSentRef.current?.agent === activeAgent ? lastSentRef.current.payload : null);
    if (!payload) return;
    const atts: PendingAttachment[] = [];
    if (payload.image) {
      atts.push({
        name: payload.image_name || payload.image.split(/[\\/]/).pop() || 'image',
        path: payload.image,
        is_image: true,
        size: 0,
      });
    }
    if (payload.file) {
      atts.push({
        name: payload.file_name || payload.file.split(/[\\/]/).pop() || 'file',
        path: payload.file,
        is_image: false,
        size: 0,
      });
    }
    await handleSend(payload.text || '', atts);
  };

  const handleOpenRewind = (msg: ChatMessage) => {
    if (!activeSessionId) return;
    const idx = messages.findIndex(
      (m) => m.id === msg.id || (msg.rewind_token && m.rewind_token === msg.rewind_token)
    );
    const removedCount = idx >= 0 ? messages.length - idx : 1;
    let turnIndex = 0;
    const limit = idx >= 0 ? idx : messages.length;
    for (let i = 0; i < limit; i++) {
      if (messages[i]?.role === 'user') turnIndex += 1;
    }
    const ag = activeAgent;
    const sid = activeSessionId;
    const offset = sessionDetailRef.current?.user_turn_offset ?? 0;
    const absTurnIndex = offset + turnIndex;
    const seq = ++rewindPreviewSeqRef.current;
    setRewindError('');
    setRewriteReset();
    setRewindTarget({ msg, removedCount, turnIndex: absTurnIndex });

    setRewindPreview(null);
    setRewindPreviewLoading(true);
    api
      .getRewindPreview(ag, sid, absTurnIndex)
      .then((prev) => {
        if (seq !== rewindPreviewSeqRef.current) return;
        if (activeAgentRef.current !== ag || activeSessionIdRef.current !== sid) return;
        setRewindPreview(prev);
      })
      .catch(() => {
        if (seq !== rewindPreviewSeqRef.current) return;
        if (activeAgentRef.current !== ag || activeSessionIdRef.current !== sid) return;
        setRewindPreview({
          has_checkpoint: false,
          files: [],
          reason: '无法读取工作区文件快照信息，仅支持撤回对话历史。',
        });
      })
      .finally(() => {
        if (seq === rewindPreviewSeqRef.current && activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
          setRewindPreviewLoading(false);
        }
      });
  };

  const setRewriteReset = () => {
    setRestoreFiles(false);
  };

  const handleConfirmRewind = async () => {
    if (!rewindTarget || !activeSessionId || rewinding) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    setRewinding(true);
    setRewindError('');
    try {
      const token = rewindTarget.msg.rewind_token || '';
      const res = await api.rewindSession(
        ag,
        sid,
        token,
        {
          fallbackText: rewindTarget.msg.content || '',
          turnIndex: rewindTarget.turnIndex,
          restoreFiles,
        }
      );
      let postRefreshFailed = false;
      try {
        const sessRes = await api.getSession(ag, sid);
        if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
          setSessionDetail(sessRes.session);
          setMessages(sessRes.messages || []);
          lastMsgSigRef.current = messageListSignature(sessRes.messages || []);
          if (sessRes.queue) applySessionQueue(sessRes.queue);
        }
        await loadSessions(ag, searchQueryRef.current, filterKeyRef.current, { silent: true });
        if (restoreFiles) {
          void refreshChanges(ag, sid);
        }
      } catch {
        postRefreshFailed = true;
      }
      triggerRestoreDraft(res.text || rewindTarget.msg.content || '', [], 'append');
      setRewindTarget(null);
      setRewindPreview(null);
      setRewriteReset();
      const fr = res.file_restore;
      if (postRefreshFailed) {
        pushToast('已撤回，刷新会话时网络波动，请稍候自动同步');
      } else if (restoreFiles && fr?.ok) {
        pushToast(`已撤回对话并还原文件（${fr.restored ?? 0} 个还原，${fr.deleted ?? 0} 个移除），原文已填回输入框`);
      } else if (restoreFiles && fr && fr.ok === false) {
        pushToast(`已撤回对话，但文件还原失败：${fr.error || '未知错误'}`);
      } else {
        pushToast('已撤回该条及后续对话，原文已填回输入框');
      }
    } catch (err) {
      setRewindError(err instanceof Error ? err.message : '撤回失败');
    } finally {
      setRewinding(false);
    }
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
          setAuthMethod('cookie');
          setAuthState('ready');
        }}
      />
    );
  }

  const headerTitle = (() => {
    if (sessionDetail && sessionDetail.id === activeSessionId && sessionDetail.title) {
      return sessionDetail.title;
    }
    if (activeSessionId) {
      const fromList = sessions.find((s) => s.id === activeSessionId)?.title;
      if (fromList) return fromList;
    }
    const p = pendingOptimisticRef.current;
    if (p && p.agent === activeAgent && (p.sid === null || p.sid === activeSessionId)) {
      const line = (p.msg.content || '').trim().split(/\r?\n/)[0]?.slice(0, 45);
      if (line) return line;
    }
    return activeSessionId ? '加载会话中...' : '新建任务';
  })();

  return (
    <div className={`app-shell${sidebarCollapsed ? ' sidebar-collapsed' : ''}`}>
      <Sidebar
        config={config}
        agents={agents}
        activeAgent={activeAgent}
        sessions={sessions}
        activeSessionId={activeSessionId}
        runningIds={runningIds}
        sessionsLoading={sessionsLoading}
        searchQuery={searchQuery}
        filterKey={filterKey}
        user={user}
        authMethod={authMethod}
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
          const ag = activeAgent;
          try {
            await api.pinSession(ag, sid, pinned);
            await loadSessions(ag, searchQueryRef.current, filterKeyRef.current);
          } catch (err) {
            pushToast(err instanceof Error ? err.message : '置顶操作失败');
          }
        }}
        onArchiveSession={async (sid, archived) => {
          const ag = activeAgent;
          try {
            await api.archiveSession(ag, sid, archived);
            if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) handleNewChat();
            await loadSessions(ag, searchQueryRef.current, filterKeyRef.current);
          } catch (err) {
            pushToast(err instanceof Error ? err.message : '归档操作失败');
          }
        }}
        onCycleTheme={handleCycleTheme}
        onOpenCmdPalette={() => setCmdOpen(true)}
        onLogout={async () => {
          await api.logout().catch(() => {});
          pendingOptimisticRef.current = null;
          pendingNewJobRef.current = null;
          setBooted(false);
          try {
            const url = new URL(location.href);
            url.searchParams.delete('session');
            window.history.replaceState(null, '', `${url.pathname}${url.search}${url.hash}`);
          } catch {
            // ignore
          }
          setActiveSessionId(null);
          setSessionDetail(null);
          setMessages([]);
          setSessions([]);
          setSessionLoading(false);
          setLiveText('');
          setLiveReasoning('');
          setIsSessionRunning(false);
          setIsExternalRunning(false);
          lastMsgSigRef.current = '';
          setChanges(null);
          setPreviewTarget(null);
          setDrawerOpen(false);
          setCmdOpen(false);
          setRenameTarget(null);
          setRewindTarget(null);
          setRewindError('');
          setSessionQueue(EMPTY_QUEUE);
          lastQueuePausedReasonRef.current = '';
          setAuthMethod('');
          setAuthState('login');
        }}
      />

      <main className="main-stage">
        <SessionHeader
          title={headerTitle}
          session={sessionDetail}
          isRunning={isSessionRunning}
          changedCount={changes?.summary.files || 0}
          drawerOpen={drawerOpen}
          sidebarCollapsed={sidebarCollapsed}
          onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          onExpandDesktopSidebar={() => {
            setSidebarCollapsed(false);
            if (isMediumDesktopViewport() && drawerOpen) setDrawerOpen(false);
          }}
          onToggleDrawer={toggleWorkspaceDrawer}
          onAbort={() => void handleAbort()}
        />

        <MessageStream
          agent={currentAgentMeta}
          brand={currentBrand}
          agentId={activeAgent}
          sessionId={activeSessionId}
          loading={sessionLoading}
          messages={messages}
          liveText={liveText}
          liveReasoning={liveReasoning}
          isRunning={isSessionRunning}
          isExternalRunning={isExternalRunning}
          onPreviewFile={(target) => {
            setPreviewTarget(target);
            openWorkspaceDrawer('preview');
          }}
          onRestoreText={(txt) => {
            triggerRestoreDraft(txt, [], 'append');
            pushToast('已填回输入框');
          }}
          onRewindMessage={handleOpenRewind}
          canRewind={Boolean(currentAgentMeta?.capabilities.rewind)}
          onCopied={() => pushToast('已复制到剪贴板')}
        />

        <Composer
          agentId={activeAgent}
          agent={currentAgentMeta}
          isNewSession={!activeSessionId}
          sessionId={activeSessionId}
          isRunning={isSessionRunning}
          isExternalRunning={isExternalRunning}
          modelGroups={modelGroups}
          selectedModel={selectedModel}
          effortOptions={effortOptions}
          selectedEffort={selectedEffort}
          selectedPermission={selectedPermission}
          workspaces={workspaces}
          selectedWorkspace={selectedWorkspace}
          queue={sessionQueue}
          restoreDraft={restoreDraft}
          onModelChange={async (m) => {
            setSelectedModel(m);
            if (activeSessionId) {
              try {
                setSessionError('');
                await api.switchModel(activeAgent, activeSessionId, m);
                pushToast('已切换模型');
              } catch (err) {
                setSessionError(err instanceof Error ? err.message : '切换模型失败');
              }
            }
          }}
          onEffortChange={async (ef) => {
            setSelectedEffort(ef);
            if (activeSessionId) {
              try {
                setSessionError('');
                await api.switchEffort(activeAgent, activeSessionId, { effort: ef });
                pushToast('推理强度已更新');
              } catch (err) {
                setSessionError(err instanceof Error ? err.message : '切换推理强度失败');
              }
            }
          }}
          onPermissionChange={async (pm) => {
            setSelectedPermission(pm);
            if (activeSessionId) {
              try {
                setSessionError('');
                await api.switchEffort(activeAgent, activeSessionId, { permission_mode: pm });
                pushToast('权限模式已更新');
              } catch (err) {
                setSessionError(err instanceof Error ? err.message : '切换权限模式失败');
              }
            }
          }}
          onWorkspaceChange={setSelectedWorkspace}
          onSend={handleSend}
          onEnqueue={handleEnqueue}
          onRemoveQueueItem={handleRemoveQueueItem}
          onPrioritizeQueueItem={handlePrioritizeQueueItem}
          onSendNowQueueItem={handleSendNowQueueItem}
          onPauseQueue={handlePauseQueue}
          onResumeQueue={handleResumeQueue}
          onClearQueue={handleClearQueue}
          onDismissError={() => setSessionError('')}
          onRetryLast={handleRetryLast}
          canRetryLast={canRetryLast}
          onPreviewAttachment={(att) => {
            const dot = att.name.lastIndexOf('.');
            const ext = dot > 0 ? att.name.slice(dot).toLowerCase() : '';
            setPreviewTarget({ name: att.name, path: att.path, ext });
            openWorkspaceDrawer('preview');
          }}
          onAbort={() => void handleAbort()}
          externalError={sessionError}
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
        onToggleDrawer={toggleWorkspaceDrawer}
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
          await loadSessions(activeAgent, searchQuery, filterKey);
        }}
      />

      <RewindDialog
        open={Boolean(rewindTarget)}
        targetContent={rewindTarget?.msg.content || ''}
        removedCount={rewindTarget?.removedCount || 1}
        preview={rewindPreview}
        previewLoading={rewindPreviewLoading}
        restoreFiles={restoreFiles}
        saving={rewinding}
        error={rewindError}
        onRestoreFilesChange={setRestoreFiles}
        onClose={() => {
          if (!rewinding) {
            setRewindTarget(null);
            setRewindPreview(null);
            setRewindError('');
            setRewriteReset();
          }
        }}
        onConfirm={() => void handleConfirmRewind()}
      />

      {toasts.length > 0 ? (
        <div className="toast-stack" role="status" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className="toast-item">
              <span className="toast-msg">{t.message}</span>
              {t.actionLabel && t.onAction ? (
                <button
                  type="button"
                  className="toast-action-btn"
                  onClick={() => {
                    setToasts((prev) => prev.filter((x) => x.id !== t.id));
                    t.onAction?.();
                  }}
                >
                  {t.actionLabel}
                </button>
              ) : null}
              <button
                type="button"
                className="toast-close-btn"
                aria-label="关闭提示"
                onClick={() => setToasts((prev) => prev.filter((x) => x.id !== t.id))}
              >
                <X size={13} />
              </button>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}
export default App;
