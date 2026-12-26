const ALERTS_STORAGE_KEY = 'arc2-alerts-enabled';

export function readAlertsEnabled(): boolean {
  try {
    return localStorage.getItem(ALERTS_STORAGE_KEY) === '1';
  } catch {
    return false;
  }
}

export function writeAlertsEnabled(enabled: boolean): void {
  try {
    if (enabled) localStorage.setItem(ALERTS_STORAGE_KEY, '1');
    else localStorage.removeItem(ALERTS_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

export async function requestBrowserNotificationPermission(): Promise<
  'granted' | 'denied' | 'default' | 'unsupported'
> {
  if (typeof Notification === 'undefined') return 'unsupported';
  if (Notification.permission === 'granted' || Notification.permission === 'denied') {
    return Notification.permission;
  }
  try {
    return await Notification.requestPermission();
  } catch {
    return Notification.permission;
  }
}

export function playAlertChime(kind: 'done' | 'error'): void {
  try {
    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const notes = kind === 'done' ? [523.25, 659.25] : [329.63, 261.63];

    notes.forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = kind === 'done' ? 'sine' : 'triangle';
      osc.frequency.setValueAtTime(freq, now + idx * 0.13);
      gain.gain.setValueAtTime(0.0001, now + idx * 0.13);
      gain.gain.exponentialRampToValueAtTime(0.06, now + idx * 0.13 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.13 + 0.16);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.13);
      osc.stop(now + idx * 0.13 + 0.18);
    });

    window.setTimeout(() => {
      void ctx.close().catch(() => {});
    }, 520);
  } catch {
    // ignore audio restrictions
  }
}

export function notifyTaskOutcome(kind: 'done' | 'error', title: string, body: string): void {
  if (!readAlertsEnabled()) return;
  playAlertChime(kind);
  try {
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      navigator.vibrate(kind === 'error' ? [120, 60, 120] : 80);
    }
  } catch {
    // ignore vibrate errors
  }

  const isBackground =
    typeof document !== 'undefined' &&
    (document.visibilityState === 'hidden' || !document.hasFocus());
  if (
    isBackground &&
    typeof Notification !== 'undefined' &&
    Notification.permission === 'granted'
  ) {
    try {
      const n = new Notification(title, {
        body: body.slice(0, 140),
        tag: 'arc-task-alert',
      });
      n.onclick = () => {
        try {
          window.focus();
        } catch {
          // ignore
        }
        n.close();
      };
    } catch {
      // ignore Notification errors
    }
  }
}
