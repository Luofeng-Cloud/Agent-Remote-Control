import type { ColorSchemeMode } from '../types';

const STORAGE_KEY = 'arc2-color-scheme';
let switchRaf1 = 0;
let switchRaf2 = 0;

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
  const prevResolved = root.dataset.resolvedTheme;
  const resolved = resolveColorScheme(mode);
  if (prevResolved && prevResolved !== resolved) {
    if (switchRaf1) window.cancelAnimationFrame(switchRaf1);
    if (switchRaf2) window.cancelAnimationFrame(switchRaf2);
    switchRaf1 = 0;
    switchRaf2 = 0;
    root.dataset.themeSwitching = '1';
  }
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

  root.dataset.resolvedTheme = resolved;
  if (root.dataset.themeSwitching) {
    void root.offsetHeight;
    switchRaf1 = window.requestAnimationFrame(() => {
      switchRaf1 = 0;
      switchRaf2 = window.requestAnimationFrame(() => {
        switchRaf2 = 0;
        delete root.dataset.themeSwitching;
      });
    });
  }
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
