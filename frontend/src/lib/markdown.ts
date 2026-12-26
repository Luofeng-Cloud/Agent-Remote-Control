import { marked } from 'marked';
import DOMPurify from 'dompurify';

type HljsModule = typeof import('highlight.js')['default'];
let hljsPromise: Promise<HljsModule> | null = null;

export function loadHljs(): Promise<HljsModule> {
  if (!hljsPromise) {
    hljsPromise = import('highlight.js').then((m) => m.default);
  }
  return hljsPromise;
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to legacy fallback
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

marked.setOptions({
  gfm: true,
  breaks: true,
});

export interface MarkdownRenderOptions {
  baseFilePath?: string;
  resolveFileUrl?: (absPath: string) => string;
}

function decodeFileUriToPath(href: string): string {
  let s = href.trim();
  if (/^file:\/\/localhost\//i.test(s)) s = s.slice(16);
  else if (/^file:\/\//i.test(s)) s = s.slice(7);
  s = s.split('#', 1)[0].split('?', 1)[0];
  try {
    s = decodeURIComponent(s);
  } catch {
    // keep raw if malformed percent-encoding
  }
  if (/^\/[A-Za-z]:/.test(s)) s = s.slice(1);
  return s;
}

function resolveRelativeFsPath(baseFilePath: string, relHref: string): string {
  const cleanRel = relHref.split('#', 1)[0].split('?', 1)[0].trim();
  let decoded = cleanRel;
  try {
    decoded = decodeURIComponent(cleanRel);
  } catch {
    // keep raw
  }
  const sep = baseFilePath.includes('\\') ? '\\' : '/';
  const normBase = baseFilePath.replace(/\\/g, '/');
  const slashIdx = normBase.lastIndexOf('/');
  const baseDir = slashIdx >= 0 ? normBase.slice(0, slashIdx) : '';
  const parts = baseDir ? baseDir.split('/') : [];
  for (const seg of decoded.replace(/\\/g, '/').split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (parts.length > 1 || (parts.length === 1 && !/^[A-Za-z]:$/.test(parts[0]))) {
        parts.pop();
      }
    } else {
      parts.push(seg);
    }
  }
  return parts.join(sep);
}

export function renderMarkdownHtml(raw: string, opts?: MarkdownRenderOptions): string {
  if (!raw) return '';
  const html = marked.parse(raw, { async: false }) as string;
  let processed = html;
  if (typeof DOMParser !== 'undefined') {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('a[href]').forEach((a) => {
      const href = (a.getAttribute('href') || '').trim();
      if (/^file:\/\//i.test(href)) {
        const localPath = decodeFileUriToPath(href);
        if (localPath) {
          a.setAttribute('data-local-file', localPath);
          a.setAttribute('href', opts?.resolveFileUrl ? opts.resolveFileUrl(localPath) : '#preview-file');
          a.setAttribute('title', `在工作区预览：${localPath}`);
        }
      } else if (/^https?:\/\//i.test(href)) {
        a.setAttribute('target', '_blank');
        a.setAttribute('rel', 'noopener noreferrer');
      } else if (
        opts?.baseFilePath &&
        href &&
        !/^(?:mailto:|tel:|data:|blob:|javascript:|#|\/\/|\/)/i.test(href) &&
        !/^[a-z][a-z0-9+.-]*:/i.test(href)
      ) {
        const absPath = resolveRelativeFsPath(opts.baseFilePath, href);
        if (absPath) {
          a.setAttribute('data-local-file', absPath);
          a.setAttribute('href', opts.resolveFileUrl ? opts.resolveFileUrl(absPath) : '#preview-file');
          a.setAttribute('title', `在工作区预览：${absPath}`);
        }
      }
    });
    if (opts?.resolveFileUrl) {
      doc.querySelectorAll('img[src]').forEach((img) => {
        const src = (img.getAttribute('src') || '').trim();
        if (!src) return;
        if (/^file:\/\//i.test(src)) {
          const localPath = decodeFileUriToPath(src);
          if (localPath) {
            img.setAttribute('src', opts.resolveFileUrl!(localPath));
          }
          return;
        }
        if (!opts.baseFilePath || /^(?:https?:|data:|blob:|\/\/|\/|#)/i.test(src)) return;
        const absPath = resolveRelativeFsPath(opts.baseFilePath, src);
        if (absPath) {
          img.setAttribute('src', opts.resolveFileUrl!(absPath));
        }
      });
    }
    doc.body.querySelectorAll('table').forEach((table) => {
      if (table.parentElement?.classList.contains('prose-table-wrap')) return;
      const wrap = doc.createElement('div');
      wrap.className = 'prose-table-wrap';
      table.parentNode?.insertBefore(wrap, table);
      wrap.appendChild(table);
    });
    doc.body.querySelectorAll('p').forEach((p) => {
      const imgs = p.querySelectorAll('img');
      if (imgs.length < 2) return;
      let hasText = false;
      Array.from(p.childNodes).forEach((node) => {
        if (node.nodeType === 3) {
          if ((node.textContent || '').trim()) hasText = true;
        } else if (node.nodeType === 1) {
          const el = node as HTMLElement;
          const tag = el.tagName;
          if (tag === 'IMG' || tag === 'BR') return;
          if (tag === 'A') {
            const clone = el.cloneNode(true) as HTMLElement;
            clone.querySelectorAll('img').forEach((im) => im.remove());
            if ((clone.textContent || '').trim()) hasText = true;
            return;
          }
          if ((el.textContent || '').trim()) hasText = true;
        }
      });
      if (hasText) return;
      p.querySelectorAll('br').forEach((br) => br.remove());
      p.classList.add('badge-strip');
    });
    processed = doc.body.innerHTML;
  }
  return DOMPurify.sanitize(processed, {
    USE_PROFILES: { html: true },
    ADD_ATTR: ['target', 'rel', 'data-local-file'],
  });
}

export function enhanceCodeBlocks(container: HTMLElement | null): void {
  if (!container) return;
  const pres = container.querySelectorAll('pre');
  pres.forEach((pre) => {
    if (pre.parentElement?.classList.contains('code-block-wrap')) return;
    const code = pre.querySelector('code');
    if (!code) return;

    const cls = Array.from(code.classList).find((c) => c.startsWith('language-'));
    const lang = cls ? cls.replace('language-', '') : '';

    const wrap = document.createElement('div');
    wrap.className = 'code-block-wrap';

    const head = document.createElement('div');
    head.className = 'code-block-head';

    const label = document.createElement('span');
    label.className = 'mono';
    label.textContent = lang || 'text';

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'code-copy-btn';
    btn.textContent = '复制';
    btn.addEventListener('click', () => {
      const text = code.textContent || '';
      void copyTextToClipboard(text).then((ok) => {
        if (!ok) return;
        btn.textContent = '已复制';
        window.setTimeout(() => {
          btn.textContent = '复制';
        }, 1500);
      });
    });

    head.append(label, btn);
    pre.parentNode?.insertBefore(wrap, pre);
    wrap.append(head, pre);

    void loadHljs().then((hljs) => {
      if (!code.isConnected) return;
      try {
        if (lang && hljs.getLanguage(lang)) {
          code.innerHTML = hljs.highlight(code.textContent || '', { language: lang }).value;
        } else {
          hljs.highlightElement(code as HTMLElement);
        }
      } catch {
        // ignore highlight errors
      }
    });
  });
}

export interface DiffLineItem {
  kind: 'add' | 'del' | 'hunk' | 'ctx';
  text: string;
}

export function parseDiffLines(diffText: string): DiffLineItem[] {
  if (!diffText) return [];
  return diffText.split(/\r?\n/).map((line) => {
    if (line.startsWith('@@')) return { kind: 'hunk', text: line };
    if (line.startsWith('+') && !line.startsWith('+++')) return { kind: 'add', text: line };
    if (line.startsWith('-') && !line.startsWith('---')) return { kind: 'del', text: line };
    return { kind: 'ctx', text: line };
  });
}

export function looksLikeUnifiedDiff(text: string): boolean {
  if (!text || text.length < 16) return false;
  return /^(\+\+\+|---|@@ |diff --git )/m.test(text);
}

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatRelativeTime(ts: number | string | null | undefined): string {
  if (!ts) return '';
  let num = typeof ts === 'number' ? ts : Date.parse(String(ts)) / 1000;
  if (!Number.isFinite(num) || num <= 0) return '';
  if (num > 1e11) num = num / 1000;
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - num));
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  const d = new Date(num * 1000);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
