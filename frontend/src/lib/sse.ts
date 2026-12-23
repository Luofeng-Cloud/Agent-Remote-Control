import type { AgentId } from '../types';
import { apiUrl } from './api';

export interface SseHandlers {
  onEvent: (event: string, data: Record<string, unknown>) => void;
  onError?: () => void;
  onAuthCheck?: () => void;
}

function connectSse(url: string, events: string[], handlers: SseHandlers): () => void {
  let closed = false;
  let es: EventSource | null = null;
  let retryTimer: number | null = null;
  let backoffMs = 1000;
  let consecutiveErrors = 0;

  const open = () => {
    if (closed) return;
    es = new EventSource(url, { withCredentials: true });
    for (const ev of events) {
      es.addEventListener(ev, (msg) => {
        backoffMs = 1000;
        consecutiveErrors = 0;
        try {
          const parsed = JSON.parse((msg as MessageEvent).data || '{}') as Record<string, unknown>;
          handlers.onEvent(ev, parsed);
        } catch {
          // ignore malformed frame
        }
      });
    }
    es.onerror = () => {
      if (es) {
        es.close();
        es = null;
      }
      if (closed) return;
      consecutiveErrors += 1;
      handlers.onError?.();
      if (consecutiveErrors >= 2) {
        handlers.onAuthCheck?.();
      }
      const wait = backoffMs;
      backoffMs = Math.min(backoffMs * 2, 15000);
      retryTimer = window.setTimeout(open, wait);
    };
  };

  const resumeIfClosed = () => {
    if (closed) return;
    if (document.visibilityState === 'hidden') return;
    if (es === null || es.readyState === EventSource.CLOSED) {
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
        retryTimer = null;
      }
      backoffMs = 1000;
      open();
    }
  };

  const onVisibilityChange = () => {
    if (document.visibilityState === 'visible') resumeIfClosed();
  };

  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('pageshow', resumeIfClosed);
  window.addEventListener('online', resumeIfClosed);

  open();
  return () => {
    closed = true;
    document.removeEventListener('visibilitychange', onVisibilityChange);
    window.removeEventListener('pageshow', resumeIfClosed);
    window.removeEventListener('online', resumeIfClosed);
    if (retryTimer !== null) window.clearTimeout(retryTimer);
    if (es) es.close();
  };
}

export function connectGlobalEvents(agent: AgentId | '', handlers: SseHandlers): () => void {
  const url = agent ? apiUrl(`/api/events?agent=${encodeURIComponent(agent)}`) : apiUrl('/api/events');
  return connectSse(url, ['connected', 'session_status', 'sessions_changed'], handlers);
}

export function connectSessionEvents(agent: AgentId, sid: string, handlers: SseHandlers): () => void {
  const url = apiUrl(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/events`);
  return connectSse(
    url,
    ['snapshot', 'status', 'text_delta', 'reasoning_delta', 'tool_event', 'session_updated', 'queue_updated', 'done', 'error'],
    handlers
  );
}
