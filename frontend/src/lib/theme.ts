import type { ColorSchemeMode } from '../types';

const STORAGE_KEY = 'arc2-color-scheme';

export function readStoredColorScheme(): ColorSchemeMode {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    if (v === 'light' || v === 'dark') return v;
  } catch {
    // ignore storage errors
  }
  return 'system';
}

export function resolveColorScheme(mode: ColorSchemeMode): 'light' | 'dark' {
  if (mode === 'light' || mode === 'dark') return mode;
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

export function applyColorScheme(mode: ColorSchemeMode): 'light' | 'dark' {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  const root = document.documentElement;
  if (mode === 'system') {
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch {
      // ignore
    }
    if (meta) meta.content = 'light dark';
    delete root.dataset.themeOverride;
  } else {
    try {
      localStorage.setItem(STORAGE_KEY, mode);
    } catch {
      // ignore
    }
    if (meta) meta.content = mode;
    root.dataset.themeOverride = mode;
  }

  const resolved = resolveColorScheme(mode);
  root.dataset.resolvedTheme = resolved;
  return resolved;
}

export function subscribeSystemTheme(cb: () => void): () => void {
  const mq = window.matchMedia('(prefers-color-scheme: dark)');
  const onStorage = (e: StorageEvent) => {
    if (e.key === STORAGE_KEY) cb();
  };
  mq.addEventListener('change', cb);
  window.addEventListener('storage', onStorage);
  return () => {
    mq.removeEventListener('change', cb);
    window.removeEventListener('storage', onStorage);
  };
}
