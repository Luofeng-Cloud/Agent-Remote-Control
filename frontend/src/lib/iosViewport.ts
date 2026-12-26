function isEditableElement(el: Element | null): boolean {
  if (!el || !(el instanceof HTMLElement)) return false;
  if (el instanceof HTMLTextAreaElement) return !el.readOnly && !el.disabled;
  if (el instanceof HTMLInputElement) {
    if (el.readOnly || el.disabled) return false;
    const nonText = new Set([
      'button',
      'checkbox',
      'color',
      'file',
      'hidden',
      'image',
      'radio',
      'range',
      'reset',
      'submit',
    ]);
    return !nonText.has((el.type || 'text').toLowerCase());
  }
  return el.isContentEditable;
}

export function setupIosViewport(): () => void {
  const root = document.documentElement;
  const vv = window.visualViewport;
  const timers = new Set<number>();

  let baseW = 0;
  let baseH = 0;
  let lastH = '';
  let lastTop = '';
  let lastKb = '';
  let lastKbOpen = false;

  const setOrClearVar = (name: string, value: string | null, prev: string): string => {
    const next = value ?? '';
    if (next === prev) return prev;
    if (value === null) root.style.removeProperty(name);
    else root.style.setProperty(name, value);
    return next;
  };

  const sync = () => {
    if (vv && vv.scale > 1.02) return;

    const winW = window.innerWidth;
    const winH = window.innerHeight;
    const vvH = vv ? vv.height : winH;
    const rawOffsetTop = vv ? vv.offsetTop : 0;
    const top = Math.max(0, Math.min(rawOffsetTop, Math.max(0, winH - vvH)));

    const touchOrMobile = isMobileViewport() || isTouchPrimaryDevice();
    const focusedEditable = isEditableElement(document.activeElement);

    if (!touchOrMobile) {
      baseW = 0;
      baseH = 0;
    } else if (baseW === 0 || Math.abs(winW - baseW) > 60) {
      baseW = winW;
      baseH = Math.max(winH, vvH);
    } else if (!focusedEditable && top === 0) {
      baseH = Math.max(baseH, winH, vvH);
    }

    const visualDelta = winH - vvH;
    const contentDelta = baseH > 0 ? baseH - vvH : 0;
    const kbOpen =
      touchOrMobile &&
      focusedEditable &&
      (visualDelta > 80 || contentDelta > 120);

    const needsCustom = kbOpen || top > 0 || (touchOrMobile && visualDelta > 80);

    lastH = setOrClearVar('--app-h', needsCustom ? `${Math.round(vvH)}px` : null, lastH);
    lastTop = setOrClearVar('--app-top', needsCustom ? `${Math.round(top)}px` : null, lastTop);

    const kbOffset = Math.max(0, Math.round(winH - vvH - top));
    lastKb = setOrClearVar('--kb-offset', `${kbOffset}px`, lastKb);

    if (kbOpen !== lastKbOpen) {
      lastKbOpen = kbOpen;
      if (kbOpen) root.dataset.kbOpen = 'true';
      else delete root.dataset.kbOpen;
    }
  };

  const scheduleSync = (delayMs: number, fn: () => void = sync) => {
    const id = window.setTimeout(() => {
      timers.delete(id);
      fn();
    }, delayMs);
    timers.add(id);
  };

  const onFocusIn = (e: FocusEvent) => {
    if (!isEditableElement(e.target as Element | null)) return;
    sync();
    scheduleSync(120);
    scheduleSync(320);
  };

  const onFocusOut = () => {
    const settle = () => {
      if (!isEditableElement(document.activeElement)) {
        if (window.scrollY !== 0 || (vv && vv.offsetTop !== 0)) {
          window.scrollTo(0, 0);
        }
      }
      sync();
    };
    scheduleSync(120, settle);
    scheduleSync(320, settle);
  };

  const onOrientationChange = () => {
    baseW = 0;
    scheduleSync(80);
    scheduleSync(300);
  };

  sync();
  window.addEventListener('resize', sync);
  window.addEventListener('orientationchange', onOrientationChange);
  document.addEventListener('focusin', onFocusIn);
  document.addEventListener('focusout', onFocusOut);
  if (vv) {
    vv.addEventListener('resize', sync);
    vv.addEventListener('scroll', sync);
  }

  return () => {
    timers.forEach((id) => window.clearTimeout(id));
    timers.clear();
    window.removeEventListener('resize', sync);
    window.removeEventListener('orientationchange', onOrientationChange);
    document.removeEventListener('focusin', onFocusIn);
    document.removeEventListener('focusout', onFocusOut);
    if (vv) {
      vv.removeEventListener('resize', sync);
      vv.removeEventListener('scroll', sync);
    }
    root.style.removeProperty('--app-h');
    root.style.removeProperty('--app-top');
    root.style.removeProperty('--kb-offset');
    delete root.dataset.kbOpen;
  };
}

export function isMobileViewport(): boolean {
  return window.matchMedia('(max-width: 960px)').matches;
}

export function isTouchPrimaryDevice(): boolean {
  return window.matchMedia('(hover: none) and (pointer: coarse)').matches;
}
