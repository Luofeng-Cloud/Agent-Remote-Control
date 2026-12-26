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
  ForkContextPayload,
  LastSentPayload,
  ModelGroup,
  PendingAttachment,
  PreviewTarget,
  QueuedMessage,
  RewindPreview,
  SessionDetail,
  SessionQueueState,
  SessionSummary,
  SseConnectionState,
  ToastItem,
  WorkspaceChanges,
  WorkspaceOption,
} from './types';
import {
  api,
  apiUrl,
  KNOWN_AGENT_IDS,
  parseLocationPath,
  setServerAgentSubpath,
  setUnauthorizedHandler,
  UnauthorizedError,
} from './lib/api';
import { connectGlobalEvents, connectSessionEvents, type SseConnection } from './lib/sse';
import {
  notifyTaskOutcome,
  readAlertsEnabled,
  requestBrowserNotificationPermission,
  writeAlertsEnabled,
} from './lib/alerts';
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
import { RewindDialog, type RewindConfirmAction } from './components/RewindDialog';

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

function readQueryParam(key: string): string {
  try {
    return new URLSearchParams(location.search).get(key) || '';
  } catch {
    return '';
  }
}

function getPathAgentSeg(): string {
  try {
    return parseLocationPath(location.pathname).agentSeg;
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
    const { basePrefix, agentSeg } = parseLocationPath(url.pathname);
    if (!isSingle) {
      if (agentSeg) {
        setServerAgentSubpath(agent);
        url.pathname = `${basePrefix}/${agent}/`;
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

function buildForkContextPrefix(
  allMessages: ChatMessage[],
  targetIdx: number,
  sourceTitle: string
): { prefix: string; turnCount: number } {
  const slice = targetIdx > 0 ? allMessages.slice(0, targetIdx) : [];
  const dialogMsgs = slice.filter(
    (m) => (m.role === 'user' || m.role === 'assistant') && Boolean((m.content || '').trim())
  );
  const totalUserCount = dialogMsgs.filter((m) => m.role === 'user').length;
  if (totalUserCount === 0) return { prefix: '', turnCount: 0 };

  const recent = dialogMsgs.slice(-10);
  const lines: string[] = [];
  let totalChars = 0;
  let carriedUserTurns = 0;
  for (const m of recent) {
    const label = m.role === 'user' ? '用户' : '助手';
    let txt = (m.content || '').trim().replace(/\s+/g, ' ');
    if (txt.length > 320) txt = `${txt.slice(0, 320)}…`;
    const row = `${label}: ${txt}`;
    if (totalChars + row.length > 3000 && lines.length > 0) break;
    lines.push(row);
    totalChars += row.length;
    if (m.role === 'user') carriedUserTurns += 1;
  }
  if (lines.length === 0) return { prefix: '', turnCount: 0 };
  const safeTitle = (sourceTitle || '原会话').slice(0, 40);
  const prefix = [
    `[分支继续说明：以下为原会话「${safeTitle}」在此轮之前的关键上下文，请在此基础上继续响应用户的新指令]`,
    ...lines,
    '[以上为历史上下文，以下是本轮新指令]',
  ].join('\n');
  return { prefix, turnCount: carriedUserTurns > 0 ? carriedUserTurns : 1 };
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
  const [tabDoneFlash, setTabDoneFlash] = useState<'done' | 'error' | null>(null);
  const [globalConnState, setGlobalConnState] = useState<SseConnectionState>('connecting');
  const [sessionConnState, setSessionConnState] = useState<SseConnectionState>('connected');
  const [alertsEnabled, setAlertsEnabled] = useState<boolean>(() => readAlertsEnabled());
  const [runStartedAt, setRunStartedAt] = useState<number | null>(null);
  const [activeToolStatus, setActiveToolStatus] = useState<{ name: string; status: string } | null>(null);
  const [forkContext, setForkContext] = useState<ForkContextPayload | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState<{ sid: string; title: string } | null>(null);
  const [rewindTarget, setRewindTarget] = useState<{
    msg: ChatMessage;
    msgIndex: number;
    removedCount: number;
    turnIndex: number;
    mode: 'native' | 'fork';
    intent: 'rewind' | 'regenerate';
    priorTurnCount: number;
  } | null>(null);
  const [rewindEditedText, setRewindEditedText] = useState('');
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
  const forkContextRef = useRef(forkContext);
  forkContextRef.current = forkContext;
  const globalSseRef = useRef<SseConnection | null>(null);
  const sessionSseRef = useRef<SseConnection | null>(null);
  const lastAlertKeyRef = useRef('');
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
  const pendingNewJobRef = useRef<{
    seq: number;
    agent: AgentId;
    jobId: string;
    aborted: boolean;
    cancelled: boolean;
  } | null>(null);
  const newJobSeqRef = useRef(0);
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const agentsRef = useRef(agents);
  agentsRef.current = agents;
  const brandsRef = useRef(config?.brands);
  brandsRef.current = config?.brands;
  const changesSeqRef = useRef(0);
  const rewindPreviewSeqRef = useRef(0);
  const authCheckInFlightRef = useRef(false);

  const resetToLogin = useCallback((opts?: { clearUrlSession?: boolean }) => {
    if (pendingNewJobRef.current) {
      pendingNewJobRef.current.cancelled = true;
      pendingNewJobRef.current = null;
    }
    pendingOptimisticRef.current = null;
    if (metaAbortRef.current) {
      metaAbortRef.current.abort();
      metaAbortRef.current = null;
    }
    if (sessionsAbortRef.current) {
      sessionsAbortRef.current.abort();
      sessionsAbortRef.current = null;
    }
    setBooted(false);
    setAgents([]);
    if (opts?.clearUrlSession) {
      try {
        const url = new URL(location.href);
        url.searchParams.delete('session');
        window.history.replaceState(null, '', `${url.pathname}${url.search}${url.hash}`);
      } catch {
        // ignore
      }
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
    setSessionError('');
    setRunStartedAt(null);
    setActiveToolStatus(null);
    wasRunningRef.current = false;
    setTabDoneFlash(null);
    setForkContext(null);
    lastMsgSigRef.current = '';
    setChanges(null);
    setPreviewTarget(null);
    setDrawerOpen(false);
    setCmdOpen(false);
    setRenameTarget(null);
    setRewindTarget(null);
    setRewindEditedText('');
    setRewindPreview(null);
    setRewindPreviewLoading(false);
    setRewindError('');
    setRestoreFiles(false);
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    setAuthMethod('');
    setAuthState('login');
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => resetToLogin());
    return () => setUnauthorizedHandler(null);
  }, [resetToLogin]);

  const handleNewChat = useCallback(() => {
    if (pendingNewJobRef.current) {
      pendingNewJobRef.current.cancelled = true;
      pendingNewJobRef.current = null;
    }
    pendingOptimisticRef.current = null;
    wasRunningRef.current = false;
    if (filterKeyRef.current === 'archived') {
      setFilterKey('');
    }
    setActiveSessionId(null);
    setSessionDetail(null);
    setMessages([]);
    setSessionLoading(false);
    setLiveText('');
    setLiveReasoning('');
    setIsSessionRunning(false);
    setIsExternalRunning(false);
    setSessionError('');
    setRunStartedAt(null);
    setActiveToolStatus(null);
    setForkContext(null);
    lastMsgSigRef.current = '';
    setChanges(null);
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    setRenameTarget(null);
    setRewindTarget(null);
    setRewindEditedText('');
    setRewindPreview(null);
    setRewindPreviewLoading(false);
    setRewindError('');
    setRestoreFiles(false);
  }, []);

  const handleSelectSession = useCallback((sid: string) => {
    if (sid === activeSessionIdRef.current) return;
    if (pendingNewJobRef.current) {
      pendingNewJobRef.current.cancelled = true;
      pendingNewJobRef.current = null;
    }
    setRenameTarget(null);
    setRewindTarget(null);
    setRewindEditedText('');
    setRewindPreview(null);
    setRewindPreviewLoading(false);
    setRewindError('');
    setRestoreFiles(false);
    setForkContext(null);
    setRunStartedAt(null);
    setActiveToolStatus(null);
    setActiveSessionId(sid);
  }, []);

  const checkAuthAndRedirect = useCallback(() => {
    if (authCheckInFlightRef.current) return;
    authCheckInFlightRef.current = true;
    void api
      .getMe()
      .then((me) => {
        if (!me.authenticated) resetToLogin();
      })
      .catch(() => {
        // ignore transient network errors
      })
      .finally(() => {
        authCheckInFlightRef.current = false;
      });
  }, [resetToLogin]);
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
    const prefix = isSessionRunning
      ? '● '
      : tabDoneFlash === 'error'
        ? '✕ '
        : tabDoneFlash === 'done'
          ? '✓ '
          : '';
    document.title = `${prefix}${baseTitle}`;
    const iconMap = (window as { __ARC_ICONS__?: Record<string, string> }).__ARC_ICONS__ || {};
    const iconHref = meta?.icon || iconMap[activeAgent] || `icons/${activeAgent}.png`;
    updateFavicon(iconHref);
  }, [authState, activeAgent, agents, config, isSessionRunning, tabDoneFlash]);

  // Tab status indicator & elapsed timer tracking when running
  useEffect(() => {
    if (isSessionRunning) {
      wasRunningRef.current = true;
      setTabDoneFlash(null);
      setRunStartedAt((prev) => prev ?? Date.now());
    } else {
      setRunStartedAt(null);
      setActiveToolStatus(null);
      if (wasRunningRef.current) {
        wasRunningRef.current = false;
        if (document.hidden) setTabDoneFlash('done');
      }
    }
  }, [isSessionRunning]);

  useEffect(() => {
    const clearDone = () => setTabDoneFlash(null);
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
        if (document.querySelector('dialog[open]')) return;
        e.preventDefault();
        handleNewChat();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [authState, handleNewChat]);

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
      if (err instanceof UnauthorizedError) resetToLogin();
    }
  }, [resetToLogin]);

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
        if (err instanceof UnauthorizedError) resetToLogin();
      } finally {
        if (seq === sessionsSeqRef.current && !ac.signal.aborted) {
          setSessionsLoading(false);
        }
      }
    },
    [resetToLogin]
  );

  const refreshAgents = useCallback(async () => {
    try {
      const res = await api.getAgents();
      setAgents(sortAgentList(res.agents || []));
    } catch (err) {
      if (err instanceof UnauthorizedError) resetToLogin();
    }
  }, [resetToLogin]);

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
        if (err instanceof UnauthorizedError) resetToLogin();
      }
    };
    void boot();
    return () => {
      cancelled = true;
    };
  }, [authState, resetToLogin]);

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
    const conn = connectGlobalEvents(activeAgent, {
      onStateChange: setGlobalConnState,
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
    globalSseRef.current = conn;
    return () => {
      if (sessionsDebounceTimer !== null) window.clearTimeout(sessionsDebounceTimer);
      if (globalSseRef.current === conn) globalSseRef.current = null;
      conn.close();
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
      setSessionConnState('connected');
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
      setSessionDetail(null);
      setMessages([pendingNow.msg]);
      setSessionLoading(false);
      setIsSessionRunning(true);
    } else {
      if (pendingNow && pendingNow.sid !== activeSessionId) {
        pendingOptimisticRef.current = null;
      }
      wasRunningRef.current = false;
      setSessionDetail(null);
      setIsSessionRunning(false);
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

    const applySessionMeta = (sess: SessionDetail, keepRunning = false) => {
      setSessionDetail(sess);
      const arcRunning = Boolean(sess.active_job_id);
      const extRunning = Boolean(sess.external_running) || (sess.status === 'running' && !arcRunning);
      if (!keepRunning || arcRunning) {
        setIsSessionRunning(arcRunning);
      }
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
        if (cancelled || seq !== refreshSeq) {
          return;
        }
        gotInitialSnapshot = true;
        const msgs = mergeWithOptimistic(activeAgent, activeSessionId, res.messages || []);
        const pOpt = pendingOptimisticRef.current;
        const hasPendingSend = Boolean(
          pOpt && pOpt.agent === activeAgent && (pOpt.sid === null || pOpt.sid === activeSessionId)
        );
        applySessionMeta(res.session, hasPendingSend && !clearLive);
        if (res.queue) applySessionQueue(res.queue);
        const sig = messageListSignature(msgs);
        lastMsgSigRef.current = sig;
        prevMsgSig = sig;
        if (clearLive) {
          if (!res.session.active_job_id) {
            pendingOptimisticRef.current = null;
            setLiveText('');
            setLiveReasoning('');
            setIsSessionRunning(false);
          } else {
            setIsSessionRunning(true);
          }
        }
        setMessages(msgs);
      } catch (err) {
        if (cancelled || seq !== refreshSeq) {
          return;
        }
        if (err instanceof UnauthorizedError) {
          resetToLogin();
          return;
        }
        if (!gotInitialSnapshot) {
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

    const conn = connectSessionEvents(activeAgent, activeSessionId, {
      onStateChange: setSessionConnState,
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
          const pOpt = pendingOptimisticRef.current;
          const hasPendingSend = Boolean(
            pOpt && pOpt.agent === activeAgent && (pOpt.sid === null || pOpt.sid === activeSessionId)
          );
          if (snapSess) {
            applySessionMeta(snapSess, hasPendingSend);
            const arcRunning = Boolean(snapSess.active_job_id);
            const extRunning =
              Boolean(snapSess.external_running) || (snapSess.status === 'running' && !arcRunning);
            if (!arcRunning && !extRunning && !hasPendingSend) {
              setLiveText('');
              setLiveReasoning('');
            }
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
          if (arcRunning) setSessionError('');
          return;
        }
        if (ev === 'text_delta') {
          setActiveToolStatus(null);
          setLiveText(String(data.content || ''));
          return;
        }
        if (ev === 'reasoning_delta') {
          setLiveReasoning(String(data.reasoning || ''));
          return;
        }
        if (ev === 'tool_event') {
          const tname = String(data.name || '').trim();
          const tstatus = String(data.status || 'running').trim();
          if (tname) {
            setActiveToolStatus({ name: tname, status: tstatus });
          }
          scheduleRefreshFull();
          return;
        }
        if (ev === 'session_updated') {
          scheduleRefreshFull();
          if (data.files_restored) {
            void refreshChanges(activeAgent, activeSessionId);
          }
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
          setActiveToolStatus(null);
          const agentTitle =
            agentsRef.current.find((a) => a.id === activeAgent)?.label ||
            brandsRef.current?.find((b) => b.id === activeAgent)?.label ||
            activeAgent;
          const sessTitle =
            sessionDetailRef.current?.title ||
            sessionsRef.current.find((s) => s.id === activeSessionId)?.title ||
            '当前会话';
          const outcomeStatus = String(data.status || ev);
          const alertKey = `${activeAgent}:${activeSessionId}:${ev}:${outcomeStatus}:${Math.floor(Date.now() / 1500)}`;

          if (ev === 'error') {
            pendingOptimisticRef.current = null;
            setIsSessionRunning(false);
            setLiveText('');
            setLiveReasoning('');
            const errText = String(data.error || '').trim();
            if (errText) setSessionError(errText);
            if (document.hidden) setTabDoneFlash('error');
            if (lastAlertKeyRef.current !== alertKey) {
              lastAlertKeyRef.current = alertKey;
              notifyTaskOutcome('error', `${agentTitle} 执行出错`, `${sessTitle}：${errText || '任务失败'}`);
            }
            void refreshFull();
            void refreshChanges(activeAgent, activeSessionId);
          } else {
            setSessionError('');
            if (outcomeStatus !== 'aborted') {
              if (document.hidden) setTabDoneFlash('done');
              if (lastAlertKeyRef.current !== alertKey) {
                lastAlertKeyRef.current = alertKey;
                notifyTaskOutcome('done', `${agentTitle} 已完成回复`, sessTitle);
              }
            }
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
    sessionSseRef.current = conn;

    return () => {
      cancelled = true;
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      if (changesTimer !== null) window.clearTimeout(changesTimer);
      if (sessionSseRef.current === conn) sessionSseRef.current = null;
      conn.close();
    };
  }, [authState, activeAgent, activeSessionId, refreshChanges, config?.mode, applySessionQueue, checkAuthAndRedirect, resetToLogin]);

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
        const nextMsgs = mergeWithOptimistic(ag, sid, res.messages || []);
        const pOpt = pendingOptimisticRef.current;
        const hasPendingSend = Boolean(pOpt && pOpt.agent === ag && (pOpt.sid === null || pOpt.sid === sid));
        if (!hasPendingSend) {
          setIsSessionRunning(arcRunning);
          if (!arcRunning && !extRunning) {
            setLiveText('');
            setLiveReasoning('');
          }
        }
        setIsExternalRunning(extRunning);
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
        if (err instanceof UnauthorizedError) resetToLogin();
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
  }, [authState, loadSessions, refreshChanges, applySessionQueue, resetToLogin]);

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
    if (pendingNewJobRef.current) {
      pendingNewJobRef.current.cancelled = true;
      pendingNewJobRef.current = null;
    }
    pendingOptimisticRef.current = null;
    wasRunningRef.current = false;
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
    setRunStartedAt(null);
    setActiveToolStatus(null);
    setForkContext(null);
    lastMsgSigRef.current = '';
    setSessionQueue(EMPTY_QUEUE);
    lastQueuePausedReasonRef.current = '';
    setRenameTarget(null);
    setRewindTarget(null);
    setRewindEditedText('');
    setRewindPreview(null);
    setRewindPreviewLoading(false);
    setRewindError('');
    setRestoreFiles(false);
  };

  const handleSend = async (
    text: string,
    atts: PendingAttachment[],
    overrideOpts?: { forceNew?: boolean; cwd?: string; prefix?: string }
  ) => {
    const sentAgent = activeAgent;
    const isForceNew = Boolean(overrideOpts?.forceNew);
    const targetSid = isForceNew ? null : activeSessionId;
    const activeFork = !targetSid ? forkContextRef.current : null;
    const effectivePrefix =
      overrideOpts?.prefix !== undefined
        ? overrideOpts.prefix
        : activeFork && activeFork.agent === sentAgent
          ? activeFork.prefix
          : '';
    const payloadText = effectivePrefix && text ? `${effectivePrefix}\n\n${text}` : effectivePrefix || text;
    const effCwd = overrideOpts?.cwd ?? selectedWorkspace;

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
      sid: targetSid || '',
      payload: sentPayload,
    };

    if (!targetSid) {
      if (pendingNewJobRef.current) {
        pendingNewJobRef.current.cancelled = true;
      }
      const pj = {
        seq: ++newJobSeqRef.current,
        agent: sentAgent,
        jobId: '',
        aborted: false,
        cancelled: false,
      };
      pendingNewJobRef.current = pj;
      const isStale = () =>
        pj.aborted ||
        pj.cancelled ||
        pendingNewJobRef.current !== pj ||
        activeAgentRef.current !== sentAgent ||
        activeSessionIdRef.current !== null;

      setForkContext(null);
      setIsSessionRunning(true);
      pendingOptimisticRef.current = {
        agent: sentAgent,
        sid: null,
        msg: optimisticMsg,
        baseUserCount: 0,
      };
      setMessages([optimisticMsg]);
      const pollFilter = filterKeyRef.current === 'archived' ? '' : filterKeyRef.current;
      let prevIds: Set<string> | null =
        !searchQueryRef.current.trim() && filterKeyRef.current !== 'archived'
          ? new Set(sessionsRef.current.map((s) => s.id))
          : null;
      try {
        if (prevIds === null) {
          try {
            const baseList = await api.listSessions(sentAgent, '', pollFilter);
            if (isStale()) {
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              return;
            }
            prevIds = new Set((baseList.sessions || []).map((s) => s.id));
          } catch (err) {
            if (err instanceof UnauthorizedError) throw err;
            prevIds = null;
          }
        }
        const res = await api.newConversation(sentAgent, {
          text: payloadText,
          model: selectedModel,
          effort: selectedEffort,
          permission_mode: selectedPermission,
          cwd: effCwd,
          image: imgAtt?.path || '',
          image_name: imgAtt?.name || '',
          file: fileAtt?.path || '',
          file_name: fileAtt?.name || '',
        });
        pj.jobId = res.job_id || '';
        if (pj.aborted) {
          if (res.session_id) {
            void api.abortSession(sentAgent, res.session_id).catch(() => {});
          } else if (res.job_id) {
            void api.abortJob(sentAgent, res.job_id).catch(() => {});
          }
          if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
          return;
        }
        if (isStale()) {
          if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
          return;
        }
        if (res.session_id) {
          lastSentRef.current = { agent: sentAgent, sid: res.session_id, payload: sentPayload };
          if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
            pendingOptimisticRef.current.sid = res.session_id;
          }
          if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
          setActiveSessionId(res.session_id);
        } else {
          let found = false;
          for (let i = 0; i < 60; i++) {
            if (isStale()) {
              if (pj.aborted && res.job_id) {
                const lateJob = await api.getJob(sentAgent, res.job_id).catch(() => null);
                if (lateJob?.session_id) {
                  void api.abortSession(sentAgent, lateJob.session_id).catch(() => {});
                }
              }
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              return;
            }
            await new Promise((r) => setTimeout(r, 750));
            if (isStale()) {
              if (pj.aborted && res.job_id) {
                const lateJob = await api.getJob(sentAgent, res.job_id).catch(() => null);
                if (lateJob?.session_id) {
                  void api.abortSession(sentAgent, lateJob.session_id).catch(() => {});
                }
              }
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              return;
            }
            const job = res.job_id
              ? await api.getJob(sentAgent, res.job_id).catch(() => null)
              : null;
            if (isStale()) {
              if (pj.aborted && job?.session_id) {
                void api.abortSession(sentAgent, job.session_id).catch(() => {});
              }
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              return;
            }
            if (job?.status === 'error') {
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              throw new Error(job.error || '任务执行失败');
            }
            if (job?.session_id) {
              void loadSessions(sentAgent, searchQueryRef.current, filterKeyRef.current);
              if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
                pendingOptimisticRef.current.sid = job.session_id;
              }
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              setActiveSessionId(job.session_id);
              lastSentRef.current = { agent: sentAgent, sid: job.session_id, payload: sentPayload };
              found = true;
              break;
            }
            if (!job || i % 2 === 1 || job.status === 'done') {
              const lr = await api.listSessions(sentAgent, '', pollFilter);
              if (isStale()) {
                if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
                return;
              }
              const list = lr.sessions || [];
              if (!searchQueryRef.current.trim() && filterKeyRef.current !== 'archived') {
                setSessions(list);
              }
              const baselineIds = prevIds;
              const fresh = baselineIds ? list.find((s) => !baselineIds.has(s.id)) || null : null;
              if (fresh) {
                if (pendingOptimisticRef.current && pendingOptimisticRef.current.agent === sentAgent) {
                  pendingOptimisticRef.current.sid = fresh.id;
                }
                if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
                setActiveSessionId(fresh.id);
                lastSentRef.current = { agent: sentAgent, sid: fresh.id, payload: sentPayload };
                found = true;
                break;
              }
            }
            if (job?.status === 'done') {
              if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
              throw new Error('任务已结束，但未检测到新会话');
            }
          }
          if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
          if (!found && !isStale()) {
            throw new Error('等待后台启动会话超时，请稍后刷新左侧列表查看');
          }
        }
      } catch (err) {
        if (pendingNewJobRef.current === pj) pendingNewJobRef.current = null;
        if (err instanceof UnauthorizedError) {
          resetToLogin();
          return;
        }
        if (activeAgentRef.current === sentAgent && activeSessionIdRef.current === null && !pj.cancelled) {
          pendingOptimisticRef.current = null;
          setIsSessionRunning(false);
          setMessages((prev) => prev.filter((m) => m.id !== tempId));
        }
        throw err;
      }
      return;
    }

    const originSid = targetSid;
    const baseUserCount = messages.filter(
      (m) => m.role === 'user' && !String(m.id).startsWith('temp-')
    ).length;
    pendingOptimisticRef.current = {
      agent: sentAgent,
      sid: targetSid,
      msg: optimisticMsg,
      baseUserCount,
    };
    setIsSessionRunning(true);
    setMessages((prev) => [...prev, optimisticMsg]);
    try {
      await api.sendMessage(sentAgent, targetSid, {
        text,
        permission_mode: selectedPermission,
        image: imgAtt?.path || '',
        image_name: imgAtt?.name || '',
        file: fileAtt?.path || '',
        file_name: fileAtt?.name || '',
      });
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        resetToLogin();
        return;
      }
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
      } catch (err) {
        if (err instanceof UnauthorizedError) return;
      }
      if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
        if (res?.queue) setSessionQueue(res.queue);
        setIsSessionRunning(false);
        setLiveText('');
        setLiveReasoning('');
      }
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
      if (pj.jobId) {
        await api.abortJob(ag, pj.jobId).catch(() => {});
      }
      pendingNewJobRef.current = null;
      pendingOptimisticRef.current = null;
      setIsSessionRunning(false);
      setLiveText('');
      setLiveReasoning('');
      setMessages([]);
      const sent =
        lastSentRef.current && lastSentRef.current.agent === ag && !lastSentRef.current.sid
          ? lastSentRef.current.payload
          : null;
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
      if (restoreText.trim() || restoreAtts.length > 0) {
        pushToast('已停止当前任务', {
          actionLabel: '撤回原文到输入框',
          onAction: () => {
            triggerRestoreDraft(restoreText, restoreAtts, 'append');
            pushToast('已撤回原输入内容');
          },
          durationMs: 9000,
        });
      } else {
        pushToast('已停止当前任务');
      }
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
      if (err instanceof UnauthorizedError) return;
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
      if (err instanceof UnauthorizedError) return;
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
      if (err instanceof UnauthorizedError) return;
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
      if (err instanceof UnauthorizedError) return;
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
      if (err instanceof UnauthorizedError) return;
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
      if (err instanceof UnauthorizedError) return;
      pushToast(err instanceof Error ? err.message : '清空队列失败');
    }
  };

  const hasPayloadContent = (p?: LastSentPayload | null) =>
    Boolean(p && (p.text?.trim() || p.image || p.file));

  const fallbackLastSent =
    lastSentRef.current &&
    lastSentRef.current.agent === activeAgent &&
    lastSentRef.current.sid === (activeSessionId || '')
      ? lastSentRef.current.payload
      : null;

  const canRetryLast = Boolean(
    !isSessionRunning && (hasPayloadContent(sessionQueue.last_sent) || hasPayloadContent(fallbackLastSent))
  );

  const handleRetryLast = async () => {
    const payload = hasPayloadContent(sessionQueue.last_sent)
      ? sessionQueue.last_sent
      : hasPayloadContent(fallbackLastSent)
        ? fallbackLastSent
        : null;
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
    try {
      await handleSend(payload.text || '', atts);
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        resetToLogin();
        return;
      }
      setSessionError(err instanceof Error ? err.message : '重试发送失败');
    }
  };

  const handleOpenRewind = (msg: ChatMessage, intent: 'rewind' | 'regenerate' = 'rewind') => {
    if (!activeSessionId) return;
    const idx = messages.findIndex(
      (m) => m.id === msg.id || (msg.rewind_token && m.rewind_token === msg.rewind_token)
    );
    const msgIdx = idx >= 0 ? idx : Math.max(0, messages.length - 1);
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
    const nativeCapable = Boolean(currentAgentMeta?.capabilities.rewind && msg.rewind_token);
    const mode: 'native' | 'fork' = nativeCapable ? 'native' : 'fork';
    const seq = ++rewindPreviewSeqRef.current;
    const sourceTitle = sessionDetailRef.current?.title || sid.slice(0, 12);
    const priorTurnCount =
      mode === 'fork'
        ? buildForkContextPrefix(messages, msgIdx, sourceTitle).turnCount
        : turnIndex;
    setRewindError('');
    setRewriteReset();
    setRewindEditedText(msg.content || '');
    setRewindTarget({
      msg,
      msgIndex: msgIdx,
      removedCount,
      turnIndex: absTurnIndex,
      mode,
      intent,
      priorTurnCount,
    });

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
          reason: '无法读取工作区文件快照信息，仅支持回退对话。',
        });
      })
      .finally(() => {
        if (seq === rewindPreviewSeqRef.current && activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
          setRewindPreviewLoading(false);
        }
      });
  };

  const handleOpenRegenerate = () => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === 'user') {
        handleOpenRewind(messages[i], 'regenerate');
        return;
      }
    }
    pushToast('未找到可重新生成的上一条指令');
  };

  const setRewriteReset = () => {
    setRestoreFiles(false);
  };

  const handleConfirmRewind = async (action: RewindConfirmAction) => {
    if (!rewindTarget || !activeSessionId || rewinding) return;
    const ag = activeAgent;
    const sid = activeSessionId;
    const target = rewindTarget;
    const edited = rewindEditedText.trim();
    const fallbackPrompt = target.msg.content || '';
    const finalText = edited || fallbackPrompt;

    setRewinding(true);
    setRewindError('');
    try {
      if (action === 'files_only') {
        const fres = await api.restoreCheckpoint(ag, sid, target.turnIndex, false);
        if (!fres.ok) {
          setRewindError(fres.error || '还原文件快照失败');
          return;
        }
        setRewindTarget(null);
        setRewindEditedText('');
        setRewindPreview(null);
        setRewriteReset();
        if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
          void refreshChanges(ag, sid);
        }
        pushToast(`已仅还原工作区文件（${fres.restored ?? 0} 个还原，${fres.deleted ?? 0} 个移除），对话记录保持不变`);
        return;
      }

      if (target.mode === 'native') {
        const token = target.msg.rewind_token || '';
        const res = await api.rewindSession(
          ag,
          sid,
          token,
          {
            fallbackText: finalText,
            turnIndex: target.turnIndex,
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
          if (activeAgentRef.current === ag) {
            await loadSessions(ag, searchQueryRef.current, filterKeyRef.current, { silent: true });
          }
          if (restoreFiles && activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
            void refreshChanges(ag, sid);
          }
        } catch {
          postRefreshFailed = true;
        }
        const resolvedText = edited || res.text || fallbackPrompt;
        setRewindTarget(null);
        setRewindEditedText('');
        setRewindPreview(null);
        setRewriteReset();
        const fr = res.file_restore;

        if (action === 'resend' && resolvedText.trim()) {
          setRewinding(false);
          try {
            await handleSend(resolvedText, []);
            if (restoreFiles && fr?.ok) {
              pushToast(`已回退并还原文件（${fr.restored ?? 0} 还原/${fr.deleted ?? 0} 移除），正在重新生成`);
            } else {
              pushToast('已撤回并重新发送');
            }
          } catch (sendErr) {
            if (sendErr instanceof UnauthorizedError) return;
            const errMsg = sendErr instanceof Error ? sendErr.message : '重新发送失败';
            if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
              setSessionError(errMsg);
              triggerRestoreDraft(resolvedText, [], 'replace');
            }
            pushToast(`已撤回对话，但重新发送失败：${errMsg}`, { durationMs: 5000 });
          }
          return;
        }

        if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
          triggerRestoreDraft(resolvedText, [], 'replace');
        }
        if (postRefreshFailed) {
          pushToast('已撤回，刷新会话时网络波动，请稍候自动同步');
        } else if (restoreFiles && fr?.ok) {
          pushToast(`已撤回对话并还原文件（${fr.restored ?? 0} 个还原，${fr.deleted ?? 0} 个移除），原文已填回输入框`);
        } else if (restoreFiles && fr && fr.ok === false) {
          pushToast(`已撤回对话，但文件还原失败：${fr.error || '未知错误'}`);
        } else {
          pushToast('已撤回该条及后续对话，原文已填回输入框');
        }
        return;
      }

      // Safe fork-rewind mode (preserves original session untouched)
      let fileRestoreSummary = '';
      if (restoreFiles && rewindPreview?.has_checkpoint && (rewindPreview.files || []).length > 0) {
        const fres = await api.restoreCheckpoint(ag, sid, target.turnIndex, false);
        if (!fres.ok) {
          setRewindError(fres.error || '还原文件快照失败，已取消分支回退');
          return;
        }
        fileRestoreSummary = `并还原文件（${fres.restored ?? 0} 还原/${fres.deleted ?? 0} 移除）`;
        void refreshChanges(ag, sid);
      }

      const savedCwd = sessionDetailRef.current?.cwd || selectedWorkspace;
      const sourceTitle = sessionDetailRef.current?.title || sid.slice(0, 12);
      const { prefix, turnCount } = buildForkContextPrefix(messages, target.msgIndex, sourceTitle);

      if (pendingNewJobRef.current) {
        pendingNewJobRef.current.cancelled = true;
        pendingNewJobRef.current = null;
      }
      pendingOptimisticRef.current = null;
      wasRunningRef.current = false;
      setRewindTarget(null);
      setRewindEditedText('');
      setRewindPreview(null);
      setRewriteReset();
      activeSessionIdRef.current = null;
      setActiveSessionId(null);
      setSessionDetail(null);
      setMessages([]);
      setSessionLoading(false);
      setLiveText('');
      setLiveReasoning('');
      setIsSessionRunning(false);
      setIsExternalRunning(false);
      setSessionError('');
      setSessionQueue(EMPTY_QUEUE);
      lastMsgSigRef.current = '';
      if (savedCwd) setSelectedWorkspace(savedCwd);

      if (action === 'resend' && finalText.trim()) {
        setRewinding(false);
        pushToast(
          fileRestoreSummary
            ? `已开启分支会话${fileRestoreSummary}，正在重新发送`
            : '已保留原会话并开启干净分支重新发送'
        );
        void handleSend(finalText, [], { forceNew: true, cwd: savedCwd, prefix }).catch((sendErr) => {
          if (sendErr instanceof UnauthorizedError) return;
          const errMsg = sendErr instanceof Error ? sendErr.message : '分支发送失败';
          if (activeAgentRef.current === ag && activeSessionIdRef.current === null) {
            setSessionError(errMsg);
            if (prefix) {
              setForkContext({
                agent: ag,
                sourceSessionId: sid,
                sourceTitle,
                turnCount,
                prefix,
              });
            }
            triggerRestoreDraft(finalText, [], 'replace');
          }
          pushToast(`分支发送失败：${errMsg}`, { durationMs: 5000 });
        });
      } else {
        setForkContext(
          prefix
            ? {
                agent: ag,
                sourceSessionId: sid,
                sourceTitle,
                turnCount,
                prefix,
              }
            : null
        );
        triggerRestoreDraft(finalText, [], 'replace');
        pushToast(
          fileRestoreSummary
            ? `已切换分支草稿${fileRestoreSummary}；原会话已完整保留`
            : '已切换至干净分支草稿，修改后直接发送即可（原会话完整保留）'
        );
      }
    } catch (err) {
      if (err instanceof UnauthorizedError) return;
      setRewindError(err instanceof Error ? err.message : '回退失败');
    } finally {
      setRewinding(false);
    }
  };

  const handleManualReconnect = () => {
    globalSseRef.current?.reconnect();
    sessionSseRef.current?.reconnect();
    const ag = activeAgentRef.current;
    void loadSessions(ag, searchQueryRef.current, filterKeyRef.current, { silent: true });
    pushToast('正在重新连接实时流...');
  };

  const handleToggleAlerts = async () => {
    if (alertsEnabled) {
      writeAlertsEnabled(false);
      setAlertsEnabled(false);
      pushToast('已关闭任务完成与报错提醒');
      return;
    }
    writeAlertsEnabled(true);
    setAlertsEnabled(true);
    const perm = await requestBrowserNotificationPermission();
    if (perm === 'granted') {
      pushToast('已开启提醒（支持提示音、震动及后台系统通知）');
    } else if (perm === 'denied') {
      pushToast('已开启页面提示音提醒（浏览器通知权限被拦截，后台弹窗未启用）');
    } else {
      pushToast('已开启任务完成与报错提示音提醒');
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

  const effectiveConnState: SseConnectionState =
    globalConnState === 'offline' || sessionConnState === 'offline'
      ? 'offline'
      : globalConnState === 'reconnecting' || sessionConnState === 'reconnecting'
        ? 'reconnecting'
        : 'connected';

  const canAgentRewindOrFork = Boolean(
    currentAgentMeta?.capabilities.rewind || currentAgentMeta?.capabilities.fork_rewind !== false
  );
  const canRegenerate = Boolean(
    activeSessionId &&
    canAgentRewindOrFork &&
    messages.some((m) => m.role === 'user')
  );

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
        onSelectSession={handleSelectSession}
        onNewChat={handleNewChat}
        onSearchChange={setSearchQuery}
        onFilterChange={setFilterKey}
        onRenameSession={(sid, title) => setRenameTarget({ sid, title })}
        onPinSession={async (sid, pinned) => {
          const ag = activeAgent;
          try {
            await api.pinSession(ag, sid, pinned);
            if (activeAgentRef.current === ag) {
              await loadSessions(ag, searchQueryRef.current, filterKeyRef.current);
            }
          } catch (err) {
            if (err instanceof UnauthorizedError) {
              resetToLogin();
              return;
            }
            pushToast(err instanceof Error ? err.message : '置顶操作失败');
          }
        }}
        onArchiveSession={async (sid, archived) => {
          const ag = activeAgent;
          try {
            await api.archiveSession(ag, sid, archived);
            if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) handleNewChat();
            if (activeAgentRef.current === ag) {
              await loadSessions(ag, searchQueryRef.current, filterKeyRef.current);
            }
          } catch (err) {
            if (err instanceof UnauthorizedError) {
              resetToLogin();
              return;
            }
            pushToast(err instanceof Error ? err.message : '归档操作失败');
          }
        }}
        onCycleTheme={handleCycleTheme}
        onOpenCmdPalette={() => setCmdOpen(true)}
        onLogout={async () => {
          await api.logout().catch(() => {});
          resetToLogin({ clearUrlSession: true });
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
          connectionState={effectiveConnState}
          alertsEnabled={alertsEnabled}
          onReconnect={handleManualReconnect}
          onToggleAlerts={() => void handleToggleAlerts()}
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
          onRewindMessage={(msg) => handleOpenRewind(msg, 'rewind')}
          canRewind={canAgentRewindOrFork}
          onRegenerate={handleOpenRegenerate}
          canRegenerate={canRegenerate}
          runStartedAt={runStartedAt}
          activeToolStatus={activeToolStatus}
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
          forkContext={forkContext}
          onClearForkContext={() => setForkContext(null)}
          onModelChange={async (m) => {
            const prev = selectedModel;
            const ag = activeAgent;
            const sid = activeSessionId;
            setSelectedModel(m);
            if (sid) {
              try {
                setSessionError('');
                await api.switchModel(ag, sid, m);
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  lastAppliedMetaRef.current = { ...lastAppliedMetaRef.current, sid, model: m };
                  pushToast('已切换模型');
                }
              } catch (err) {
                if (err instanceof UnauthorizedError) {
                  resetToLogin();
                  return;
                }
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  setSelectedModel(prev);
                  setSessionError(err instanceof Error ? err.message : '切换模型失败');
                }
              }
            }
          }}
          onEffortChange={async (ef) => {
            const prev = selectedEffort;
            const ag = activeAgent;
            const sid = activeSessionId;
            setSelectedEffort(ef);
            if (sid) {
              try {
                setSessionError('');
                await api.switchEffort(ag, sid, { effort: ef });
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  lastAppliedMetaRef.current = { ...lastAppliedMetaRef.current, sid, effort: ef };
                  pushToast('推理强度已更新');
                }
              } catch (err) {
                if (err instanceof UnauthorizedError) {
                  resetToLogin();
                  return;
                }
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  setSelectedEffort(prev);
                  setSessionError(err instanceof Error ? err.message : '切换推理强度失败');
                }
              }
            }
          }}
          onPermissionChange={async (pm) => {
            const prev = selectedPermission;
            const ag = activeAgent;
            const sid = activeSessionId;
            setSelectedPermission(pm);
            if (sid) {
              try {
                setSessionError('');
                await api.switchEffort(ag, sid, { permission_mode: pm });
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  lastAppliedMetaRef.current = { ...lastAppliedMetaRef.current, sid, perm: pm };
                  pushToast('权限模式已更新');
                }
              } catch (err) {
                if (err instanceof UnauthorizedError) {
                  resetToLogin();
                  return;
                }
                if (activeAgentRef.current === ag && activeSessionIdRef.current === sid) {
                  setSelectedPermission(prev);
                  setSessionError(err instanceof Error ? err.message : '切换权限模式失败');
                }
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
        isRunning={isSessionRunning || isExternalRunning}
        onTabChange={setDrawerTab}
        onClose={() => setDrawerOpen(false)}
        onRefreshChanges={() => void refreshChanges(activeAgent, activeSessionId)}
        onSelectPreview={(t) => setPreviewTarget(t)}
        onCheckpointRestored={(fres) => {
          if (fres.ok) {
            pushToast(`已还原工作区文件（${fres.restored ?? 0} 个还原，${fres.deleted ?? 0} 个移除），对话已保留`);
          }
        }}
      />

      <CommandPalette
        open={cmdOpen}
        isMulti={config?.mode !== 'single'}
        agents={agents}
        sessions={sessions}
        onClose={() => setCmdOpen(false)}
        onNewChat={handleNewChat}
        onSelectSession={handleSelectSession}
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
          const ag = activeAgent;
          const targetSid = renameTarget.sid;
          try {
            await api.renameSession(ag, targetSid, newTitle);
          } catch (err) {
            if (err instanceof UnauthorizedError) {
              resetToLogin();
              return;
            }
            throw err;
          }
          if (activeAgentRef.current === ag && activeSessionIdRef.current === targetSid) {
            setSessionDetail((d) => (d ? { ...d, title: newTitle } : d));
          }
          if (activeAgentRef.current === ag) {
            await loadSessions(ag, searchQueryRef.current, filterKeyRef.current);
          }
        }}
      />

      <RewindDialog
        open={Boolean(rewindTarget)}
        mode={rewindTarget?.mode || 'fork'}
        intent={rewindTarget?.intent || 'rewind'}
        priorTurnCount={rewindTarget?.priorTurnCount || 0}
        editedContent={rewindEditedText}
        onEditedContentChange={setRewindEditedText}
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
            setRewindEditedText('');
            setRewindPreview(null);
            setRewindError('');
            setRewriteReset();
          }
        }}
        onConfirm={(act) => void handleConfirmRewind(act)}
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
