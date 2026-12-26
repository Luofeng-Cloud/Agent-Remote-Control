import type {
  AgentId,
  AgentMeta,
  AppConfig,
  CheckpointRecord,
  CheckpointRestoreResult,
  FileTreeEntry,
  ModelsResponse,
  PendingAttachment,
  SessionDetail,
  SessionQueueState,
  SessionSummary,
  WorkspaceChanges,
  WorkspaceOption,
  ChatMessage,
  LastSentPayload,
  RewindPreview,
} from '../types';

export const KNOWN_AGENT_IDS: ReadonlySet<string> = new Set([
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

function getServerAgentSubpath(): string | undefined {
  if (typeof window === 'undefined') return undefined;
  const val = (window as { __ARC_AGENT_SUBPATH__?: unknown }).__ARC_AGENT_SUBPATH__;
  return typeof val === 'string' ? val : undefined;
}

export function setServerAgentSubpath(agent: string): void {
  if (typeof window === 'undefined') return;
  const w = window as { __ARC_AGENT_SUBPATH__?: string };
  if (typeof w.__ARC_AGENT_SUBPATH__ === 'string') {
    w.__ARC_AGENT_SUBPATH__ = agent;
  }
}

export function parseLocationPath(pathname: string = location.pathname): {
  basePrefix: string;
  agentSeg: string;
} {
  const segs = pathname.split('/').filter(Boolean);
  if (segs.length > 0 && segs[segs.length - 1] === 'index.html') {
    segs.pop();
  }
  const serverSubpath = getServerAgentSubpath();
  if (segs.length > 0) {
    const last = segs[segs.length - 1];
    const isAgentSubpath =
      serverSubpath !== undefined
        ? Boolean(serverSubpath) && last === serverSubpath
        : KNOWN_AGENT_IDS.has(last);
    if (isAgentSubpath) {
      const agentSeg = segs.pop()!;
      return {
        basePrefix: segs.length > 0 ? `/${segs.join('/')}` : '',
        agentSeg,
      };
    }
  }
  return {
    basePrefix: segs.length > 0 ? `/${segs.join('/')}` : '',
    agentSeg: '',
  };
}

export function getApiPrefix(): string {
  return parseLocationPath().basePrefix;
}

export function apiUrl(path: string): string {
  const clean = path.startsWith('/') ? path : `/${path}`;
  return `${getApiPrefix()}${clean}`;
}

export function buildFileUrl(rawPath: string, agent?: AgentId, download = false): string {
  const params = new URLSearchParams();
  params.set('path', rawPath);
  if (agent) params.set('agent', agent);
  if (download) params.set('download', '1');
  return apiUrl(`/api/file?${params.toString()}`);
}

export class UnauthorizedError extends Error {
  constructor() {
    super('登录已过期');
  }
}

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function notifyUnauthorized(): void {
  unauthorizedHandler?.();
}

export async function fetchAuthorized(url: string, init: RequestInit = {}): Promise<Response> {
  const res = await fetch(url, {
    credentials: 'same-origin',
    ...init,
  });
  if (res.status === 401) {
    notifyUnauthorized();
    throw new UnauthorizedError();
  }
  return res;
}

export async function apiFetch<T = unknown>(
  path: string,
  opts: RequestInit & { allow401?: boolean } = {}
): Promise<T> {
  const { allow401, ...init } = opts;
  const res = await fetch(apiUrl(path), {
    credentials: 'same-origin',
    ...init,
    headers: {
      ...(init.body && typeof init.body === 'string' ? { 'Content-Type': 'application/json' } : {}),
      ...(init.headers || {}),
    },
  });

  if (res.status === 401 && !allow401) {
    notifyUnauthorized();
    throw new UnauthorizedError();
  }

  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json() : await res.text();
  if (!res.ok) {
    const msg =
      typeof data === 'object' && data && 'error' in data
        ? String((data as { error: unknown }).error)
        : `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data as T;
}

export const api = {
  getConfig: () => apiFetch<AppConfig>('/api/config', { allow401: true }),
  getMe: () => apiFetch<{ authenticated: boolean; user: string; auth_method?: string; mode: string; single_agent: string }>('/api/me', { allow401: true }),
  login: (username: string, password: string) =>
    apiFetch<{ ok: boolean; user: string }>('/api/login', {
      method: 'POST',
      allow401: true,
      body: JSON.stringify({ username, password }),
    }),
  logout: () => apiFetch<{ ok: boolean }>('/api/logout', { method: 'POST', body: '{}' }),
  getAgents: () =>
    apiFetch<{ mode: string; single_agent: string; agents: AgentMeta[] }>('/api/agents'),
  listSessions: (agent: AgentId, query = '', filter = '', signal?: AbortSignal) => {
    const qs = new URLSearchParams();
    if (query) qs.set('q', query);
    if (filter) qs.set('filter', filter);
    const qstr = qs.toString();
    return apiFetch<{ sessions: SessionSummary[] }>(
      qstr ? `/api/a/${agent}/sessions?${qstr}` : `/api/a/${agent}/sessions`,
      { signal }
    );
  },
  getSession: (agent: AgentId, sid: string) =>
    apiFetch<{ session: SessionDetail; messages: ChatMessage[]; queue?: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}`
    ),
  getChanges: (agent: AgentId, sid: string) =>
    apiFetch<WorkspaceChanges>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/changes`),
  listModels: (agent: AgentId, signal?: AbortSignal) =>
    apiFetch<ModelsResponse>(`/api/a/${agent}/models`, { signal }),
  getJob: (agent: AgentId, jid: string) =>
    apiFetch<{
      id: string;
      session_id?: string | null;
      status: 'running' | 'done' | 'error';
      error?: string | null;
      started_at?: number | null;
      ended_at?: number | null;
    }>(`/api/a/${agent}/jobs/${encodeURIComponent(jid)}`),
  listWorkspaces: (agent: AgentId, signal?: AbortSignal) =>
    apiFetch<{ workspaces: WorkspaceOption[]; default: string }>(`/api/a/${agent}/workspaces`, { signal }),
  newConversation: (agent: AgentId, body: Record<string, unknown>) =>
    apiFetch<{ job_id: string; session_id?: string | null }>(`/api/a/${agent}/conversations`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  sendMessage: (agent: AgentId, sid: string, body: Record<string, unknown>) =>
    apiFetch<{ job_id: string; session_id?: string }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/send`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  abortSession: (agent: AgentId, sid: string) =>
    apiFetch<{ ok: boolean; aborted?: boolean; last_sent?: LastSentPayload | null; queue?: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/abort`,
      {
        method: 'POST',
        body: '{}',
      }
    ),
  getQueue: (agent: AgentId, sid: string) =>
    apiFetch<SessionQueueState>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue`),
  enqueueMessage: (agent: AgentId, sid: string, body: Record<string, unknown>) =>
    apiFetch<{ ok: boolean; item: Record<string, unknown>; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue`,
      { method: 'POST', body: JSON.stringify(body) }
    ),
  pauseQueue: (agent: AgentId, sid: string) =>
    apiFetch<{ ok: boolean; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/pause`,
      { method: 'POST', body: '{}' }
    ),
  resumeQueue: (agent: AgentId, sid: string) =>
    apiFetch<{ ok: boolean; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/resume`,
      { method: 'POST', body: '{}' }
    ),
  clearQueue: (agent: AgentId, sid: string) =>
    apiFetch<{ ok: boolean; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/clear`,
      { method: 'POST', body: '{}' }
    ),
  removeQueuedItem: (agent: AgentId, sid: string, itemId: string) =>
    apiFetch<{ ok: boolean; removed: Record<string, unknown>; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/remove`,
      { method: 'POST', body: JSON.stringify({ item_id: itemId }) }
    ),
  prioritizeQueuedItem: (agent: AgentId, sid: string, itemId: string) =>
    apiFetch<{ ok: boolean; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/prioritize`,
      { method: 'POST', body: JSON.stringify({ item_id: itemId }) }
    ),
  sendNowQueuedItem: (agent: AgentId, sid: string, itemId: string) =>
    apiFetch<{ ok: boolean; queue: SessionQueueState }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/queue/send-now`,
      { method: 'POST', body: JSON.stringify({ item_id: itemId }) }
    ),
  abortJob: (agent: AgentId, jid: string) =>
    apiFetch<{ ok: boolean; aborted?: boolean }>(
      `/api/a/${agent}/jobs/${encodeURIComponent(jid)}/abort`,
      { method: 'POST', body: '{}' }
    ),
  renameSession: (agent: AgentId, sid: string, title: string) =>
    apiFetch<{ ok: boolean; title: string }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/rename`, {
      method: 'POST',
      body: JSON.stringify({ title }),
    }),
  archiveSession: (agent: AgentId, sid: string, archived: boolean) =>
    apiFetch<{ ok: boolean; archived: boolean }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/archive`, {
      method: 'POST',
      body: JSON.stringify({ archived }),
    }),
  pinSession: (agent: AgentId, sid: string, pinned: boolean) =>
    apiFetch<{ ok: boolean; pinned: boolean }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/pin`, {
      method: 'POST',
      body: JSON.stringify({ pinned }),
    }),
  switchModel: (agent: AgentId, sid: string, model: string) =>
    apiFetch<{ ok: boolean; model: string }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/model`, {
      method: 'POST',
      body: JSON.stringify({ model }),
    }),
  switchEffort: (agent: AgentId, sid: string, payload: { effort?: string; permission_mode?: string }) =>
    apiFetch<{ ok: boolean }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/reasoning`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  rewindSession: (
    agent: AgentId,
    sid: string,
    rewindToken: string,
    opts?: { fallbackText?: string; turnIndex?: number; restoreFiles?: boolean }
  ) =>
    apiFetch<{
      ok: boolean;
      text?: string;
      removed_lines?: number;
      removed_messages?: number;
      files_rewound?: number;
      file_restore?: { ok?: boolean; restored?: number; deleted?: number; error?: string };
    }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/rewind`, {
      method: 'POST',
      body: JSON.stringify({
        rewind_token: rewindToken,
        fallback_text: opts?.fallbackText ?? '',
        turn_index: opts?.turnIndex,
        restore_files: Boolean(opts?.restoreFiles),
      }),
    }),
  getRewindPreview: (agent: AgentId, sid: string, turnIndex: number) =>
    apiFetch<RewindPreview>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/rewind-preview?turn_index=${turnIndex}`
    ),
  listCheckpoints: (agent: AgentId, sid: string) =>
    apiFetch<{ checkpoints: CheckpointRecord[] }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/checkpoints`
    ),
  restoreCheckpoint: (agent: AgentId, sid: string, turnIndex: number, pruneAfter = false) =>
    apiFetch<CheckpointRestoreResult>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}/checkpoints/restore`,
      {
        method: 'POST',
        body: JSON.stringify({ turn_index: turnIndex, prune_after: pruneAfter }),
      }
    ),
  listTree: (agent: AgentId, path = '') => {
    const qs = new URLSearchParams({ agent });
    if (path) qs.set('path', path);
    return apiFetch<{ path: string; parent: string; entries: FileTreeEntry[]; truncated?: boolean }>(
      `/api/tree?${qs.toString()}`
    );
  },
  searchFiles: (agent: AgentId, dir: string, q: string) => {
    const qs = new URLSearchParams({ agent, dir, q });
    return apiFetch<{ query: string; root: string; items: FileTreeEntry[] }>(`/api/files/search?${qs.toString()}`);
  },
  uploadFile: async (file: File): Promise<PendingAttachment> => {
    const dataUrl = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('读取文件失败'));
      reader.readAsDataURL(file);
    });
    const res = await apiFetch<{ ok: boolean; name: string; path: string; is_image: boolean; size: number }>(
      '/api/upload',
      {
        method: 'POST',
        body: JSON.stringify({ filename: file.name, data: dataUrl }),
      }
    );
    return {
      name: res.name,
      path: res.path,
      is_image: res.is_image,
      size: res.size,
    };
  },
};
