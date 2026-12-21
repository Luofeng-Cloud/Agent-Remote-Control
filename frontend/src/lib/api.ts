import type {
  AgentId,
  AgentMeta,
  AppConfig,
  FileTreeEntry,
  ModelsResponse,
  PendingAttachment,
  SessionDetail,
  SessionSummary,
  WorkspaceChanges,
  WorkspaceOption,
  ChatMessage,
} from '../types';

export function getApiPrefix(): string {
  return location.pathname.startsWith('/v2') ? '/v2' : '';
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
  getMe: () => apiFetch<{ authenticated: boolean; user: string; mode: string; single_agent: string }>('/api/me', { allow401: true }),
  login: (username: string, password: string) =>
    apiFetch<{ ok: boolean; user: string }>('/api/login', {
      method: 'POST',
      allow401: true,
      body: JSON.stringify({ username, password }),
    }),
  logout: () => apiFetch<{ ok: boolean }>('/api/logout', { method: 'POST', body: '{}' }),
  getAgents: () =>
    apiFetch<{ mode: string; single_agent: string; agents: AgentMeta[] }>('/api/agents'),
  listSessions: (agent: AgentId, query = '', filter = '') => {
    const qs = new URLSearchParams();
    if (query) qs.set('q', query);
    if (filter) qs.set('filter', filter);
    return apiFetch<{ sessions: SessionSummary[] }>(`/api/a/${agent}/sessions?${qs.toString()}`);
  },
  getSession: (agent: AgentId, sid: string) =>
    apiFetch<{ session: SessionDetail; messages: ChatMessage[] }>(
      `/api/a/${agent}/sessions/${encodeURIComponent(sid)}`
    ),
  getChanges: (agent: AgentId, sid: string) =>
    apiFetch<WorkspaceChanges>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/changes`),
  listModels: (agent: AgentId) => apiFetch<ModelsResponse>(`/api/a/${agent}/models`),
  listWorkspaces: (agent: AgentId) =>
    apiFetch<{ workspaces: WorkspaceOption[]; default: string }>(`/api/a/${agent}/workspaces`),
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
    apiFetch<{ ok: boolean }>(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/abort`, {
      method: 'POST',
      body: '{}',
    }),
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
