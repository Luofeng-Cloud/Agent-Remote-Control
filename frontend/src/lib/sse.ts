import type { AgentId, SseConnectionState } from '../types';
import { apiUrl } from './api';

export interface SseHandlers {
  onEvent: (event: string, data: Record<string, unknown>) => void;
  onError?: () => void;
  onAuthCheck?: () => void;
  onStateChange?: (state: SseConnectionState) => void;
}

export interface SseConnection {
  close: () => void;
  reconnect: () => void;
}

function connectSse(url: string, events: string[], handlers: SseHandlers): SseConnection {
  let closed = false;
  let es: EventSource | null = null;
  let retryTimer: number | null = null;
  let backoffMs = 1000;
  let consecutiveErrors = 0;
  let lastState: SseConnectionState | null = null;

  const setState = (next: SseConnectionState) => {
    if (closed || lastState === next) return;
    lastState = next;
    handlers.onStateChange?.(next);
  };

  const open = () => {
    if (closed) return;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      setState('offline');
      return;
    }
    setState(consecutiveErrors > 0 ? 'reconnecting' : 'connecting');
    es = new EventSource(url, { withCredentials: true });
    es.onopen = () => {
      backoffMs = 1000;
      consecutiveErrors = 0;
      setState('connected');
    };
    for (const ev of events) {
      es.addEventListener(ev, (msg) => {
        backoffMs = 1000;
        consecutiveErrors = 0;
        setState('connected');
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
      const offline = typeof navigator !== 'undefined' && navigator.onLine === false;
      setState(offline ? 'offline' : 'reconnecting');
      handlers.onError?.();
      if (consecutiveErrors >= 2) {
        handlers.onAuthCheck?.();
      }
      if (offline) return;
      const wait = backoffMs;
      backoffMs = Math.min(backoffMs * 2, 15000);
      retryTimer = window.setTimeout(open, wait);
    };
  };

  const forceReconnect = () => {
    if (closed) return;
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (es) {
      es.close();
      es = null;
    }
    backoffMs = 1000;
    open();
  };

  const resumeIfClosed = () => {
    if (closed) return;
    if (document.visibilityState === 'hidden') return;
    if (es === null || es.readyState === EventSource.CLOSED) {
      forceReconnect();
    }
  };

  const onVisibilityChange = () => {
    if (document.visibilityState === 'visible') resumeIfClosed();
  };

  const onOffline = () => {
    setState('offline');
  };

  const onOnline = () => {
    forceReconnect();
  };

  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('pageshow', resumeIfClosed);
  window.addEventListener('online', onOnline);
  window.addEventListener('offline', onOffline);

  open();
  return {
    close: () => {
      closed = true;
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('pageshow', resumeIfClosed);
      window.removeEventListener('online', onOnline);
      window.removeEventListener('offline', onOffline);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      if (es) es.close();
    },
    reconnect: forceReconnect,
  };
}

export function connectGlobalEvents(agent: AgentId | '', handlers: SseHandlers): SseConnection {
  const url = agent ? apiUrl(`/api/events?agent=${encodeURIComponent(agent)}`) : apiUrl('/api/events');
  return connectSse(url, ['connected', 'session_status', 'sessions_changed'], handlers);
}

export function connectSessionEvents(agent: AgentId, sid: string, handlers: SseHandlers): SseConnection {
  const url = apiUrl(`/api/a/${agent}/sessions/${encodeURIComponent(sid)}/events`);
  return connectSse(
    url,
    ['snapshot', 'status', 'text_delta', 'reasoning_delta', 'tool_event', 'session_updated', 'queue_updated', 'done', 'error'],
    handlers
  );
}
