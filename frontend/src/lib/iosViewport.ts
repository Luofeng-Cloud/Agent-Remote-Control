export function setupIosViewport(): () => void {
  const root = document.documentElement;
  const vv = window.visualViewport;

  const sync = () => {
    const h = vv ? vv.height : window.innerHeight;
    const kb = vv ? Math.max(0, window.innerHeight - vv.height - vv.offsetTop) : 0;
    root.style.setProperty('--app-h', `${Math.round(h)}px`);
    root.style.setProperty('--kb-offset', `${Math.round(kb)}px`);
  };

  sync();
  window.addEventListener('resize', sync);
  if (vv) {
    vv.addEventListener('resize', sync);
    vv.addEventListener('scroll', sync);
  }

  return () => {
    window.removeEventListener('resize', sync);
    if (vv) {
      vv.removeEventListener('resize', sync);
      vv.removeEventListener('scroll', sync);
    }
  };
}

export function isMobileViewport(): boolean {
  return window.matchMedia('(max-width: 960px)').matches;
}

export function isTouchPrimaryDevice(): boolean {
  return window.matchMedia('(hover: none) and (pointer: coarse)').matches;
}
