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
  History,
  RefreshCw,
  RotateCcw,
  Search,
  X,
} from 'lucide-react';
import DOMPurify from 'dompurify';
import type {
  AgentId,
  CheckpointRecord,
  CheckpointRestoreResult,
  DrawerTab,
  FileTreeEntry,
  PreviewTarget,
  RewindPreview,
  WorkspaceChanges,
} from '../types';
import { api, apiUrl, buildFileUrl, fetchAuthorized, notifyUnauthorized, UnauthorizedError } from '../lib/api';
import { enhanceCodeBlocks, formatBytes, formatRelativeTime, loadHljs, parseDiffLines, renderMarkdownHtml } from '../lib/markdown';

interface WorkspaceDrawerProps {
  open: boolean;
  tab: DrawerTab;
  agentId: AgentId;
  sessionId: string | null;
  cwd: string;
  changes: WorkspaceChanges | null;
  changesLoading: boolean;
  previewTarget: PreviewTarget | null;
  isRunning?: boolean;
  onTabChange: (t: DrawerTab) => void;
  onClose: () => void;
  onRefreshChanges: () => void;
  onSelectPreview: (target: PreviewTarget) => void;
  onCheckpointRestored?: (res: CheckpointRestoreResult) => void;
}

const loadedScripts = new Map<string, Promise<void>>();
const loadedStyles = new Set<string>();
const fetchedScriptTexts = new Map<string, Promise<string>>();

function loadScriptOnce(src: string): Promise<void> {
  const existing = loadedScripts.get(src);
  if (existing) return existing;
  const p = new Promise<void>((resolve, reject) => {
    const sc = document.createElement('script');
    sc.src = src;
    sc.onload = () => resolve();
    sc.onerror = () => {
      sc.remove();
      loadedScripts.delete(src);
      reject(new Error(`加载脚本失败: ${src}`));
    };
    document.head.appendChild(sc);
  });
  loadedScripts.set(src, p);
  return p;
}

function fetchScriptTextOnce(src: string): Promise<string> {
  const existing = fetchedScriptTexts.get(src);
  if (existing) return existing;
  const p = fetch(src, { credentials: 'same-origin' })
    .then((res) => {
      if (!res.ok) throw new Error(`加载脚本失败 (${res.status}): ${src}`);
      return res.text();
    })
    .catch((err) => {
      fetchedScriptTexts.delete(src);
      throw err;
    });
  fetchedScriptTexts.set(src, p);
  return p;
}

function makeRandomToken(): string {
  try {
    const arr = new Uint8Array(16);
    crypto.getRandomValues(arr);
    return Array.from(arr, (b) => b.toString(16).padStart(2, '0')).join('');
  } catch {
    return `${Date.now().toString(16)}_${Math.random().toString(16).slice(2)}`;
  }
}

function escapeInlineScript(src: string): string {
  return src.replace(/<\/script/gi, '<\\/script');
}

function buildDocxSandboxHtml(nonce: string, token: string, jszipSrc: string, docxSrc: string): string {
  const safeJszip = escapeInlineScript(jszipSrc);
  const safeDocx = escapeInlineScript(docxSrc);
  const tokenJson = JSON.stringify(token);
  return [
    '<!doctype html><html><head><meta charset="utf-8">',
    `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; img-src data: blob:; font-src data: blob:; connect-src 'none'; base-uri 'none';">`,
    '<style>',
    'html,body{margin:0;padding:0;background:#ffffff;color:#111111;font-family:system-ui,-apple-system,sans-serif;}',
    '#docx-host{width:100%;box-sizing:border-box;overflow-x:auto;}',
    '.docx-wrapper{background:#e8e6e0!important;padding:12px!important;min-height:100%;box-sizing:border-box;}',
    '.docx-wrapper>section.docx{box-shadow:0 1px 6px rgba(0,0,0,0.16)!important;margin-bottom:12px!important;}',
    '</style></head><body><div id="docx-host"></div>',
    `<script nonce="${nonce}">${safeJszip}</script>`,
    `<script nonce="${nonce}">${safeDocx}</script>`,
    `<script nonce="${nonce}">`,
    '(function(){',
    `var TOKEN=${tokenJson};`,
    'var host=document.getElementById("docx-host");',
    'var rendered=false;',
    'function reportHeight(){',
    '  var h=Math.max(document.documentElement.scrollHeight||0,document.body.scrollHeight||0,host?host.scrollHeight:0);',
    '  window.parent.postMessage({type:"docx-height",token:TOKEN,height:h},"*");',
    '}',
    'function hardenDom(root){',
    '  if(!root)return;',
    '  var bad=root.querySelectorAll("script,iframe,object,embed,base,meta,link");',
    '  for(var i=0;i<bad.length;i++){bad[i].remove();}',
    '  var all=root.querySelectorAll("*");',
    '  for(var j=0;j<all.length;j++){',
    '    var el=all[j];',
    '    var attrs=el.attributes;',
    '    for(var k=attrs.length-1;k>=0;k--){',
    '      var an=attrs[k].name.toLowerCase();',
    '      if(an.indexOf("on")===0){el.removeAttribute(attrs[k].name);}',
    '    }',
    '    if(el.tagName==="A"){',
    '      var href=(el.getAttribute("href")||"").trim();',
    '      if(!/^(?:https?:|mailto:|#)/i.test(href)){',
    '        el.removeAttribute("href");',
    '      }else{',
    '        el.setAttribute("rel","noopener noreferrer");',
    '        if(href.charAt(0)!=="#"){el.setAttribute("target","_blank");}',
    '      }',
    '    }',
    '  }',
    '}',
    'window.addEventListener("message",function(ev){',
    '  var d=ev.data;',
    '  if(!d||d.type!=="docx-render"||d.token!==TOKEN||rendered)return;',
    '  rendered=true;',
    '  try{',
    '    var blob=new Blob([d.buffer],{type:"application/vnd.openxmlformats-officedocument.wordprocessingml.document"});',
    '    window.docx.renderAsync(blob,host,host,{useBase64URL:true}).then(function(){',
    '      hardenDom(host);',
    '      var h=Math.max(document.documentElement.scrollHeight||0,document.body.scrollHeight||0,host?host.scrollHeight:0);',
    '      window.parent.postMessage({type:"docx-ready",token:TOKEN,height:h},"*");',
    '      if(typeof ResizeObserver!=="undefined"&&host){',
    '        var ro=new ResizeObserver(function(){reportHeight();});',
    '        ro.observe(host);',
    '      }',
    '      setTimeout(reportHeight,180);',
    '    },function(err){',
    '      window.parent.postMessage({type:"docx-error",token:TOKEN,message:(err&&err.message)?String(err.message):"Word 文档解析失败"},"*");',
    '    });',
    '  }catch(err){',
    '    window.parent.postMessage({type:"docx-error",token:TOKEN,message:(err&&err.message)?String(err.message):"Word 文档解析失败"},"*");',
    '  }',
    '});',
    'window.parent.postMessage({type:"docx-boot",token:TOKEN},"*");',
    '})();',
    '</script></body></html>',
  ].join('');
}

const XLSX_WORKER_TIMEOUT_MS = 10_000;
const XLSX_MAX_SHEETS = 50;

const XLSX_WORKER_SOURCE = `
self.onmessage = function (ev) {
  try {
    importScripts(ev.data.xlsxUrl);
    var wb = self.XLSX.read(new Uint8Array(ev.data.buffer), { type: 'array' });
    var names = Array.isArray(wb.SheetNames) ? wb.SheetNames.slice(0, ${XLSX_MAX_SHEETS}) : [];
    var htmlBySheet = Object.create(null);
    for (var i = 0; i < names.length; i++) {
      var name = names[i];
      var sheet = wb.Sheets && wb.Sheets[name];
      if (sheet) {
        htmlBySheet[name] = self.XLSX.utils.sheet_to_html(sheet);
      }
    }
    self.postMessage({ ok: true, sheetNames: names, htmlBySheet: htmlBySheet });
  } catch (err) {
    self.postMessage({
      ok: false,
      error: err && err.message ? String(err.message) : '表格解析失败'
    });
  }
};
`;

interface ParsedXlsxResult {
  sheetNames: string[];
  htmlBySheet: Record<string, string>;
}

async function parseXlsxInWorkerOrFallback(
  buf: ArrayBuffer,
  xlsxUrl: string,
  signal: AbortSignal
): Promise<ParsedXlsxResult> {
  if (signal.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }
  const absXlsxUrl = new URL(xlsxUrl, window.location.href).href;

  if (typeof Worker !== 'undefined' && typeof Blob !== 'undefined' && typeof URL !== 'undefined') {
    let workerUrl = '';
    let worker: Worker | null = null;
    try {
      workerUrl = URL.createObjectURL(
        new Blob([XLSX_WORKER_SOURCE], { type: 'application/javascript' })
      );
      worker = new Worker(workerUrl);
    } catch {
      if (workerUrl) URL.revokeObjectURL(workerUrl);
      worker = null;
    }

    if (worker) {
      const w = worker;
      const wUrl = workerUrl;
      const workerResult = await new Promise<{ fallback?: boolean; result?: ParsedXlsxResult; error?: Error }>(
        (resolve) => {
          let settled = false;
          let gotMessage = false;
          const finish = (outcome: { fallback?: boolean; result?: ParsedXlsxResult; error?: Error }) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timer);
            signal.removeEventListener('abort', onAbort);
            try {
              w.terminate();
            } catch {
              // ignore
            }
            URL.revokeObjectURL(wUrl);
            resolve(outcome);
          };
          const onAbort = () => finish({ error: new DOMException('Aborted', 'AbortError') });
          const timer = window.setTimeout(() => {
            finish({ error: new Error('表格解析超时（可能文件过大或格式异常），请点击右上角下载查看') });
          }, XLSX_WORKER_TIMEOUT_MS);

          signal.addEventListener('abort', onAbort, { once: true });
          w.onmessage = (ev: MessageEvent<{ ok?: boolean; sheetNames?: string[]; htmlBySheet?: Record<string, string>; error?: string }>) => {
            gotMessage = true;
            const d = ev.data || {};
            if (d.ok && Array.isArray(d.sheetNames) && d.htmlBySheet) {
              finish({ result: { sheetNames: d.sheetNames, htmlBySheet: d.htmlBySheet } });
            } else {
              finish({ error: new Error(d.error || '表格解析失败') });
            }
          };
          w.onerror = () => {
            if (!gotMessage) {
              // Worker startup / importScripts blocked -> fall back cleanly
              finish({ fallback: true });
            } else {
              finish({ error: new Error('表格解析失败') });
            }
          };
          w.postMessage({ xlsxUrl: absXlsxUrl, buffer: buf });
        }
      );

      if (workerResult.result) return workerResult.result;
      if (workerResult.error) throw workerResult.error;
      // else fallback === true -> fall through to main-thread fallback
    }
  }

  if (signal.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }
  await loadScriptOnce(xlsxUrl);
  if (signal.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }
  const XLSX = (
    window as unknown as {
      XLSX: {
        read: (d: ArrayBuffer, o: { type: string }) => { SheetNames: string[]; Sheets: Record<string, unknown> };
        utils: { sheet_to_html: (s: unknown) => string };
      };
    }
  ).XLSX;
  const wb = XLSX.read(buf, { type: 'array' });
  const names = (wb.SheetNames || []).slice(0, XLSX_MAX_SHEETS);
  const htmlBySheet: Record<string, string> = Object.create(null);
  for (const name of names) {
    const sh = wb.Sheets?.[name];
    if (sh) {
      htmlBySheet[name] = XLSX.utils.sheet_to_html(sh);
    }
  }
  return { sheetNames: names, htmlBySheet };
}

function loadCssOnce(href: string): void {
  if (loadedStyles.has(href)) return;
  loadedStyles.add(href);
  const ln = document.createElement('link');
  ln.rel = 'stylesheet';
  ln.href = href;
  ln.onerror = () => {
    ln.remove();
    loadedStyles.delete(href);
  };
  document.head.appendChild(ln);
}

const IMAGE_EXT = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.ico', '.avif']);
const VIDEO_EXT = new Set(['.mp4', '.webm', '.mov', '.m4v']);
const AUDIO_EXT = new Set(['.mp3', '.wav', '.ogg', '.flac', '.aac', '.m4a', '.opus']);
const TEXT_EXT = new Set([
  '.txt', '.md', '.markdown', '.json', '.jsonl', '.yaml', '.yml', '.toml', '.xml',
  '.html', '.htm', '.css', '.scss', '.less', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx',
  '.py', '.pyw', '.java', '.c', '.cpp', '.cc', '.h', '.hpp', '.cs', '.go', '.rs', '.rb',
  '.php', '.sh', '.bash', '.zsh', '.ps1', '.bat', '.cmd', '.sql', '.r',
  '.kt', '.kts', '.swift', '.dart', '.lua', '.vue', '.svelte', '.ipynb', '.tex',
  '.log', '.ini', '.cfg', '.conf', '.csv', '.tsv', '.diff', '.patch',
]);
const TEXT_NAMES = new Set([
  'license', 'licence', 'readme', 'makefile', 'dockerfile', 'containerfile',
  'procfile', 'gemfile', 'rakefile', 'changelog', 'authors', 'notice',
  '.gitignore', '.gitattributes', '.dockerignore', '.editorconfig', '.npmrc',
  '.prettierrc', '.eslintrc',
]);
const EXT_TO_LANG: Record<string, string> = {
  '.ts': 'typescript', '.tsx': 'typescript', '.js': 'javascript', '.jsx': 'javascript',
  '.mjs': 'javascript', '.cjs': 'javascript', '.py': 'python', '.pyw': 'python',
  '.json': 'json', '.jsonl': 'json', '.ipynb': 'json', '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'ini',
  '.ini': 'ini', '.cfg': 'ini', '.conf': 'ini', '.xml': 'xml', '.html': 'xml', '.htm': 'xml',
  '.vue': 'xml', '.svelte': 'xml', '.css': 'css', '.scss': 'scss', '.less': 'less',
  '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash', '.ps1': 'powershell',
  '.bat': 'dos', '.cmd': 'dos', '.sql': 'sql', '.r': 'r', '.go': 'go', '.rs': 'rust',
  '.java': 'java', '.kt': 'kotlin', '.kts': 'kotlin', '.swift': 'swift', '.dart': 'dart', '.lua': 'lua',
  '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.cc': 'cpp', '.hpp': 'cpp',
  '.cs': 'csharp', '.rb': 'ruby', '.php': 'php', '.tex': 'latex', '.diff': 'diff', '.patch': 'diff',
};
const MAX_HIGHLIGHT_CHARS = 50_000;
const MAX_PREVIEW_CHARS = 200_000;
const PLAIN_NO_AUTO_HL = new Set(['.log', '.txt', '.csv', '.tsv']);
const PLAIN_NO_AUTO_HL_NAMES = new Set([
  'license', 'licence', 'readme', 'changelog', 'authors', 'notice',
  '.gitignore', '.gitattributes', '.dockerignore', '.editorconfig',
]);
const NAME_TO_LANG: Record<string, string> = {
  makefile: 'makefile',
  dockerfile: 'dockerfile',
  containerfile: 'dockerfile',
  gemfile: 'ruby',
  rakefile: 'ruby',
};
const OFFICE_EXT = new Set(['.pdf', '.docx', '.xlsx', '.xls', '.xlsm']);

function extractFileExt(name: string, explicitExt?: string): string {
  if (explicitExt) return explicitExt.toLowerCase();
  const dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot).toLowerCase() : '';
}

function isTextPreviewTarget(name: string, ext: string): boolean {
  return TEXT_EXT.has(ext) || TEXT_NAMES.has(name.toLowerCase());
}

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
  sessionId,
  cwd,
  changes,
  changesLoading,
  previewTarget,
  isRunning = false,
  onTabChange,
  onClose,
  onRefreshChanges,
  onSelectPreview,
  onCheckpointRestored,
}: WorkspaceDrawerProps) {
  const [expandedDiffs, setExpandedDiffs] = useState<Record<string, boolean>>({});
  const [checkpoints, setCheckpoints] = useState<CheckpointRecord[]>([]);
  const [checkpointsLoading, setCheckpointsLoading] = useState(false);
  const [checkpointsError, setCheckpointsError] = useState('');
  const [cpDiffs, setCpDiffs] = useState<Record<number, RewindPreview>>({});
  const [cpDiffLoading, setCpDiffLoading] = useState<number | null>(null);
  const [cpConfirmTurn, setCpConfirmTurn] = useState<number | null>(null);
  const [cpRestoringTurn, setCpRestoringTurn] = useState<number | null>(null);
  const cpSeqRef = useRef(0);
  const [treePath, setTreePath] = useState('');
  const [treeParent, setTreeParent] = useState('');
  const [treeEntries, setTreeEntries] = useState<FileTreeEntry[]>([]);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState('');
  const [fileQuery, setFileQuery] = useState('');
  const [searchResults, setSearchResults] = useState<FileTreeEntry[] | null>(null);

  const [previewHtml, setPreviewHtml] = useState('');
  const [previewText, setPreviewText] = useState('');
  const [previewEmpty, setPreviewEmpty] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewTruncated, setPreviewTruncated] = useState(false);
  const [previewHlSkipped, setPreviewHlSkipped] = useState(false);
  const [pdfTruncatedTotal, setPdfTruncatedTotal] = useState(0);
  const [highlightedPreviewHtml, setHighlightedPreviewHtml] = useState<string | null>(null);
  const [xlsxSheets, setXlsxSheets] = useState<string[]>([]);
  const [xlsxActive, setXlsxActive] = useState('');
  const [codeWrap, setCodeWrap] = useState(false);
  const [previewRefreshTick, setPreviewRefreshTick] = useState(0);
  const officeHostRef = useRef<HTMLDivElement | null>(null);
  const mdPreviewRef = useRef<HTMLDivElement | null>(null);
  const xlsxSheetsHtmlRef = useRef<Record<string, string>>({});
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
    setPreviewEmpty(false);
    setPreviewError('');
    setPreviewTruncated(false);
    setPreviewHlSkipped(false);
    setPdfTruncatedTotal(0);
    setHighlightedPreviewHtml(null);
    setXlsxSheets([]);
    setXlsxActive('');
    xlsxSheetsHtmlRef.current = {};
    setCheckpoints([]);
    setCheckpointsError('');
    setCpDiffs({});
    setCpConfirmTurn(null);
  }, [agentId]);

  const loadCheckpoints = useCallback(async () => {
    if (!sessionId) {
      setCheckpoints([]);
      setCheckpointsLoading(false);
      return;
    }
    const seq = ++cpSeqRef.current;
    setCheckpointsLoading(true);
    setCheckpointsError('');
    try {
      const res = await api.listCheckpoints(agentId, sessionId);
      if (seq !== cpSeqRef.current) return;
      setCheckpoints(res.checkpoints || []);
    } catch (err) {
      if (seq !== cpSeqRef.current) return;
      if (err instanceof UnauthorizedError) return;
      setCheckpointsError(err instanceof Error ? err.message : '加载快照失败');
    } finally {
      if (seq === cpSeqRef.current) setCheckpointsLoading(false);
    }
  }, [agentId, sessionId]);

  useEffect(() => {
    setCheckpoints([]);
    setCpDiffs({});
    setCpConfirmTurn(null);
    setCheckpointsError('');
  }, [agentId, sessionId]);

  useEffect(() => {
    if (!open || !sessionId) return;
    if (tab === 'checkpoints' || tab === 'changes') {
      void loadCheckpoints();
    }
  }, [open, tab, sessionId, loadCheckpoints, changes]);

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
        if (err instanceof UnauthorizedError) return;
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
      } catch (err) {
        if (seq !== searchSeqRef.current) return;
        if (err instanceof UnauthorizedError) return;
        setSearchResults([]);
      }
    }, 220);
    return () => window.clearTimeout(timer);
  }, [fileQuery, open, tab, agentId, treePath, cwd]);

  // Preview rendering effect
  useEffect(() => {
    if (!open || tab !== 'preview') {
      loadedPreviewKeyRef.current = '';
      return;
    }
    if (!previewTarget) return;
    let cancelled = false;
    let pdfDoc: { destroy?: () => void } | null = null;
    const ac = new AbortController();
    const cleanupFns: Array<() => void> = [];
    const ext = extractFileExt(previewTarget.name, previewTarget.ext);
    const isText = isTextPreviewTarget(previewTarget.name, ext);
    const previewKey = `${agentId}::${previewTarget.path}::${previewRefreshTick}`;
    const canCache =
      isText || IMAGE_EXT.has(ext) || VIDEO_EXT.has(ext) || AUDIO_EXT.has(ext);
    if (canCache && loadedPreviewKeyRef.current === previewKey) {
      return;
    }
    const baseUrl = buildFileUrl(previewTarget.path, agentId, false);
    const url = previewRefreshTick > 0 ? `${baseUrl}&_r=${previewRefreshTick}` : baseUrl;

    setPreviewHtml('');
    setPreviewText('');
    setPreviewEmpty(false);
    setPreviewError('');
    setPreviewTruncated(false);
    setPreviewHlSkipped(false);
    setPdfTruncatedTotal(0);
    setHighlightedPreviewHtml(null);
    setXlsxSheets([]);
    setXlsxActive('');
    xlsxSheetsHtmlRef.current = {};
    if (officeHostRef.current) officeHostRef.current.innerHTML = '';

    if (IMAGE_EXT.has(ext) || VIDEO_EXT.has(ext) || AUDIO_EXT.has(ext)) {
      loadedPreviewKeyRef.current = previewKey;
      setPreviewLoading(false);
      return;
    }

    const run = async () => {
      setPreviewLoading(true);
      try {
        if (isText) {
          const resp = await fetchAuthorized(url, { cache: 'no-cache', signal: ac.signal });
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
          if (!txt) {
            setPreviewEmpty(true);
          } else if (ext === '.md' || ext === '.markdown') {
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
          loadCssOnce(apiUrl('/vendor/pdf_viewer.min.css'));
          await loadScriptOnce(apiUrl('/vendor/pdf.min.js'));
          if (cancelled || !officeHostRef.current) return;
          const pdfjsLib = (window as unknown as { pdfjsLib: PdfJsLibLike }).pdfjsLib;
          pdfjsLib.GlobalWorkerOptions.workerSrc = apiUrl('/vendor/pdf.worker.min.js');
          let doc: PdfDocLike;
          try {
            doc = await pdfjsLib.getDocument({ url, isEvalSupported: false }).promise;
          } catch (pdfErr) {
            if ((pdfErr as { status?: number } | null)?.status === 401) {
              notifyUnauthorized();
              throw new UnauthorizedError();
            }
            throw pdfErr;
          }
          if (cancelled || !officeHostRef.current) {
            try { doc.destroy?.(); } catch { /* ignore */ }
            return;
          }
          pdfDoc = doc;
          const host = officeHostRef.current;
          host.innerHTML = '';
          const maxPages = Math.min(doc.numPages, 15);
          if (doc.numPages > maxPages) {
            setPdfTruncatedTotal(doc.numPages);
          }
          for (let p = 1; p <= maxPages; p++) {
            if (cancelled) break;
            const page = await doc.getPage(p);
            if (cancelled) break;
            const vp = page.getViewport({ scale: 1.35 });
            const canvas = document.createElement('canvas');
            canvas.width = vp.width;
            canvas.height = vp.height;
            canvas.style.width = '100%';
            canvas.style.height = 'auto';
            canvas.style.marginBottom = '10px';
            const ctx = canvas.getContext('2d');
            if (ctx) await page.render({ canvasContext: ctx, viewport: vp }).promise;
            if (cancelled) break;
            host.appendChild(canvas);
          }
          return;
        }

        if (ext === '.docx') {
          const [jszipSrc, docxSrc, resp] = await Promise.all([
            fetchScriptTextOnce(apiUrl('/vendor/jszip.min.js')),
            fetchScriptTextOnce(apiUrl('/vendor/docx-preview.min.js')),
            fetchAuthorized(url, { cache: 'no-cache', signal: ac.signal }),
          ]);
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const buf = await resp.arrayBuffer();
          if (cancelled || !officeHostRef.current) return;

          const host = officeHostRef.current;
          host.innerHTML = '';
          const nonce = makeRandomToken();
          const token = makeRandomToken();
          const iframe = document.createElement('iframe');
          iframe.setAttribute('sandbox', 'allow-scripts');
          iframe.setAttribute('referrerpolicy', 'no-referrer');
          iframe.title = previewTarget.name;
          iframe.style.width = '100%';
          iframe.style.height = '520px';
          iframe.style.border = '0';
          iframe.style.display = 'block';
          iframe.style.borderRadius = '6px';
          iframe.style.background = '#ffffff';

          await new Promise<void>((resolve, reject) => {
            let settled = false;
            let sentBuffer = false;
            const timer = window.setTimeout(() => {
              if (!settled) {
                settled = true;
                reject(new Error('Word 文档预览超时，可点击右上角下载查看'));
              }
            }, 15_000);

            const onMessage = (ev: MessageEvent<{ type?: string; token?: string; height?: number; message?: string }>) => {
              if (ev.source !== iframe.contentWindow) return;
              const d = ev.data;
              if (!d || d.token !== token) return;
              if (d.type === 'docx-boot' && !sentBuffer) {
                sentBuffer = true;
                iframe.contentWindow?.postMessage({ type: 'docx-render', token, buffer: buf }, '*', [buf]);
              } else if (d.type === 'docx-ready') {
                if (typeof d.height === 'number' && Number.isFinite(d.height) && d.height > 0) {
                  iframe.style.height = `${Math.min(Math.max(Math.ceil(d.height) + 12, 280), 4000)}px`;
                }
                if (!settled) {
                  settled = true;
                  window.clearTimeout(timer);
                  resolve();
                }
              } else if (d.type === 'docx-height') {
                if (typeof d.height === 'number' && Number.isFinite(d.height) && d.height > 0) {
                  iframe.style.height = `${Math.min(Math.max(Math.ceil(d.height) + 12, 280), 4000)}px`;
                }
              } else if (d.type === 'docx-error') {
                if (!settled) {
                  settled = true;
                  window.clearTimeout(timer);
                  reject(new Error(d.message || 'Word 文档预览失败'));
                }
              }
            };

            window.addEventListener('message', onMessage);
            cleanupFns.push(() => {
              window.clearTimeout(timer);
              window.removeEventListener('message', onMessage);
              if (!settled) {
                settled = true;
                resolve();
              }
            });

            iframe.srcdoc = buildDocxSandboxHtml(nonce, token, jszipSrc, docxSrc);
            host.appendChild(iframe);
          });
          return;
        }

        if (ext === '.xlsx' || ext === '.xls' || ext === '.xlsm') {
          const resp = await fetchAuthorized(url, { cache: 'no-cache', signal: ac.signal });
          if (!resp.ok) throw new Error(`读取失败 (${resp.status})`);
          const buf = await resp.arrayBuffer();
          if (cancelled || !officeHostRef.current) return;
          const parsed = await parseXlsxInWorkerOrFallback(
            buf,
            apiUrl('/vendor/xlsx.full.min.js'),
            ac.signal
          );
          if (cancelled || !officeHostRef.current) return;
          const sanitizedMap: Record<string, string> = Object.create(null);
          for (const name of parsed.sheetNames) {
            const rawHtml = parsed.htmlBySheet[name];
            if (rawHtml) {
              sanitizedMap[name] = DOMPurify.sanitize(rawHtml, {
                USE_PROFILES: { html: true },
              });
            }
          }
          xlsxSheetsHtmlRef.current = sanitizedMap;
          const names = parsed.sheetNames;
          setXlsxSheets(names);
          const first = names[0];
          if (first) {
            setXlsxActive(first);
            officeHostRef.current.innerHTML = sanitizedMap[first] || '';
          }
          return;
        }

        setPreviewError('该文件格式暂不支持内置预览，可点击右上角下载。');
      } catch (err) {
        if (cancelled || ac.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
          return;
        }
        if (err instanceof UnauthorizedError) {
          return;
        }
        loadedPreviewKeyRef.current = '';
        setPreviewError(err instanceof Error ? err.message : '预览失败');
      } finally {
        if (!cancelled) setPreviewLoading(false);
      }
    };

    void run();
    return () => {
      cancelled = true;
      ac.abort();
      for (const fn of cleanupFns) {
        try {
          fn();
        } catch {
          // ignore cleanup errors
        }
      }
      try {
        pdfDoc?.destroy?.();
      } catch {
        // ignore pdf cleanup errors
      }
    };
  }, [open, tab, previewTarget, agentId, previewRefreshTick]);

  useEffect(() => {
    if (!open || tab !== 'preview' || !previewHtml) return;
    enhanceCodeBlocks(mdPreviewRef.current);
  }, [open, tab, previewHtml]);

  const previewExt = previewTarget
    ? extractFileExt(previewTarget.name, previewTarget.ext)
    : '';
  const previewBaseName = previewTarget ? previewTarget.name.toLowerCase() : '';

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
      const lang = EXT_TO_LANG[previewExt] || NAME_TO_LANG[previewBaseName];
      try {
        if (lang && hljs.getLanguage(lang)) {
          setHighlightedPreviewHtml(hljs.highlight(previewText, { language: lang }).value);
        } else if (PLAIN_NO_AUTO_HL.has(previewExt) || PLAIN_NO_AUTO_HL_NAMES.has(previewBaseName)) {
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
  }, [previewText, previewExt, previewBaseName]);

  const renderXlsxSheet = (name: string) => {
    const html = xlsxSheetsHtmlRef.current[name];
    if (html === undefined || !officeHostRef.current) return;
    officeHostRef.current.innerHTML = html;
    setXlsxActive(name);
  };

  if (!open) return null;

  const isCodePreview = Boolean(previewText && !previewLoading && !previewError && !previewHtml);
  const isOfficePreview = Boolean(previewTarget && !previewError && OFFICE_EXT.has(previewExt));
  const basePreviewUrl = previewTarget ? buildFileUrl(previewTarget.path, agentId, false) : '';
  const previewUrl =
    basePreviewUrl && previewRefreshTick > 0
      ? `${basePreviewUrl}&_r=${previewRefreshTick}`
      : basePreviewUrl;

  const listToRender = searchResults !== null ? searchResults : treeEntries;

  return (
    <>
      <div className="drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside className="workspace-drawer" aria-label="工作区面板">
      <div className="drawer-head">
        <div className="drawer-tabs" role="tablist" aria-label="工作区面板标签">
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
            aria-selected={tab === 'checkpoints'}
            className={`drawer-tab${tab === 'checkpoints' ? ' active' : ''}`}
            onClick={() => onTabChange('checkpoints')}
          >
            <span>快照</span>
            {checkpoints.length > 0 ? (
              <span className="tabular count-text">{checkpoints.length}</span>
            ) : null}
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
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                {searchResults !== null ? '未找到匹配文件' : '目录为空'}
              </div>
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

        {tab === 'checkpoints' ? (
          <div>
            <div className="diff-summary-bar">
              <div style={{ display: 'flex', alignItems: 'center', gap: 7, minWidth: 0 }}>
                <History size={14} />
                <span>文件检查点（仅还原文件，保留对话）</span>
              </div>
              <button
                type="button"
                className="icon-btn"
                title="刷新快照列表"
                aria-label="刷新快照列表"
                onClick={() => void loadCheckpoints()}
              >
                <RefreshCw size={14} />
              </button>
            </div>

            {!sessionId ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                请先打开一个会话查看文件快照。
              </div>
            ) : checkpointsLoading && checkpoints.length === 0 ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>
                正在加载快照记录...
              </div>
            ) : checkpointsError ? (
              <div style={{ color: 'var(--danger)', fontSize: 'var(--text-sm)' }}>
                {checkpointsError}
              </div>
            ) : checkpoints.length === 0 ? (
              <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)', lineHeight: 1.5 }}>
                发送任务后将自动为工作区建立零污染文件快照，可随时将代码恢复至任意轮次前并保留对话历史。
              </div>
            ) : (
              <div className="cp-list">
                {checkpoints.map((cp) => {
                  const diffPreview = cpDiffs[cp.turn_index];
                  const isDiffBusy = cpDiffLoading === cp.turn_index;
                  const isConfirming = cpConfirmTurn === cp.turn_index;
                  const isRestoring = cpRestoringTurn === cp.turn_index;
                  return (
                    <div key={cp.turn_index} className="cp-card">
                      <div className="cp-card-head">
                        <span className="cp-turn-badge tabular">第 {cp.turn_index + 1} 轮前</span>
                        <span className="cp-time">
                          {cp.captured_at ? formatRelativeTime(cp.captured_at) : ''}
                        </span>
                      </div>
                      <div className="cp-card-prompt" title={cp.prompt || ''}>
                        {cp.prompt || '（未记录指令摘要）'}
                      </div>
                      {!cp.has_tree && cp.reason ? (
                        <div className="cp-card-note">{cp.reason}</div>
                      ) : null}
                      {diffPreview ? (
                        <div className="cp-diff-box">
                          {diffPreview.has_checkpoint ? (
                            diffPreview.files && diffPreview.files.length > 0 ? (
                              diffPreview.files.map((f) => (
                                <div key={`${f.action}:${f.path}`} className="cp-diff-row mono">
                                  <span className="cp-diff-act">
                                    {f.action === 'delete'
                                      ? '删'
                                      : f.action === 'restore'
                                        ? '增'
                                        : '改'}
                                  </span>
                                  <span className="tree-name">{f.path}</span>
                                </div>
                              ))
                            ) : (
                              <div className="cp-card-note">
                                {diffPreview.reason || '当前文件与该快照一致'}
                              </div>
                            )
                          ) : (
                            <div className="cp-card-note">
                              {diffPreview.reason || '暂无可用差异'}
                            </div>
                          )}
                        </div>
                      ) : null}
                      {cp.has_tree ? (
                        <div className="cp-card-actions">
                          <button
                            type="button"
                            className="header-pill-btn"
                            disabled={isDiffBusy || cpRestoringTurn !== null}
                            onClick={async () => {
                              if (diffPreview) {
                                setCpDiffs((prev) => {
                                  const next = { ...prev };
                                  delete next[cp.turn_index];
                                  return next;
                                });
                                return;
                              }
                              setCpDiffLoading(cp.turn_index);
                              setCheckpointsError('');
                              try {
                                const prevRes = await api.getRewindPreview(
                                  agentId,
                                  sessionId,
                                  cp.turn_index
                                );
                                setCpDiffs((prev) => ({ ...prev, [cp.turn_index]: prevRes }));
                              } catch (err) {
                                if (err instanceof UnauthorizedError) return;
                                setCheckpointsError(
                                  err instanceof Error ? err.message : '扫描快照差异失败'
                                );
                              } finally {
                                setCpDiffLoading(null);
                              }
                            }}
                          >
                            {isDiffBusy ? '扫描中...' : diffPreview ? '收起差异' : '查看差异'}
                          </button>

                          {isConfirming ? (
                            <div className="cp-confirm-row">
                              <button
                                type="button"
                                className="header-pill-btn"
                                disabled={isRestoring}
                                onClick={() => setCpConfirmTurn(null)}
                              >
                                取消
                              </button>
                              <button
                                type="button"
                                className="btn-primary btn-sm btn-danger"
                                disabled={isRunning || isRestoring}
                                onClick={async () => {
                                  setCpRestoringTurn(cp.turn_index);
                                  setCheckpointsError('');
                                  try {
                                    const fres = await api.restoreCheckpoint(
                                      agentId,
                                      sessionId,
                                      cp.turn_index,
                                      false
                                    );
                                    setCpConfirmTurn(null);
                                    setCpDiffs({});
                                    onRefreshChanges();
                                    void loadCheckpoints();
                                    onCheckpointRestored?.(fres);
                                  } catch (err) {
                                    if (err instanceof UnauthorizedError) return;
                                    setCheckpointsError(
                                      err instanceof Error ? err.message : '还原文件失败'
                                    );
                                  } finally {
                                    setCpRestoringTurn(null);
                                  }
                                }}
                              >
                                {isRestoring ? '还原中...' : '确认还原'}
                              </button>
                            </div>
                          ) : (
                            <button
                              type="button"
                              className="header-pill-btn"
                              disabled={isRunning || cpRestoringTurn !== null}
                              title={isRunning ? '任务运行中，请先停止后再还原文件' : '仅还原工作区文件'}
                              onClick={() => setCpConfirmTurn(cp.turn_index)}
                            >
                              <RotateCcw size={13} />
                              <span>还原文件</span>
                            </button>
                          )}
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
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
                    <button
                      type="button"
                      className="icon-btn"
                      title="刷新预览"
                      aria-label="刷新预览"
                      onClick={() => {
                        loadedPreviewKeyRef.current = '';
                        setPreviewRefreshTick((n) => n + 1);
                      }}
                    >
                      <RefreshCw size={14} />
                    </button>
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
                ) : pdfTruncatedTotal > 0 ? (
                  <div className="preview-truncate-note">
                    PDF 共 {pdfTruncatedTotal} 页，当前仅预览前 15 页，可点击右上角下载查看完整文档
                  </div>
                ) : null}

                <div className={`preview-frame${isCodePreview ? ' is-code' : ''}`}>
                  {previewLoading ? (
                    <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)', marginBottom: 8 }}>正在渲染预览...</div>
                  ) : null}
                  {previewError ? (
                    <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>{previewError}</div>
                  ) : IMAGE_EXT.has(previewExt) ? (
                    <img src={previewUrl} alt={previewTarget.name} />
                  ) : VIDEO_EXT.has(previewExt) ? (
                    <video src={previewUrl} controls />
                  ) : AUDIO_EXT.has(previewExt) ? (
                    <audio src={previewUrl} controls />
                  ) : previewEmpty ? (
                    <div style={{ color: 'var(--fg-muted)', fontSize: 'var(--text-sm)' }}>文件为空（0 字节）</div>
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
                  ) : null}
                  <div ref={officeHostRef} hidden={!isOfficePreview} />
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
