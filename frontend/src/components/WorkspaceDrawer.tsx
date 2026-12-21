import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  ChevronRight,
  CornerLeftUp,
  Download,
  File as FileIcon,
  Folder,
  GitBranch,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import hljs from 'highlight.js';
import type {
  AgentId,
  DrawerTab,
  FileTreeEntry,
  PreviewTarget,
  WorkspaceChanges,
} from '../types';
import { api, buildFileUrl } from '../lib/api';
import { formatBytes, parseDiffLines, renderMarkdownHtml } from '../lib/markdown';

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
  const officeHostRef = useRef<HTMLDivElement | null>(null);

  const loadDirectory = useCallback(
    async (dirPath: string) => {
      setTreeLoading(true);
      setTreeError('');
      try {
        const res = await api.listTree(agentId, dirPath);
        setTreePath(res.path);
        setTreeParent(res.parent || '');
        setTreeEntries(res.entries || []);
      } catch (err) {
        setTreeError(err instanceof Error ? err.message : '目录加载失败');
      } finally {
        setTreeLoading(false);
      }
    },
    [agentId]
  );

  useEffect(() => {
    if (!open || tab !== 'files') return;
    setFileQuery('');
    setSearchResults(null);
    void loadDirectory(cwd || '');
  }, [open, tab, cwd, loadDirectory]);

  useEffect(() => {
    if (!open || tab !== 'files') return;
    const q = fileQuery.trim();
    if (!q) {
      setSearchResults(null);
      return;
    }
    const timer = window.setTimeout(async () => {
      try {
        const res = await api.searchFiles(agentId, treePath || cwd || '', q);
        setSearchResults(res.items || []);
      } catch {
        setSearchResults([]);
      }
    }, 220);
    return () => window.clearTimeout(timer);
  }, [fileQuery, open, tab, agentId, treePath, cwd]);

  // Preview rendering effect
  useEffect(() => {
    if (!open || tab !== 'preview' || !previewTarget) return;
    let cancelled = false;
    const ext = (previewTarget.ext || `.${previewTarget.name.split('.').pop() || ''}`).toLowerCase();
    const url = buildFileUrl(previewTarget.path, agentId, false);

    setPreviewHtml('');
    setPreviewText('');
    setPreviewError('');
    if (officeHostRef.current) officeHostRef.current.innerHTML = '';

    if (IMAGE_EXT.has(ext) || VIDEO_EXT.has(ext) || AUDIO_EXT.has(ext)) {
      setPreviewLoading(false);
      return;
    }

    const run = async () => {
      setPreviewLoading(true);
      try {
        if (TEXT_EXT.has(ext)) {
          const resp = await fetch(url, { credentials: 'same-origin' });
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const txt = await resp.text();
          if (cancelled) return;
          if (ext === '.md' || ext === '.markdown') {
            setPreviewHtml(renderMarkdownHtml(txt));
          } else {
            setPreviewText(txt.slice(0, 200_000));
          }
          return;
        }

        if (ext === '.pdf') {
          loadCssOnce('vendor/pdf_viewer.min.css');
          await loadScriptOnce('vendor/pdf.min.js');
          if (cancelled || !officeHostRef.current) return;
          const pdfjsLib = (window as unknown as { pdfjsLib: { GlobalWorkerOptions: { workerSrc: string }; getDocument: (u: string) => { promise: Promise<{ numPages: number; getPage: (n: number) => Promise<{ getViewport: (o: { scale: number }) => { width: number; height: number }; render: (o: unknown) => { promise: Promise<void> } }> }> } } }).pdfjsLib;
          pdfjsLib.GlobalWorkerOptions.workerSrc = 'vendor/pdf.worker.min.js';
          const doc = await pdfjsLib.getDocument(url).promise;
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
          const blob = await resp.blob();
          if (cancelled || !officeHostRef.current) return;
          const docx = (window as unknown as { docx: { renderAsync: (b: Blob, el: HTMLElement) => Promise<void> } }).docx;
          await docx.renderAsync(blob, officeHostRef.current);
          return;
        }

        if (ext === '.xlsx' || ext === '.xls' || ext === '.xlsm') {
          await loadScriptOnce('vendor/xlsx.full.min.js');
          const resp = await fetch(url, { credentials: 'same-origin' });
          const buf = await resp.arrayBuffer();
          if (cancelled || !officeHostRef.current) return;
          const XLSX = (window as unknown as { XLSX: { read: (d: ArrayBuffer, o: { type: string }) => { SheetNames: string[]; Sheets: Record<string, unknown> }; utils: { sheet_to_html: (s: unknown) => string } } }).XLSX;
          const wb = XLSX.read(buf, { type: 'array' });
          const first = wb.SheetNames[0];
          if (first) {
            officeHostRef.current.innerHTML = XLSX.utils.sheet_to_html(wb.Sheets[first]);
          }
          return;
        }

        setPreviewError('该文件格式暂不支持内置预览，可点击右上角下载或直接打开。');
      } catch (err) {
        if (!cancelled) {
          setPreviewError(err instanceof Error ? err.message : '预览失败');
        }
      } finally {
        if (!cancelled) setPreviewLoading(false);
      }
    };

    void run();
    return () => {
      cancelled = true;
    };
  }, [open, tab, previewTarget, agentId]);

  if (!open) return null;

  const previewExt = previewTarget
    ? (previewTarget.ext || `.${previewTarget.name.split('.').pop() || ''}`).toLowerCase()
    : '';
  const previewUrl = previewTarget ? buildFileUrl(previewTarget.path, agentId, false) : '';

  const listToRender = searchResults !== null ? searchResults : treeEntries;

  return (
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

                    {openDiff && f.diff ? (
                      <div className="diff-code">
                        {parseDiffLines(f.diff).map((dl, i) => (
                          <div key={i} className={`diff-line ${dl.kind}`}>
                            {dl.text || ' '}
                          </div>
                        ))}
                      </div>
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
          <div>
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
                  <a
                    className="header-pill-btn"
                    href={buildFileUrl(previewTarget.path, agentId, true)}
                    download={previewTarget.name}
                  >
                    <Download size={14} />
                    <span>下载</span>
                  </a>
                </div>

                <div className="preview-frame">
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
                    <div className="prose" dangerouslySetInnerHTML={{ __html: previewHtml }} />
                  ) : previewText ? (
                    <pre
                      className="mono"
                      style={{ margin: 0, fontSize: 'var(--text-sm)', overflowX: 'auto', whiteSpace: 'pre-wrap' }}
                      dangerouslySetInnerHTML={{
                        __html: hljs.highlightAuto(previewText).value,
                      }}
                    />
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
  );
}
