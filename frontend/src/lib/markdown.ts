import { marked } from 'marked';
import DOMPurify from 'dompurify';
import hljs from 'highlight.js';

marked.setOptions({
  gfm: true,
  breaks: true,
});

export function renderMarkdownHtml(raw: string): string {
  if (!raw) return '';
  const html = marked.parse(raw, { async: false }) as string;
  return DOMPurify.sanitize(html, {
    USE_PROFILES: { html: true },
    ADD_ATTR: ['target', 'rel'],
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
    try {
      if (lang && hljs.getLanguage(lang)) {
        code.innerHTML = hljs.highlight(code.textContent || '', { language: lang }).value;
      } else {
        hljs.highlightElement(code as HTMLElement);
      }
    } catch {
      // ignore highlight errors
    }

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
      navigator.clipboard?.writeText(text).then(
        () => {
          btn.textContent = '已复制';
          window.setTimeout(() => {
            btn.textContent = '复制';
          }, 1500);
        },
        () => {}
      );
    });

    head.append(label, btn);
    pre.parentNode?.insertBefore(wrap, pre);
    wrap.append(head, pre);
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
  const num = typeof ts === 'number' ? ts : Date.parse(String(ts)) / 1000;
  if (!Number.isFinite(num) || num <= 0) return '';
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - num));
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  const d = new Date(num * 1000);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
