import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  ChevronRight,
  CornerLeftUp,
  Download,
  Eye,
  File as FileIcon,
  Folder,
  GitBranch,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import DOMPurify from 'dompurify';
import type {
  AgentId,
  DrawerTab,
  FileTreeEntry,
  PreviewTarget,
  WorkspaceChanges,
} from '../types';
import { api, buildFileUrl } from '../lib/api';
import { enhanceCodeBlocks, formatBytes, loadHljs, parseDiffLines, renderMarkdownHtml } from '../lib/markdown';

interface WorkspaceDrawerProps {
  open: boolean;
  tab: DrawerTab;
  agentId: AgentId;
  sessionId: string | null;
  cwd: string;
  changes: WorkspaceChanges | null;
  changesLoading: boolean;
  previewTarget: PreviewTarget | null;
  onTabChange: (t: DrawerTab) => void;
  onClose: () => void;
  onRefreshChanges: () => void;
  onSelectPreview: (target: PreviewTarget) => void;
}

const loadedVendors = new Set<string>();
function loadScriptOnce(src: string): Promise<void> {
  if (loadedVendors.has(src)) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const sc = document.createElement('script');
    sc.src = src;
    sc.onload = () => {
      loadedVendors.add(src);
      resolve();
    };
    sc.onerror = () => reject(new Error(`加载脚本失败: ${src}`));
    document.head.appendChild(sc);
  });
}

function loadCssOnce(href: string): void {
  if (loadedVendors.has(href)) return;
  loadedVendors.add(href);
  const ln = document.createElement('link');
  ln.rel = 'stylesheet';
  ln.href = href;
  document.head.appendChild(ln);
}

const IMAGE_EXT = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.ico', '.avif']);
const VIDEO_EXT = new Set(['.mp4', '.webm', '.mov', '.m4v']);
const AUDIO_EXT = new Set(['.mp3', '.wav', '.ogg', '.flac', '.aac', '.m4a', '.opus']);
const TEXT_EXT = new Set([
  '.txt', '.md', '.markdown', '.json', '.jsonl', '.yaml', '.yml', '.toml', '.xml',
  '.html', '.htm', '.css', '.scss', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx',
  '.py', '.pyw', '.java', '.c', '.cpp', '.h', '.hpp', '.cs', '.go', '.rs', '.rb',
  '.php', '.sh', '.bash', '.ps1', '.bat', '.cmd', '.sql', '.log', '.ini', '.cfg', '.csv', '.tsv', '.diff', '.patch',
]);
const EXT_TO_LANG: Record<string, string> = {
  '.ts': 'typescript', '.tsx': 'typescript', '.js': 'javascript', '.jsx': 'javascript',
  '.mjs': 'javascript', '.cjs': 'javascript', '.py': 'python', '.pyw': 'python',
  '.json': 'json', '.jsonl': 'json', '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'ini',
  '.ini': 'ini', '.cfg': 'ini', '.xml': 'xml', '.html': 'xml', '.htm': 'xml',
  '.css': 'css', '.scss': 'scss', '.sh': 'bash', '.bash': 'bash', '.ps1': 'powershell',
  '.bat': 'dos', '.cmd': 'dos', '.sql': 'sql', '.go': 'go', '.rs': 'rust',
  '.java': 'java', '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.hpp': 'cpp',
  '.cs': 'csharp', '.rb': 'ruby', '.php': 'php', '.diff': 'diff', '.patch': 'diff',
};
const MAX_HIGHLIGHT_CHARS = 50_000;
const MAX_PREVIEW_CHARS = 200_000;
const PLAIN_NO_AUTO_HL = new Set(['.log', '.txt', '.csv', '.tsv']);

type XLSXWorkbook = {
  SheetNames: string[];
  Sheets: Record<string, unknown>;
  utils: { sheet_to_html: (s: unknown) => string };
};

type PdfDocLike = {
  numPages: number;
  destroy?: () => void;
  getPage: (n: number) => Promise<{
    getViewport: (o: { scale: number }) => { width: number; height: number };
    render: (o: unknown) => { promise: Promise<void> };
  }>;
};

type PdfJsLibLike = {
  GlobalWorkerOptions: { workerSrc: string };
  getDocument: (u: string | { url: string; isEvalSupported?: boolean }) => { promise: Promise<PdfDocLike> };
};

export function WorkspaceDrawer({
  open,
  tab,
  agentId,
  cwd,
  changes,
  changesLoading,
  previewTarget,
  onTabChange,
  onClose,
  onRefreshChanges,
  onSelectPreview,
}: WorkspaceDrawerProps) {
  const [expandedDiffs, setExpandedDiffs] = useState<Record<string, boolean>>({});
  const [treePath, setTreePath] = useState('');
  const [treeParent, setTreeParent] = useState('');
  const [treeEntries, setTreeEntries] = useState<FileTreeEntry[]>([]);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState('');
  const [fileQuery, setFileQuery] = useState('');
  const [searchResults, setSearchResults] = useState<FileTreeEntry[] | null>(null);

  const [previewHtml, setPreviewHtml] = useState('');
  const [previewText, setPreviewText] = useState('');
  const [previewError, setPreviewError] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewTruncated, setPreviewTruncated] = useState(false);
  const [previewHlSkipped, setPreviewHlSkipped] = useState(false);
  const [highlightedPreviewHtml, setHighlightedPreviewHtml] = useState<string | null>(null);
  const [xlsxSheets, setXlsxSheets] = useState<string[]>([]);
  const [xlsxActive, setXlsxActive] = useState('');
  const [codeWrap, setCodeWrap] = useState(false);
  const officeHostRef = useRef<HTMLDivElement | null>(null);
  const mdPreviewRef = useRef<HTMLDivElement | null>(null);
  const xlsxWbRef = useRef<XLSXWorkbook | null>(null);
  const treeSeqRef = useRef(0);
  const searchSeqRef = useRef(0);
  const loadedRootRef = useRef<{ agentId: string; cwd: string } | null>(null);
  const loadedPreviewKeyRef = useRef('');
  const treePathRef = useRef('');
  treePathRef.current = treePath;

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (document.querySelector('dialog[open]')) return;
      onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  useEffect(() => {
    loadedRootRef.current = null;
    loadedPreviewKeyRef.current = '';
    treePathRef.current = '';
    treeSeqRef.current += 1;
    searchSeqRef.current += 1;
    setTreePath('');
    setTreeParent('');
    setTreeEntries([]);
    setTreeError('');
    setFileQuery('');
    setSearchResults(null);
    setExpandedDiffs({});
    setPreviewHtml('');
    setPreviewText('');
    setPreviewError('');
    setPreviewTruncated(false);
    setPreviewHlSkipped(false);
    setHighlightedPreviewHtml(null);
    setXlsxSheets([]);
    setXlsxActive('');
    xlsxWbRef.current = null;
  }, [agentId]);

  const loadDirectory = useCallback(
    async (dirPath: string) => {
      const seq = ++treeSeqRef.current;
      setTreeLoading(true);
      setTreeError('');
      try {
        const res = await api.listTree(agentId, dirPath);
        if (seq !== treeSeqRef.current) return;
        treePathRef.current = res.path;
        setTreePath(res.path);
        setTreeParent(res.parent || '');
        setTreeEntries(res.entries || []);
      } catch (err) {
        if (seq !== treeSeqRef.current) return;
        setTreeError(err instanceof Error ? err.message : '目录加载失败');
      } finally {
        if (seq === treeSeqRef.current) setTreeLoading(false);
      }
    },
    [agentId]
  );

  useEffect(() => {
    if (!open || tab !== 'files') return;
    const nextCwd = cwd || '';
    const loaded = loadedRootRef.current;
    const needsReset =
      !treePathRef.current ||
      !loaded ||
      loaded.agentId !== agentId ||
      loaded.cwd !== nextCwd;
    if (needsReset) {
      loadedRootRef.current = { agentId, cwd: nextCwd };
      setFileQuery('');
      setSearchResults(null);
      void loadDirectory(nextCwd);
    }
  }, [open, tab, cwd, agentId, loadDirectory]);

  useEffect(() => {
    if (!open || tab !== 'files') return;
    const q = fileQuery.trim();
    const seq = ++searchSeqRef.current;
    if (!q) {
      setSearchResults(null);
      return;
    }
    const timer = window.setTimeout(async () => {
      try {
        const res = await api.searchFiles(agentId, treePath || cwd || '', q);
        if (seq !== searchSeqRef.current) return;
        setSearchResults(res.items || []);
      } catch {
        if (seq !== searchSeqRef.current) return;
        setSearchResults([]);
      }
    }, 220);
    return () => window.clearTimeout(timer);
  }, [fileQuery, open, tab, agentId, treePath, cwd]);

  // Preview rendering effect
  useEffect(() => {
    if (!open) {
      loadedPreviewKeyRef.current = '';
      return;
    }
    if (tab !== 'preview' || !previewTarget) return;
    let cancelled = false;
    let pdfDoc: { destroy?: () => void } | null = null;
    const ext = (previewTarget.ext || `.${previewTarget.name.split('.').pop() || ''}`).toLowerCase();
    const previewKey = `${agentId}::${previewTarget.path}`;
    const canCache =
      TEXT_EXT.has(ext) || IMAGE_EXT.has(ext) || VIDEO_EXT.has(ext) || AUDIO_EXT.has(ext);
    if (canCache && loadedPreviewKeyRef.current === previewKey) {
      return;
    }
    const url = buildFileUrl(previewTarget.path, agentId, false);

    setPreviewHtml('');
    setPreviewText('');
    setPreviewError('');
    setPreviewTruncated(false);
    setPreviewHlSkipped(false);
    setHighlightedPreviewHtml(null);
    setXlsxSheets([]);
    setXlsxActive('');
    xlsxWbRef.current = null;
    if (officeHostRef.current) officeHostRef.current.innerHTML = '';

    if (IMAGE_EXT.has(ext) || VIDEO_EXT.has(ext) || AUDIO_EXT.has(ext)) {
      loadedPreviewKeyRef.current = previewKey;
      setPreviewLoading(false);
      return;
    }

    const run = async () => {
      setPreviewLoading(true);
      try {
        if (TEXT_EXT.has(ext)) {
          const resp = await fetch(url, { credentials: 'same-origin' });
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const buf = await resp.arrayBuffer();
          let txt = '';
          try {
            txt = new TextDecoder('utf-8', { fatal: true }).decode(buf);
          } catch {
            try {
              txt = new TextDecoder('gb18030').decode(buf);
            } catch {
              txt = new TextDecoder('utf-8').decode(buf);
            }
          }
          if (cancelled) return;
          loadedPreviewKeyRef.current = previewKey;
          if (ext === '.md' || ext === '.markdown') {
            setPreviewHtml(
              renderMarkdownHtml(txt, {
                baseFilePath: previewTarget.path,
                resolveFileUrl: (absPath) => buildFileUrl(absPath, agentId, false),
              })
            );
          } else {
            setPreviewTruncated(txt.length > MAX_PREVIEW_CHARS);
            setPreviewText(txt.slice(0, MAX_PREVIEW_CHARS));
          }
          return;
        }

        if (ext === '.pdf') {
          loadCssOnce('vendor/pdf_viewer.min.css');
          await loadScriptOnce('vendor/pdf.min.js');
          if (cancelled || !officeHostRef.current) return;
          const pdfjsLib = (window as unknown as { pdfjsLib: PdfJsLibLike }).pdfjsLib;
          pdfjsLib.GlobalWorkerOptions.workerSrc = 'vendor/pdf.worker.min.js';
          const doc = await pdfjsLib.getDocument({ url, isEvalSupported: false }).promise;
          pdfDoc = doc;
          const host = officeHostRef.current;
          const maxPages = Math.min(doc.numPages, 15);
          for (let p = 1; p <= maxPages; p++) {
            if (cancelled) break;
            const page = await doc.getPage(p);
            const vp = page.getViewport({ scale: 1.35 });
            const canvas = document.createElement('canvas');
            canvas.width = vp.width;
            canvas.height = vp.height;
            canvas.style.width = '100%';
            canvas.style.height = 'auto';
            canvas.style.marginBottom = '10px';
            host.appendChild(canvas);
            const ctx = canvas.getContext('2d');
            if (ctx) await page.render({ canvasContext: ctx, viewport: vp }).promise;
          }
          return;
        }

        if (ext === '.docx') {
          await loadScriptOnce('vendor/jszip.min.js');
          await loadScriptOnce('vendor/docx-preview.min.js');
          const resp = await fetch(url, { credentials: 'same-origin' });
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const blob = await resp.blob();
          if (cancelled || !officeHostRef.current) return;
          const docx = (window as unknown as { docx: { renderAsync: (b: Blob, el: HTMLElement, style?: unknown, opts?: { useBase64URL?: boolean }) => Promise<void> } }).docx;
          await docx.renderAsync(blob, officeHostRef.current, undefined, { useBase64URL: true });
          return;
        }

        if (ext === '.xlsx' || ext === '.xls' || ext === '.xlsm') {
          await loadScriptOnce('vendor/xlsx.full.min.js');
          const resp = await fetch(url, { credentials: 'same-origin' });
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const buf = await resp.arrayBuffer();
          if (cancelled || !officeHostRef.current) return;
          const XLSX = (window as unknown as { XLSX: { read: (d: ArrayBuffer, o: { type: string }) => XLSXWorkbook; utils: XLSXWorkbook['utils'] } }).XLSX;
          const wb = XLSX.read(buf, { type: 'array' });
          xlsxWbRef.current = wb;
          const names = wb.SheetNames || [];
          setXlsxSheets(names);
          const first = names[0];
          if (first) {
            const rawHtml = XLSX.utils.sheet_to_html(wb.Sheets[first]);
            setXlsxActive(first);
            officeHostRef.current.innerHTML = DOMPurify.sanitize(rawHtml, {
              USE_PROFILES: { html: true },
            });
          }
          return;
        }

        setPreviewError('该文件格式暂不支持内置预览，可点击右上角下载。');
      } catch (err) {
        if (!cancelled) {
          loadedPreviewKeyRef.current = '';
          setPreviewError(err instanceof Error ? err.message : '预览失败');
        }
      } finally {
        if (!cancelled) setPreviewLoading(false);
      }
    };

    void run();
    return () => {
      cancelled = true;
      try {
        pdfDoc?.destroy?.();
      } catch {
        // ignore pdf cleanup errors
      }
    };
  }, [open, tab, previewTarget, agentId]);

  useEffect(() => {
    if (!open || tab !== 'preview' || !previewHtml) return;
    enhanceCodeBlocks(mdPreviewRef.current);
  }, [open, tab, previewHtml]);

  const previewExt = previewTarget
    ? (previewTarget.ext || `.${previewTarget.name.split('.').pop() || ''}`).toLowerCase()
    : '';

  useEffect(() => {
    if (!previewText) {
      setHighlightedPreviewHtml(null);
      setPreviewHlSkipped(false);
      return;
    }
    if (previewText.length > MAX_HIGHLIGHT_CHARS) {
      setHighlightedPreviewHtml(null);
      setPreviewHlSkipped(true);
      return;
    }
    let cancelled = false;
    setPreviewHlSkipped(false);
    void loadHljs().then((hljs) => {
      if (cancelled) return;
      const lang = EXT_TO_LANG[previewExt];
      try {
        if (lang && hljs.getLanguage(lang)) {
          setHighlightedPreviewHtml(hljs.highlight(previewText, { language: lang }).value);
        } else if (PLAIN_NO_AUTO_HL.has(previewExt)) {
          setHighlightedPreviewHtml(null);
        } else {
          setHighlightedPreviewHtml(hljs.highlightAuto(previewText).value);
        }
      } catch {
        setHighlightedPreviewHtml(null);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [previewText, previewExt]);

  const renderXlsxSheet = (name: string) => {
    const wb = xlsxWbRef.current;
    if (!wb || !officeHostRef.current) return;
    const sh = wb.Sheets[name];
    if (!sh) return;
    const rawHtml = wb.utils.sheet_to_html(sh);
    officeHostRef.current.innerHTML = DOMPurify.sanitize(rawHtml, { USE_PROFILES: { html: true } });
    setXlsxActive(name);
  };

  if (!open) return null;

  const isCodePreview = Boolean(previewText && !previewLoading && !previewError && !previewHtml);
  const previewUrl = previewTarget ? buildFileUrl(previewTarget.path, agentId, false) : '';

  const listToRender = searchResults !== null ? searchResults : treeEntries;

  return (
    <>
      <div className="drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside className="workspace-drawer" aria-label="工作区面板">
      <div className="drawer-head">
        <div className="drawer-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'changes'}
            className={`drawer-tab${tab === 'changes' ? ' active' : ''}`}
            onClick={() => onTabChange('changes')}
          >
            <span>改动</span>
            {changes?.summary.files ? (
              <span className="tabular count-text">{changes.summary.files}</span>
            ) : null}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'files'}
            className={`drawer-tab${tab === 'files' ? ' active' : ''}`}
            onClick={() => onTabChange('files')}
          >
            <span>文件</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'preview'}
            className={`drawer-tab${tab === 'preview' ? ' active' : ''}`}
            onClick={() => onTabChange('preview')}
          >
            <span>预览</span>
          </button>
        </div>

        <button
          type="button"
          className="icon-btn"
          aria-label="关闭工作区面板"
          onClick={onClose}
        >
          <X size={16} />
        </button>
      </div>

      <div className="drawer-body">
        {tab === 'changes' ? (
          <div>
            <div className="diff-summary-bar">
              <div style={{ display: 'flex', alignItems: 'center', gap: 7, minWidth: 0 }}>
                <GitBranch size={14} />
                <span className="mono" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {changes?.is_git ? changes.branch || 'HEAD' : '非 Git 工作区'}
                </span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                {changes?.is_git ? (
                  <span className="tabular mono">
                    <span className="diff-stat-add">+{changes.summary.additions}</span>{' '}
                    <span className="diff-stat-del">-{changes.summary.deletions}</span>
                  </span>
                ) : null}
                <button
                  type="button"
                  className="icon-btn"
                  title="刷新改动"
                  aria-label="刷新改动"
                  onClick={onRefreshChanges}
                >
                  <RefreshCw size={14} />
                </button>
              </div>
            </div>

            {changesLoading ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>正在扫描工作区改动...</div>
            ) : !changes?.is_git ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                当前目录不是 Git 仓库，可切换至「文件」页签浏览目录。
              </div>
            ) : changes.files.length === 0 ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                工作区干净，暂无未提交改动。
              </div>
            ) : (
              changes.files.map((f) => {
                const openDiff = Boolean(expandedDiffs[f.path]);
                return (
                  <div key={f.path} className="diff-file-card">
                    <div className="diff-file-row">
                      <button
                        type="button"
                        className="diff-file-head"
                        aria-expanded={openDiff}
                        onClick={() =>
                          setExpandedDiffs((prev) => ({ ...prev, [f.path]: !prev[f.path] }))
                        }
                      >
                        {openDiff ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                        <span className="mono" style={{ fontWeight: 600 }}>
                          {f.status}
                        </span>
                        <span className="tree-name mono">{f.path}</span>
                        <span className="tabular mono" style={{ flexShrink: 0 }}>
                          <span className="diff-stat-add">+{f.additions}</span>{' '}
                          <span className="diff-stat-del">-{f.deletions}</span>
                        </span>
                      </button>
                      {f.status !== 'D' && f.abs_path ? (
                        <button
                          type="button"
                          className="icon-btn diff-preview-btn"
                          title="预览文件"
                          aria-label={`预览文件 ${f.path}`}
                          onClick={() => {
                            const name = f.path.split(/[\\/]/).filter(Boolean).pop() || f.path;
                            const dot = name.lastIndexOf('.');
                            const ext = dot > 0 ? name.slice(dot).toLowerCase() : '';
                            onSelectPreview({ name, path: f.abs_path, ext });
                            onTabChange('preview');
                          }}
                        >
                          <Eye size={14} />
                        </button>
                      ) : null}
                    </div>

                    {openDiff && f.diff ? (
                      <>
                        {f.truncated ? (
                          <div className="preview-truncate-note">Diff 内容较长，已截断显示前 64KB</div>
                        ) : null}
                        <div className="diff-code">
                          {parseDiffLines(f.diff).map((dl, i) => (
                            <div key={i} className={`diff-line ${dl.kind}`}>
                              {dl.text || ' '}
                            </div>
                          ))}
                        </div>
                      </>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>
        ) : null}

        {tab === 'files' ? (
          <div>
            <div className="search-box" style={{ marginBottom: 10 }}>
              <Search size={14} className="search-box-icon" />
              <input
                type="search"
                className="search-input"
                aria-label="搜索工作区文件"
                placeholder="搜索文件名..."
                value={fileQuery}
                onChange={(e) => setFileQuery(e.target.value)}
              />
              {fileQuery ? (
                <button
                  type="button"
                  className="search-clear"
                  aria-label="清除文件搜索"
                  onClick={() => setFileQuery('')}
                >
                  <X size={13} />
                </button>
              ) : null}
            </div>

            {treePath && searchResults === null ? (
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  marginBottom: 8,
                  fontSize: 'var(--text-sm)',
                  color: 'var(--fg-muted)',
                }}
              >
                {treeParent ? (
                  <button
                    type="button"
                    className="icon-btn"
                    title="返回上级"
                    aria-label="返回上级"
                    onClick={() => void loadDirectory(treeParent)}
                  >
                    <CornerLeftUp size={14} />
                  </button>
                ) : null}
                <span className="mono" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {treePath}
                </span>
              </div>
            ) : null}

            {treeLoading ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>加载目录中...</div>
            ) : treeError ? (
              <div style={{ color: 'var(--danger)', fontSize: 'var(--text-sm)' }}>{treeError}</div>
            ) : listToRender.length === 0 ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>目录为空</div>
            ) : (
              listToRender.map((entry) => (
                <button
                  key={entry.path}
                  type="button"
                  className="tree-row"
                  onClick={() => {
                    if (entry.is_dir) {
                      setFileQuery('');
                      setSearchResults(null);
                      void loadDirectory(entry.path);
                    } else {
                      onSelectPreview({ name: entry.name, path: entry.path, ext: entry.ext });
                      onTabChange('preview');
                    }
                  }}
                >
                  {entry.is_dir ? <Folder size={15} /> : <FileIcon size={15} />}
                  <span className="tree-name mono">{entry.rel || entry.name}</span>
                  {!entry.is_dir ? (
                    <span className="tree-size tabular">{formatBytes(entry.size)}</span>
                  ) : null}
                </button>
              ))
            )}
          </div>
        ) : null}

        {tab === 'preview' ? (
          <div className={`preview-pane${isCodePreview ? ' is-code' : ''}`}>
            {!previewTarget ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                点击对话中的文件卡片或「文件」列表中的任意文件即可在此预览。
              </div>
            ) : (
              <>
                <div className="preview-toolbar">
                  <span className="tree-name mono" style={{ fontWeight: 600 }} title={previewTarget.path}>
                    {previewTarget.name}
                  </span>
                  <div className="preview-toolbar-actions">
                    {isCodePreview ? (
                      <button
                        type="button"
                        className={`header-pill-btn${codeWrap ? ' active' : ''}`}
                        onClick={() => setCodeWrap((v) => !v)}
                      >
                        {codeWrap ? '取消换行' : '自动换行'}
                      </button>
                    ) : null}
                    <a
                      className="header-pill-btn"
                      href={buildFileUrl(previewTarget.path, agentId, true)}
                      download={previewTarget.name}
                    >
                      <Download size={14} />
                      <span>下载</span>
                    </a>
                  </div>
                </div>

                {xlsxSheets.length > 1 ? (
                  <div className="xlsx-sheet-tabs" role="tablist" aria-label="工作表切换">
                    {xlsxSheets.map((sh) => (
                      <button
                        key={sh}
                        type="button"
                        role="tab"
                        aria-selected={xlsxActive === sh}
                        className={`header-pill-btn${xlsxActive === sh ? ' active' : ''}`}
                        onClick={() => renderXlsxSheet(sh)}
                      >
                        {sh}
                      </button>
                    ))}
                  </div>
                ) : null}

                {previewTruncated ? (
                  <div className="preview-truncate-note">文件内容超过 200,000 字符，已截断显示</div>
                ) : previewHlSkipped ? (
                  <div className="preview-truncate-note">文件内容超过 50,000 字符，已跳过语法高亮以保持流畅</div>
                ) : null}

                <div className={`preview-frame${isCodePreview ? ' is-code' : ''}`}>
                  {previewLoading ? (
                    <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>正在渲染预览...</div>
                  ) : previewError ? (
                    <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>{previewError}</div>
                  ) : IMAGE_EXT.has(previewExt) ? (
                    <img src={previewUrl} alt={previewTarget.name} />
                  ) : VIDEO_EXT.has(previewExt) ? (
                    <video src={previewUrl} controls />
                  ) : AUDIO_EXT.has(previewExt) ? (
                    <audio src={previewUrl} controls />
                  ) : previewHtml ? (
                    <div
                      ref={mdPreviewRef}
                      className="prose"
                      dangerouslySetInnerHTML={{ __html: previewHtml }}
                      onClick={(e) => {
                        const a = (e.target as HTMLElement | null)?.closest('a[data-local-file]');
                        if (!a) return;
                        e.preventDefault();
                        const p = a.getAttribute('data-local-file') || '';
                        if (!p) return;
                        const name = p.split(/[\\/]/).filter(Boolean).pop() || p;
                        const dot = name.lastIndexOf('.');
                        const ext = dot > 0 ? name.slice(dot).toLowerCase() : '';
                        onSelectPreview({ name, path: p, ext });
                      }}
                    />
                  ) : previewText ? (
                    highlightedPreviewHtml ? (
                      <pre
                        className={`preview-code-pre mono hljs${codeWrap ? ' wrap' : ''}`}
                        dangerouslySetInnerHTML={{ __html: highlightedPreviewHtml }}
                      />
                    ) : (
                      <pre className={`preview-code-pre mono${codeWrap ? ' wrap' : ''}`}>
                        {previewText}
                      </pre>
                    )
                  ) : (
                    <div ref={officeHostRef} />
                  )}
                </div>
              </>
            )}
          </div>
        ) : null}
      </div>
      </aside>
    </>
  );
}
