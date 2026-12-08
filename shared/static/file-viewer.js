/* Shared file-card extraction & multi-format high-quality viewer */
(function (global) {
  "use strict";

  const PV_BUILD = "20261208e";
  const _pvLoaded = {};
  const _fileBlobCache = new Map();
  const MAX_BLOB_CACHE = 20;

  function _apiBase() {
    const raw = typeof global.API_BASE === "string"
      ? global.API_BASE
      : location.pathname.replace(/\/(index\.html)?$/, "/");
    return raw.endsWith("/") ? raw : raw + "/";
  }

  function _esc(s) {
    if (typeof global.escapeHtml === "function") return global.escapeHtml(s);
    return String(s || "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );
  }

  function _safeEnc(p) {
    return encodeURIComponent(p || "").replace(/'/g, "%27");
  }

  function _sanitize(html) {
    if (typeof global.sanitizeHtml === "function") return global.sanitizeHtml(html);
    if (global.DOMPurify && typeof global.DOMPurify.sanitize === "function") {
      return global.DOMPurify.sanitize(html);
    }
    return _esc(String(html || "")).replace(/\n/g, "<br>");
  }

  function _renderMd(text) {
    if (typeof global.renderMarkdown === "function") return global.renderMarkdown(text);
    if (global.marked) return _sanitize(global.marked.parse(text || ""));
    return _esc(text || "").replace(/\n/g, "<br>");
  }

  function _copy(text) {
    if (typeof global.copyText === "function") return global.copyText(text);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
    }
    return Promise.resolve(false);
  }

  function _formatBytes(bytes) {
    if (!bytes && bytes !== 0) return "";
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / (1024 * 1024)).toFixed(2) + " MB";
  }

  function smartDecodeBytes(buf) {
    const u8 = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    if (u8.length >= 3 && u8[0] === 0xef && u8[1] === 0xbb && u8[2] === 0xbf) {
      return new TextDecoder("utf-8").decode(u8.subarray(3));
    }
    if (u8.length >= 2 && u8[0] === 0xff && u8[1] === 0xfe) {
      try { return new TextDecoder("utf-16le").decode(u8.subarray(2)); } catch (_) {}
    }
    if (u8.length >= 2 && u8[0] === 0xfe && u8[1] === 0xff) {
      try { return new TextDecoder("utf-16be").decode(u8.subarray(2)); } catch (_) {}
    }
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(u8);
    } catch (_) {
      try {
        return new TextDecoder("gb18030").decode(u8);
      } catch (__) {
        return new TextDecoder("utf-8", { fatal: false }).decode(u8);
      }
    }
  }

  function loadScriptOnce(src) {
    if (_pvLoaded[src]) return _pvLoaded[src];
    _pvLoaded[src] = new Promise((res, rej) => {
      const base = _apiBase().replace(/\/$/, "");
      const url = base + "/" + src.replace(/^\//, "") + (src.includes("?") ? "&" : "?") + "v=" + PV_BUILD;
      const s = document.createElement("script");
      let done = false;
      const timer = setTimeout(() => {
        if (done) return;
        done = true;
        delete _pvLoaded[src];
        s.remove();
        rej(new Error("预览组件加载超时，请点击右上角下载或用其他应用打开"));
      }, 30000);
      s.src = url;
      s.onload = () => {
        if (!done) { done = true; clearTimeout(timer); res(); }
      };
      s.onerror = () => {
        if (!done) {
          done = true;
          clearTimeout(timer);
          delete _pvLoaded[src];
          s.remove();
          rej(new Error("预览组件加载失败，请点击右上角下载查看"));
        }
      };
      document.head.appendChild(s);
    });
    return _pvLoaded[src];
  }

  function loadCssOnce(id, src) {
    const base = _apiBase().replace(/\/$/, "");
    const url = base + "/" + src.replace(/^\//, "") + "?v=" + PV_BUILD;
    let link = document.getElementById(id);
    if (!link) {
      link = document.createElement("link");
      link.id = id;
      link.rel = "stylesheet";
      document.head.appendChild(link);
    }
    if (link.getAttribute("data-src") !== url) {
      link.setAttribute("data-src", url);
      link.href = url;
    }
  }

  function syncHljsTheme() {
    const isLight = document.documentElement.dataset.theme === "light";
    loadCssOnce(
      "pvHljsThemeCss",
      isLight ? "static/hljs-github.min.css" : "static/hljs-github-dark.min.css"
    );
  }

  // ---------- 文件图标与扩展名 ----------
  const IMG_EXTS = new Set(["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "ico", "avif", "heic", "heif"]);
  const VIDEO_EXTS = new Set(["mp4", "webm", "mov", "m4v", "mkv", "avi"]);
  const AUDIO_EXTS = new Set(["mp3", "wav", "m4a", "flac", "ogg", "opus", "aac"]);
  const CODE_LANG_MAP = {
    py: "python", pyw: "python",
    js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "javascript",
    ts: "typescript", tsx: "typescript",
    html: "xml", htm: "xml", xml: "xml", svg: "xml", vue: "xml", svelte: "xml",
    css: "css", scss: "scss", less: "less",
    json: "json", jsonl: "json", ipynb: "json",
    yaml: "yaml", yml: "yaml", toml: "ini", ini: "ini", conf: "ini", cfg: "ini",
    sh: "bash", bash: "bash", zsh: "bash",
    bat: "dos", cmd: "dos", ps1: "powershell",
    sql: "sql", java: "java", c: "c", cpp: "cpp", cc: "cpp", h: "c", hpp: "cpp",
    cs: "csharp", go: "go", rs: "rust", rb: "ruby", php: "php", r: "r",
    kt: "kotlin", swift: "swift", dart: "dart", lua: "lua",
    diff: "diff", patch: "diff",
  };

  const PV_ICONS = {
    close: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    download: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    share: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><polyline points="16 6 12 2 8 6"/><line x1="12" y1="2" x2="12" y2="15"/></svg>',
    extOpen: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>',
    prev: '<svg class="pvIco" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></svg>',
    next: '<svg class="pvIco" viewBox="0 0 24 24"><path d="m9 18 6-6-6-6"/></svg>',
    minus: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M5 12h14"/></svg>',
    plus: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    rotL: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>',
    rotR: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/></svg>',
    copy: '<svg class="pvIco" viewBox="0 0 24 24"><rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>',
    wrap: '<svg class="pvIco" viewBox="0 0 24 24"><line x1="3" y1="6" x2="21" y2="6"/><path d="M3 12h15a3 3 0 1 1 0 6h-4"/><polyline points="16 16 14 18 16 20"/><line x1="3" y1="18" x2="10" y2="18"/></svg>',
    code: '<svg class="pvIco" viewBox="0 0 24 24"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>',
    eye: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>',
    sparkle: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M12 3l1.9 5.3L19 10l-5.1 1.7L12 17l-1.9-5.3L5 10l5.1-1.7L12 3Z"/></svg>',
    folder: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg>',
    music: '<svg class="pvIco" style="width:36px;height:36px" viewBox="0 0 24 24"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>',
    arrowUR: '<svg class="pvIco" viewBox="0 0 24 24"><path d="M7 17 17 7"/><path d="M7 7h10v10"/></svg>',
  };

  function getFileMeta(name) {
    const ext = ((name || "").split(".").pop() || "").toLowerCase();
    if (ext === "pdf") return { label: "PDF", bg: "#dc2626" };
    if (["doc", "docx", "wps", "rtf", "odt"].includes(ext)) return { label: "DOC", bg: "#2563eb" };
    if (["xls", "xlsx", "csv", "tsv", "ods"].includes(ext)) return { label: "XLS", bg: "#16a34a" };
    if (["ppt", "pptx", "odp"].includes(ext)) return { label: "PPT", bg: "#ea580c" };
    if (["zip", "rar", "7z", "tar", "gz", "tgz"].includes(ext)) return { label: "ZIP", bg: "#d97706" };
    if (AUDIO_EXTS.has(ext)) return { label: "AUD", bg: "#db2777" };
    if (VIDEO_EXTS.has(ext)) return { label: "VID", bg: "#4f46e5" };
    if (IMG_EXTS.has(ext)) return { label: "IMG", bg: "#0891b2" };
    if (["md", "markdown"].includes(ext)) return { label: "MD", bg: "#0284c7" };
    if (CODE_LANG_MAP[ext]) return { label: ext.slice(0, 4).toUpperCase(), bg: "#7c3aed" };
    return { label: (ext || "FILE").slice(0, 4).toUpperCase(), bg: "#475569" };
  }

  function getFileBadgeHtml(name, small) {
    const meta = getFileMeta(name);
    const szCls = small ? " pvTypeBadgeSm" : "";
    return `<span class="mfcBadge${szCls}" style="background:${meta.bg}">${_esc(meta.label)}</span>`;
  }

  function getFileIcon(name) {
    return getFileMeta(name).label;
  }

  const LOCAL_IMG_RE = /\.(png|jpe?g|gif|webp|bmp|svg|ico|avif|heic|heif)$/i;
  const LOCAL_FILE_RE = /\.(png|jpe?g|gif|webp|bmp|svg|ico|avif|heic|heif|mp4|webm|mov|m4v|mkv|avi|mp3|wav|m4a|flac|ogg|opus|aac|pdf|docx?|xlsx?|pptx?|rtf|odt|ods|odp|txt|md|markdown|csv|tsv|zip|rar|7z|tar|gz|tgz|py|pyw|js|mjs|cjs|jsx|ts|tsx|vue|svelte|json|jsonl|ipynb|yaml|yml|css|scss|less|html?|xml|log|sh|bash|zsh|bat|cmd|ps1|sql|ini|conf|cfg|toml|java|c|cpp|cc|h|hpp|cs|go|rs|rb|php|r|kt|swift|dart|lua|diff|patch)$/i;
  const LOCAL_PATH_START = /^(?:[A-Za-z]:[\\/]|file:\/\/\/|\/[A-Za-z]\/|\\\\)/;
  const PATH_END_OK = /^[\s，。、,!！;；:：)）\]】」"'`>～~]/;

  function normLocalPath(p) {
    let s = (p || "").trim().replace(/^["']|["']$/g, "");
    if (!s) return "";
    if (/^media:/i.test(s)) s = s.replace(/^media:/i, "").trim();
    s = s.replace(/^file:\/\/\//i, "");
    try { s = decodeURIComponent(s); } catch (_) {}
    s = s.replace(/\\/g, "/");
    const m = s.match(/^\/([A-Za-z])\/(.*)$/);
    if (m) s = m[1].toUpperCase() + ":/" + m[2];
    return s;
  }

  function trimToFilePath(raw) {
    const s = (raw || "").trim();
    for (let strict = 0; strict < 2; strict++) {
      for (let i = 4; i <= s.length; i++) {
        const cand = s.slice(0, i);
        if (!LOCAL_FILE_RE.test(cand)) continue;
        if (i === s.length) return cand;
        const next = s[i];
        if (PATH_END_OK.test(next)) return cand;
        if (strict === 1 && next === ".") return cand;
      }
    }
    return "";
  }

  function extractLocalFiles(content) {
    let text = content || "";
    const codeBlocks = [];
    text = text.replace(/(^|\n)(```[\s\S]*?```|~~~[\s\S]*?~~~)/g, (m, lead, blk) => {
      const idx = codeBlocks.length;
      codeBlocks.push(blk);
      return `${lead}\u0000CB_${idx}\u0000`;
    });
    const imgs = [];
    const files = [];
    const addFile = (rawPath) => {
      const p = normLocalPath(rawPath);
      if (!p || !LOCAL_FILE_RE.test(p)) return;
      (LOCAL_IMG_RE.test(p) ? imgs : files).push(p);
    };

    // 1) MEDIA:<path>
    text = text.replace(/MEDIA:([^\r\n]+)/gi, (mm, raw) => {
      const p = trimToFilePath(raw);
      if (!p) return mm;
      addFile(p);
      return raw.slice(raw.indexOf(p) + p.length);
    });

    // 2) markdown 图片指向本地文件
    text = text.replace(/!\[[^\]]*\]\(\s*<?((?:MEDIA:|file:\/\/\/|[A-Za-z]:[\\/]|\/[A-Za-z]\/|\\\\)[^)\s>]*)>?\s*\)/gi, (mm, p) => {
      addFile(String(p).replace(/^MEDIA:/i, ""));
      return "";
    });

    // 3) markdown 链接 [名称](本地文件路径)（支持含空格或尖括号）
    text = text.replace(/\[([^\]]+)\]\(\s*(?:<((?:MEDIA:|file:\/\/\/|[A-Za-z]:[\\/]|\/[A-Za-z]\/|\\\\)[^>\r\n]+)>|((?:MEDIA:|file:\/\/\/|[A-Za-z]:[\\/]|\/[A-Za-z]\/|\\\\)[^)\s\r\n]+))\s*\)/gi, (mm, label, angled, plain) => {
      const target = normLocalPath(angled || plain || "");
      if (target && LOCAL_FILE_RE.test(target)) {
        addFile(target);
        return `**${label}**`;
      }
      return mm;
    });

    // 4) 独占一行的本地文件绝对路径（支持图片及各类文档）
    text = text.replace(/(^|\n)[ \t]*((?:[A-Za-z]:[\\/]|file:\/\/\/|\/[A-Za-z]\/|\\\\)[^\r\n]*?)[ \t]*(?=\n|$)/gm, (mm, lead, rawLine) => {
      const t = (rawLine || "").trim().replace(/^`|`$/g, "");
      if (!t || !LOCAL_PATH_START.test(t)) return mm;
      const p = trimToFilePath(t) || (LOCAL_FILE_RE.test(normLocalPath(t)) ? t : "");
      if (!p) return mm;
      addFile(p);
      if (LOCAL_IMG_RE.test(normLocalPath(p))) return lead;
      const fname = normLocalPath(p).split("/").pop();
      return lead + (fname ? `\`${fname}\`` : "");
    });

    // 5) 行内反引号包裹的本地文件路径：`C:\...\xxx.pdf` 或 `/c/Users/.../xxx.docx`
    text = text.replace(/`((?:file:\/\/\/|[A-Za-z]:[\\/]|\/[A-Za-z]\/)[^`\r\n]+?)`/gi, (mm, inner) => {
      const p = normLocalPath(inner);
      if (p && LOCAL_FILE_RE.test(p)) {
        addFile(p);
        const fname = p.split("/").pop();
        return fname ? `\`${fname}\`` : mm;
      }
      return mm;
    });

    // 6) 历史/系统附件标记
    text = text.replace(/\[Image attached at:\s*([^\]\r\n]+?\.(?:png|jpe?g|gif|webp|bmp|heic|heif))\s*\]/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/image_url:\s*([^\s~\]\r\n]+\.(?:png|jpe?g|gif|webp|bmp|heic|heif))/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/@image:([^\s\]\r\n]+\.(?:png|jpe?g|gif|webp|bmp|heic|heif))/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/@file:(?:`([^`\r\n]+)`|([^\s\r\n]+))/gi, (mm, a, b) => { addFile(a || b || ""); return ""; });
    text = text.replace(/请查看附加图片文件:\s*([^\r\n]+)/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/请阅读并处理附加文件:\s*([^\r\n]+)/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/\[用户附带了图片文件，请结合查看:\s*([^\]\r\n]+)\]/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/\[用户附带了文件，请先读取该路径分析:\s*([^\]\r\n]+)\]/gi, (mm, p) => { addFile(p); return ""; });
    text = text.replace(/^- 附件 `[^`]+`:\s*((?:file:\/\/\/|[A-Za-z]:[\\/]|\/[A-Za-z]\/)[^\r\n]+)$/gim, (mm, p) => { addFile(p); return ""; });

    text = text.replace(/\u0000CB_(\d+)\u0000/g, (_, i) => codeBlocks[Number(i)] || "");
    const uniqImgs = [...new Set(imgs)];
    const uniqFiles = [...new Set(files)].filter((p) => !LOCAL_IMG_RE.test(p));
    return {
      text: text.replace(/!\[[^\]]*\]\(\s*\)/g, "").replace(/\n{3,}/g, "\n\n").trim(),
      imgs: uniqImgs,
      files: uniqFiles,
    };
  }

  function mergeMessageFiles(m) {
    const imgs = [];
    const files = [];
    const seen = new Set();
    const pushPath = (raw) => {
      const p = normLocalPath(raw);
      if (!p) return;
      const key = p.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      if (LOCAL_IMG_RE.test(p)) imgs.push(p);
      else files.push(p);
    };

    if (Array.isArray(m && m.files)) {
      m.files.forEach(pushPath);
    }
    let text = (m && m.content) || "";
    if (text && (!m || m.role !== "tool")) {
      const local = extractLocalFiles(text);
      text = local.text;
      local.imgs.forEach(pushPath);
      local.files.forEach(pushPath);
    }
    return { text, imgs, files };
  }

  function buildFileUrl(path, extraParams) {
    const fname = path.split(/[\\/]/).pop() || "文件";
    let url = _apiBase() + "api/file/" + encodeURIComponent(fname) + "?path=" + encodeURIComponent(path);
    const sid = global.state && global.state.current;
    if (sid) url += "&session_id=" + encodeURIComponent(sid);
    if (extraParams) url += "&" + extraParams;
    return url;
  }

  function buildFileCardsHtml(imgs, files) {
    let extraImg = "";
    let extraFile = "";
    if (imgs && imgs.length) {
      extraImg = imgs
        .map(
          (p) =>
            `<div class="msgImgWrap"><img src="${buildFileUrl(p)}" class="msgImg" loading="lazy" alt="图片" onclick="previewFile('${_safeEnc(p)}')" onerror="this.closest('.msgImgWrap').style.display='none'"></div>`
        )
        .join("");
    }
    if (files && files.length) {
      extraFile = files
        .map((p) => {
          const fname = p.split(/[\\/]/).pop() || "附件文件";
          return `<div class="msgFileCard" data-path="${_safeEnc(p)}" data-name="${_esc(fname)}" onclick="previewFile('${_safeEnc(p)}')">
            ${getFileBadgeHtml(fname, false)}
            <div class="mfcInfo">
              <span class="mfcName">${_esc(fname)}</span>
              <span class="mfcHint">点击预览 · 长按分享或下载</span>
            </div>
            <span class="mfcArrow">${PV_ICONS.arrowUR}</span>
          </div>`;
        })
        .join("");
    }
    return { extraImg, extraFile };
  }

  function getMimeType(filename) {
    const ext = (filename || "").split(".").pop().toLowerCase();
    const map = {
      docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      doc: "application/msword",
      pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
      ppt: "application/vnd.ms-powerpoint",
      xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      xls: "application/vnd.ms-excel",
      pdf: "application/pdf",
      txt: "text/plain; charset=utf-8",
      md: "text/markdown; charset=utf-8",
      markdown: "text/markdown; charset=utf-8",
      csv: "text/csv; charset=utf-8",
      tsv: "text/tab-separated-values; charset=utf-8",
      zip: "application/zip",
      png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg",
      gif: "image/gif", webp: "image/webp", bmp: "image/bmp", svg: "image/svg+xml",
      ico: "image/x-icon", avif: "image/avif", heic: "image/heic", heif: "image/heif",
      mp3: "audio/mpeg", wav: "audio/wav", m4a: "audio/mp4", flac: "audio/flac", ogg: "audio/ogg",
      mp4: "video/mp4", webm: "video/webm", mov: "video/quicktime",
    };
    return map[ext] || "application/octet-stream";
  }

  async function getFileBlob(path) {
    if (_fileBlobCache.has(path)) {
      const hit = _fileBlobCache.get(path);
      _fileBlobCache.delete(path);
      _fileBlobCache.set(path, hit);
      return hit.file;
    }
    const fname = path.split(/[\\/]/).pop() || "文件";
    const url = buildFileUrl(path);
    const res = await fetch(url, { credentials: "same-origin" });
    if (!res.ok) throw new Error("文件读取失败 " + res.status);
    const blob = await res.blob();
    const mime = getMimeType(fname) || blob.type || "application/octet-stream";
    const file = new File([blob], fname, { type: mime, lastModified: Date.now() });
    while (_fileBlobCache.size >= MAX_BLOB_CACHE) {
      const oldestKey = _fileBlobCache.keys().next().value;
      const oldEntry = _fileBlobCache.get(oldestKey);
      _fileBlobCache.delete(oldestKey);
      if (oldEntry && oldEntry.objUrl) {
        try { URL.revokeObjectURL(oldEntry.objUrl); } catch (_) {}
      }
    }
    _fileBlobCache.set(path, { file, objUrl: null });
    return file;
  }

  async function shareFileDirectly(encPath) {
    const path = decodeURIComponent(encPath);
    const fname = path.split(/[\\/]/).pop() || "文件";
    const fileUrl = buildFileUrl(path);
    try {
      const file = await getFileBlob(path);
      if (navigator.share) {
        if (!navigator.canShare || navigator.canShare({ files: [file] })) {
          await navigator.share({ files: [file] });
          return;
        }
      }
      const a = document.createElement("a");
      a.href = fileUrl + "&download=1";
      a.download = fname;
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (err) {
      if (err && err.name !== "AbortError") {
        const a = document.createElement("a");
        a.href = fileUrl + "&download=1";
        a.download = fname;
        document.body.appendChild(a);
        a.click();
        a.remove();
      }
    }
  }

  // ---------- 预览浮层样式与 DOM ----------
  let _activeCleanup = null;
  let _keyHandler = null;

  function ensurePreviewOverlay() {
    let root = document.getElementById("pvOverlay");
    if (root) return root;
    const style = document.createElement("style");
    style.id = "pvViewerStyles";
    style.textContent = `
#pvOverlay{position:fixed; inset:0; z-index:1000; background:var(--bg, #0f1115); color:var(--fg, #e8eaf0); display:flex; flex-direction:column; will-change:transform}
#pvOverlay[hidden]{display:none}
.pvIco{width:15px; height:15px; display:inline-block; vertical-align:middle; flex-shrink:0; stroke:currentColor; fill:none; stroke-width:1.9; stroke-linecap:round; stroke-linejoin:round}
.pvTypeBadgeSm{width:30px; height:30px; border-radius:8px; font-size:9px; font-weight:700; display:inline-flex; align-items:center; justify-content:center; color:#fff; flex-shrink:0; letter-spacing:.02em}
#pvHead{display:flex; align-items:center; gap:8px; padding:max(9px, calc(env(safe-area-inset-top, 0px) - 7px)) 12px 9px; border-bottom:1px solid var(--line, #2a2f3a); background:var(--panel, #171a21); color:var(--fg, #e8eaf0); flex-shrink:0}
#pvTitleWrap{flex:1; min-width:0; display:flex; align-items:center; gap:8px}
#pvTitleIcon{display:inline-flex; align-items:center; justify-content:center; flex-shrink:0}
#pvTitleMeta{min-width:0; display:flex; flex-direction:column}
#pvTitle{font-size:14px; font-weight:650; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--fg, #e8eaf0); line-height:1.3}
#pvSub{font-size:11px; color:var(--muted, #98a0b0); overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
.pvHeadActions{display:inline-flex; align-items:center; gap:6px; flex-shrink:0}
#pvShare, #pvDownload, #pvClose, .pvBtn{height:32px; padding:0 10px; border-radius:9px; border:1px solid var(--line, #2a2f3a); background:var(--panel2, #1e222b); color:var(--fg, #e8eaf0); font-size:12.5px; font-weight:500; cursor:pointer; flex-shrink:0; display:inline-flex; align-items:center; justify-content:center; gap:5px; white-space:nowrap; transition:border-color .15s, background .15s, color .15s}
#pvShare:hover, #pvDownload:hover, #pvClose:hover, .pvBtn:hover{border-color:var(--accent, #5b8cff)}
.pvBtn.iconOnly{width:30px; padding:0}
.pvBtn.active{background:var(--accent, #5b8cff); color:#fff; border-color:var(--accent, #5b8cff)}
.pvBtn:disabled{opacity:.38; cursor:not-allowed}
#pvWps{height:32px; padding:0 12px; border-radius:9px; border:none; background:linear-gradient(135deg, var(--accent, #5b8cff), var(--accent2, #7c5bff)); color:#fff; font-size:12.5px; font-weight:600; cursor:pointer; flex-shrink:0; display:inline-flex; align-items:center; justify-content:center; gap:5px; white-space:nowrap; box-shadow:0 2px 10px var(--accent-ring, rgba(91,140,255,.25))}
#pvWps:hover{filter:brightness(1.06)}
#pvToolbar{display:none; align-items:center; gap:8px; padding:7px 12px; border-bottom:1px solid var(--line, #2a2f3a); background:var(--panel, #171a21); color:var(--fg, #e8eaf0); flex-wrap:nowrap; overflow-x:auto; scrollbar-width:none; -webkit-overflow-scrolling:touch; flex-shrink:0}
#pvToolbar::-webkit-scrollbar{display:none}
#pvToolbar.show{display:flex}
.pvTbGroup{display:inline-flex; align-items:center; gap:4px; flex-shrink:0; background:var(--bg, #0f1115); padding:3px; border-radius:10px; border:1px solid var(--line, #2a2f3a)}
.pvTbGroup .pvBtn{height:28px; padding:0 9px; border-radius:7px; border-color:transparent; background:transparent; font-size:12px}
.pvTbGroup .pvBtn.iconOnly{width:28px; padding:0}
.pvTbGroup .pvBtn:hover:not(.active){background:var(--panel2, #1e222b); border-color:transparent}
.pvTbGroup .pvBtn.active{background:var(--accent, #5b8cff); color:#fff}
.pvTbGroup .pvInput{height:28px; padding:0 6px; border-radius:7px; font-size:12.5px}
.pvTbSep{width:1px; height:18px; background:var(--line, #2a2f3a); margin:0 2px; flex-shrink:0}
.pvTbLabel{font-size:12px; color:var(--muted, #98a0b0); margin:0 4px; white-space:nowrap; font-variant-numeric:tabular-nums}
.pvInput{background:var(--panel2, #1e222b); color:var(--fg, #e8eaf0); border:1px solid var(--line, #2a2f3a); border-radius:8px; padding:4px 8px; font-size:12.5px; outline:none; min-width:0}
.pvInput:focus{border-color:var(--accent, #5b8cff)}
#pvToast{position:fixed; top:60px; left:50%; transform:translateX(-50%); background:rgba(0,0,0,0.85); color:#fff; padding:10px 18px; border-radius:24px; font-size:13px; z-index:9999; box-shadow:0 4px 16px rgba(0,0,0,0.3); pointer-events:none; transition:opacity 0.25s, transform 0.25s; opacity:0; text-align:center; max-width:88vw; line-height:1.5}
#pvBody{flex:1; overflow:auto; -webkit-overflow-scrolling:touch; padding:14px 14px max(14px, env(safe-area-inset-bottom, 0px)); color:var(--fg, #e8eaf0); position:relative}

/* 图片查看器 */
.pvImgStage{min-height:100%; display:flex; align-items:center; justify-content:center; padding:8px; box-sizing:border-box}
.pvImgStage.checker{background-image:linear-gradient(45deg, rgba(128,128,128,.16) 25%, transparent 25%), linear-gradient(-45deg, rgba(128,128,128,.16) 25%, transparent 25%), linear-gradient(45deg, transparent 75%, rgba(128,128,128,.16) 75%), linear-gradient(-45deg, transparent 75%, rgba(128,128,128,.16) 75%); background-size:20px 20px; background-position:0 0, 0 10px, 10px -10px, -10px 0; border-radius:10px}
.pvImgStage img{max-width:100%; max-height:calc(100dvh - 140px); object-fit:contain; border-radius:8px; box-shadow:0 8px 30px rgba(0,0,0,.35); transition:transform .15s ease; transform-origin:center center}

/* PDF.js 多页阅读器 */
.pvPdfStack{display:flex; flex-direction:column; align-items:center; gap:14px; padding-bottom:24px}
.pvPdfPage{position:relative; background:#fff; box-shadow:0 6px 24px rgba(0,0,0,.32); border-radius:4px; overflow:hidden; flex-shrink:0}
.pvPdfPage canvas{display:block}
.pvPdfNum{position:absolute; right:8px; bottom:6px; background:rgba(0,0,0,.55); color:#fff; font-size:11px; padding:2px 7px; border-radius:999px; pointer-events:none; z-index:4}

/* Word docx-preview 纸张模式 + mammoth 阅读模式 */
.pvDocxOuter{display:flex; justify-content:center; width:100%; overflow:auto; padding-bottom:24px}
.pvDocxZoom{transform-origin:top center; transition:transform .12s ease}
.pvDocxZoom .docx-wrapper{background:transparent !important; padding:0 !important}
.pvDocxZoom .docx-wrapper>section.docx{box-shadow:0 6px 26px rgba(0,0,0,.28) !important; margin-bottom:18px !important; border-radius:4px}
.pvPaper{max-width:820px; margin:0 auto; background:#fff; color:#1e293b; padding:32px 36px; border-radius:10px; box-shadow:0 6px 26px rgba(0,0,0,.25); line-height:1.75; font-size:15px}
.pvPaper img{max-width:100%; height:auto}
.pvPaper table{border-collapse:collapse; width:100%; margin:12px 0; font-size:13.5px}
.pvPaper th,.pvPaper td{border:1px solid #cbd5e1; padding:6px 10px; text-align:left; vertical-align:top}
.pvPaper th{background:#f1f5f9; font-weight:600}
.pvPaper h1,.pvPaper h2,.pvPaper h3{color:#0f172a; margin:16px 0 8px}

/* Markdown 阅读视图 */
.pvMdPaper{max-width:860px; margin:0 auto; background:var(--panel, #171a21); border:1px solid var(--line, #2a2f3a); border-radius:12px; padding:24px 28px; line-height:1.75; font-size:14.5px; box-shadow:0 4px 18px rgba(0,0,0,.18)}
.pvMdPaper h1,.pvMdPaper h2,.pvMdPaper h3{margin:16px 0 8px; border-bottom:1px solid var(--line, #2a2f3a); padding-bottom:4px}
.pvMdPaper h3,.pvMdPaper h4{border-bottom:none}
.pvMdPaper table{border-collapse:collapse; width:100%; margin:10px 0; font-size:13px; display:block; overflow:auto}
.pvMdPaper th,.pvMdPaper td{border:1px solid var(--line, #2a2f3a); padding:6px 10px}
.pvMdPaper th{background:var(--panel2, #1e222b); font-weight:600}
.pvMdPaper blockquote{margin:10px 0; padding:6px 14px; border-left:3px solid var(--accent, #5b8cff); background:var(--panel2, #1e222b); border-radius:0 8px 8px 0; color:var(--muted, #98a0b0)}
.pvMdPaper img{max-width:100%; border-radius:8px}

/* 代码与行号高亮视图 */
.pvCodeWrap{max-width:1100px; margin:0 auto; border:1px solid var(--line, #2a2f3a); border-radius:10px; overflow:hidden; background:var(--code-bg, #0c0e13)}
.pvCodeTable{width:100%; border-collapse:collapse; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12.5px; line-height:1.58}
.pvCodeTable td{border:none !important; padding:0 !important; vertical-align:top}
.pvLineNo{width:1%; min-width:44px; padding:0 10px 0 10px !important; text-align:right; color:var(--muted, #98a0b0); opacity:.6; user-select:none; -webkit-user-select:none; border-right:1px solid var(--line, #2a2f3a) !important; background:var(--panel2, #1e222b); white-space:nowrap}
.pvLineCode{padding:0 14px !important; white-space:pre; color:var(--code-fg, #e8eaf0)}
.pvCodeWrap.wrap .pvLineCode{white-space:pre-wrap; word-break:break-word}
.pvCodeTable tr:first-child td{padding-top:8px !important}
.pvCodeTable tr:last-child td{padding-bottom:8px !important}
.pvCodeTable tr:hover .pvLineCode{background:rgba(128,128,128,.08)}
.pvText{max-width:1100px; margin:0 auto; padding:14px 16px; border-radius:10px; background:var(--code-bg, #0c0e13); border:1px solid var(--line, #2a2f3a); font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12.5px; line-height:1.6; white-space:pre; overflow:auto; color:var(--code-fg, #e8eaf0)}
.pvText.wrap{white-space:pre-wrap; word-break:break-word}

/* Excel 表格浏览器 */
.pvSheetTabs{display:flex; gap:6px; overflow-x:auto; padding-bottom:6px; margin-bottom:8px; flex-shrink:0}
.pvSheetTab{padding:5px 12px; border-radius:8px; border:1px solid var(--line, #2a2f3a); background:var(--panel, #171a21); color:var(--fg, #e8eaf0); font-size:12.5px; cursor:pointer; white-space:nowrap}
.pvSheetTab.active{background:var(--accent, #5b8cff); color:#fff; border-color:var(--accent, #5b8cff); font-weight:600}
.pvExcelWrap{overflow:auto; max-height:calc(100dvh - 235px); border:1px solid var(--line, #2a2f3a); border-radius:10px; background:var(--panel, #171a21)}
.pvExcelTable{border-collapse:separate; border-spacing:0; font-size:12.5px; width:max-content; min-width:100%}
.pvExcelTable th,.pvExcelTable td{border-right:1px solid var(--line, #2a2f3a); border-bottom:1px solid var(--line, #2a2f3a); padding:5px 10px; max-width:280px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; text-align:left; vertical-align:middle}
.pvExcelTable thead th{position:sticky; top:0; z-index:3; background:var(--panel2, #1e222b); font-weight:600; text-align:center; color:var(--muted, #98a0b0); font-size:11.5px}
.pvExcelTable .pvRowNum{position:sticky; left:0; z-index:2; background:var(--panel2, #1e222b); color:var(--muted, #98a0b0); text-align:center; font-size:11px; min-width:40px; font-weight:500}
.pvExcelTable thead .pvRowNum{z-index:4}
.pvExcelTable tbody tr:nth-child(even) td:not(.pvRowNum){background:rgba(128,128,128,.04)}
.pvExcelTable tbody td:not(.pvRowNum):hover{background:rgba(91,140,255,.12); cursor:pointer}
.pvExcelFirstRow td:not(.pvRowNum){font-weight:600; background:rgba(91,140,255,.07) !important}
.pvCellInspector{margin-top:8px; padding:8px 12px; border-radius:8px; border:1px solid var(--line, #2a2f3a); background:var(--panel, #171a21); display:none; align-items:center; gap:10px; font-size:12.5px}
.pvCellInspector.show{display:flex}
.pvCellVal{flex:1; max-height:90px; overflow:auto; white-space:pre-wrap; word-break:break-word; font-family:ui-monospace,monospace}

/* PPTX 舞台 */
.pvSlideStage{display:flex; justify-content:center; align-items:center; min-height:calc(100dvh - 170px); padding:8px}
.pvSlideFrame{background:#fff; border-radius:8px; box-shadow:0 10px 32px rgba(0,0,0,.38); overflow:hidden; max-width:100%}
.pvSlideFrame canvas{display:block; max-width:100%; height:auto}

/* ZIP 压缩包目录树 */
.pvZipList{max-width:860px; margin:0 auto; border:1px solid var(--line, #2a2f3a); border-radius:10px; overflow:hidden; background:var(--panel, #171a21)}
.pvZipRow{display:flex; align-items:center; gap:10px; padding:9px 14px; border-bottom:1px solid var(--line, #2a2f3a); cursor:pointer; transition:background .12s}
.pvZipRow:last-child{border-bottom:none}
.pvZipRow:hover{background:var(--panel2, #1e222b)}
.pvZipRow.dir{cursor:default; opacity:.75; background:rgba(128,128,128,.04)}
.pvZipName{flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13px; font-family:ui-monospace,monospace}
.pvZipSize{font-size:12px; color:var(--muted, #98a0b0); white-space:nowrap}

/* 音视频 & iframe & 提示 */
.pvMediaBox{max-width:900px; margin:20px auto; background:var(--panel, #171a21); border:1px solid var(--line, #2a2f3a); border-radius:12px; padding:16px; text-align:center}
.pvMediaBox video,.pvMediaBox audio{width:100%; max-height:72vh; border-radius:8px; outline:none}
.pvSandboxFrame{width:100%; height:calc(100dvh - 140px); border:1px solid var(--line, #2a2f3a); border-radius:10px; background:#fff}
.pvTruncHint{max-width:1100px; margin:0 auto 10px; padding:8px 12px; border-radius:8px; background:var(--panel2, #1e222b); border:1px solid var(--line, #2a2f3a); color:var(--muted, #98a0b0); font-size:12.5px}
#pvHint{padding:36px 14px; text-align:center; color:var(--muted, #98a0b0); line-height:2}
#pvWpsModal{position:fixed; inset:0; z-index:1020; background:rgba(0,0,0,0.55); backdrop-filter:blur(6px); -webkit-backdrop-filter:blur(6px); display:none; align-items:center; justify-content:center; padding:18px}
#pvWpsModal.show{display:flex}
.pvWpsBox{background:var(--panel, #171a21); border:1px solid var(--line, #2a2f3a); border-radius:16px; padding:20px 18px 16px; width:100%; max-width:340px; box-shadow:0 12px 32px rgba(0,0,0,0.45); text-align:center}
.pvWpsTitle{font-size:16px; font-weight:600; color:var(--fg, #e8eaf0); margin-bottom:10px}
.pvWpsDesc{font-size:13px; color:var(--muted, #98a0b0); line-height:1.6; margin-bottom:18px; text-align:left; background:var(--panel2, #1e222b); padding:10px 12px; border-radius:10px; border:1px solid var(--line, #2a2f3a)}
.pvWpsBtns{display:flex; gap:10px}
.pvWpsBtnCancel{flex:1; padding:10px 8px; border-radius:10px; border:1px solid var(--line, #2a2f3a); background:var(--panel2, #1e222b); color:var(--fg, #e8eaf0); font-size:13px; font-weight:500; cursor:pointer}
.pvWpsBtnProceed{flex:1.2; padding:10px 8px; border-radius:10px; border:none; background:var(--accent, #5b8cff); color:#fff; font-size:13px; font-weight:600; cursor:pointer}
@media (max-width: 640px){
  #pvBody{padding:10px 10px max(12px, env(safe-area-inset-bottom, 0px))}
  .pvPaper{padding:18px 16px}
  .pvMdPaper{padding:16px}
  #pvHead{gap:6px; padding-left:10px; padding-right:10px}
  #pvClose, #pvDownload, #pvShare{width:34px; height:34px; padding:0}
  #pvClose .pvBtnTxt, #pvDownload .pvBtnTxt, #pvShare .pvBtnTxt{display:none}
  #pvWps{height:34px; padding:0 10px; font-size:12px}
  #pvWps .pvWpsExtra{display:none}
  #pvToolbar{padding:6px 10px; gap:6px}
}
`;
    document.head.appendChild(style);
    root = document.createElement("div");
    root.id = "pvOverlay";
    root.hidden = true;
    root.innerHTML = `
      <div id="pvHead">
        <button id="pvClose" title="关闭预览">${PV_ICONS.close}<span class="pvBtnTxt">关闭</span></button>
        <div id="pvTitleWrap">
          <span id="pvTitleIcon"></span>
          <div id="pvTitleMeta">
            <div id="pvTitle"></div>
            <div id="pvSub"></div>
          </div>
        </div>
        <div class="pvHeadActions">
          <button id="pvDownload" title="下载文件到本地">${PV_ICONS.download}<span class="pvBtnTxt">下载</span></button>
          <button id="pvShare" title="调用系统分享面板">${PV_ICONS.share}<span class="pvBtnTxt">分享</span></button>
          <button id="pvWps" title="使用 WPS Office 打开">${PV_ICONS.extOpen}<span>WPS<span class="pvWpsExtra"> 打开</span></span></button>
        </div>
      </div>
      <div id="pvToolbar"></div>
      <div id="pvBody"></div>
      <div id="pvWpsModal">
        <div class="pvWpsBox">
          <div class="pvWpsTitle">跳转确认</div>
          <div class="pvWpsDesc">即将进入 iOS 系统页跳转 WPS，进入后可通过轻触底栏切回标签页。</div>
          <div class="pvWpsBtns">
            <button id="pvWpsCancel" class="pvWpsBtnCancel" type="button">留在当前页</button>
            <button id="pvWpsProceed" class="pvWpsBtnProceed" type="button">前往打开</button>
          </div>
        </div>
      </div>`;
    document.body.appendChild(root);

    const closeViewer = () => {
      if (_activeCleanup) {
        try { _activeCleanup(); } catch (_) {}
        _activeCleanup = null;
      }
      if (_keyHandler) {
        document.removeEventListener("keydown", _keyHandler);
        _keyHandler = null;
      }
      root.hidden = true;
      root.style.transform = "translateX(0)";
      root.querySelectorAll("video, audio").forEach((media) => {
        try { media.pause(); media.src = ""; media.load(); } catch (_) {}
      });
      const tb = root.querySelector("#pvToolbar");
      if (tb) { tb.innerHTML = ""; tb.classList.remove("show"); }
      root.querySelector("#pvBody").innerHTML = "";
      const m = root.querySelector("#pvWpsModal");
      if (m) m.classList.remove("show");
    };
    root.querySelector("#pvClose").onclick = closeViewer;

    // iOS 左侧边缘右滑关闭
    (function initSwipe(overlay) {
      let startX = 0, startY = 0, tracking = false, currentDx = 0;
      overlay.addEventListener("touchstart", (e) => {
        if (overlay.hidden || e.touches.length !== 1 || overlay.querySelector("#pvWpsModal.show")) return;
        const t = e.touches[0];
        if (t.clientX <= 38) {
          startX = t.clientX; startY = t.clientY; tracking = true; currentDx = 0;
          overlay.style.transition = "none";
        } else {
          tracking = false;
        }
      }, { passive: true });
      overlay.addEventListener("touchmove", (e) => {
        if (!tracking || e.touches.length !== 1) return;
        const t = e.touches[0];
        const dx = t.clientX - startX;
        const dy = t.clientY - startY;
        if (dx < 0) { overlay.style.transform = "translateX(0)"; return; }
        if (Math.abs(dy) > Math.abs(dx) * 0.8 && dx < 20) {
          tracking = false;
          overlay.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
          overlay.style.transform = "translateX(0)";
          return;
        }
        currentDx = dx;
        overlay.style.transform = `translateX(${dx}px)`;
      }, { passive: true });
      overlay.addEventListener("touchend", () => {
        if (!tracking) return;
        tracking = false;
        overlay.style.transition = "transform 0.22s cubic-bezier(0.16, 1, 0.3, 1)";
        if (currentDx >= 70) {
          overlay.style.transform = "translateX(100%)";
          setTimeout(() => { closeViewer(); overlay.style.transform = "translateX(0)"; }, 200);
        } else {
          overlay.style.transform = "translateX(0)";
        }
      }, { passive: true });
    })(root);
    return root;
  }

  function showToast(msg, ms = 3800) {
    let t = document.getElementById("pvToast");
    if (!t) {
      t = document.createElement("div");
      t.id = "pvToast";
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.style.opacity = "1";
    t.style.transform = "translateX(-50%) translateY(0)";
    clearTimeout(t._timer);
    t._timer = setTimeout(() => {
      t.style.opacity = "0";
      t.style.transform = "translateX(-50%) translateY(-10px)";
    }, ms);
  }

  async function fetchChecked(targetUrl) {
    const resp = await fetch(targetUrl, { credentials: "same-origin" });
    if (!resp.ok) {
      let errMsg = "文件读取失败 " + resp.status;
      try {
        const j = await resp.json();
        if (j && j.error) errMsg = j.error;
      } catch (_) {}
      throw new Error(errMsg);
    }
    return resp;
  }

  function colLetters(idx) {
    let s = "";
    let n = idx;
    while (n >= 0) {
      s = String.fromCharCode((n % 26) + 65) + s;
      n = Math.floor(n / 26) - 1;
    }
    return s;
  }

  // ---------- 核心多格式渲染器（支持 URL 文件与 ZIP 内存 Buffer 两种来源） ----------
  async function renderPreviewContent(opts) {
    const { fname, ext, url, rawBufferPromise, root, body, toolbar, setSub, onBackToZip } = opts;
    if (_activeCleanup) {
      try { _activeCleanup(); } catch (_) {}
      _activeCleanup = null;
    }
    if (_keyHandler) {
      document.removeEventListener("keydown", _keyHandler);
      _keyHandler = null;
    }
    toolbar.innerHTML = "";
    toolbar.classList.remove("show");
    body.innerHTML = '<div id="pvHint">加载中…</div>';

    const setToolbar = (itemsHtml) => {
      const backBtn = onBackToZip
        ? `<button class="pvBtn" id="pvBackZip">‹ 返回压缩包</button><span class="pvTbSep"></span>`
        : "";
      toolbar.innerHTML = backBtn + itemsHtml;
      toolbar.classList.toggle("show", Boolean(toolbar.innerHTML.trim()));
      if (onBackToZip) {
        const b = toolbar.querySelector("#pvBackZip");
        if (b) b.onclick = onBackToZip;
      }
    };

    const hint = (msg) => {
      if (onBackToZip && !toolbar.querySelector("#pvBackZip")) setToolbar("");
      body.innerHTML = `<div id="pvHint">${msg}</div>`;
    };

    const getBuffer = async () => {
      if (rawBufferPromise) return await rawBufferPromise();
      const resp = await fetchChecked(url);
      const buf = await resp.arrayBuffer();
      setSub(`${ext.toUpperCase()} · ${_formatBytes(buf.byteLength)}`);
      return buf;
    };

    try {
      // 1. 图片预览（缩放 / 旋转 / 棋盘格 / 双击复原）
      if (IMG_EXTS.has(ext)) {
        let imgSrc = url;
        let revokable = null;
        if (rawBufferPromise || ext === "svg") {
          const buf = await getBuffer();
          const blob = new Blob([buf], { type: getMimeType(fname) });
          imgSrc = URL.createObjectURL(blob);
          revokable = imgSrc;
        }
        let scale = 1;
        let rot = 0;
        let checker = ext === "png" || ext === "svg" || ext === "webp";
        setToolbar(
          `<div class="pvTbGroup">
             <button class="pvBtn iconOnly" id="pvZoomOut" title="缩小">${PV_ICONS.minus}</button>
             <span class="pvTbLabel" id="pvZoomLbl">100%</span>
             <button class="pvBtn iconOnly" id="pvZoomIn" title="放大">${PV_ICONS.plus}</button>
             <button class="pvBtn" id="pvZoomReset">适应</button>
           </div>
           <div class="pvTbGroup">
             <button class="pvBtn" id="pvRotL" title="左旋 90°">${PV_ICONS.rotL}<span>90°</span></button>
             <button class="pvBtn" id="pvRotR" title="右旋 90°">${PV_ICONS.rotR}<span>90°</span></button>
             <button class="pvBtn ${checker ? "active" : ""}" id="pvChecker">透明底纹</button>
           </div>` +
            (ext === "svg" && !rawBufferPromise
              ? `<button class="pvBtn" id="pvSvgSrc">${PV_ICONS.code}<span>查看源码</span></button>`
              : "")
        );
        body.innerHTML = `<div class="pvImgStage ${checker ? "checker" : ""}" id="pvImgStage"><img id="pvImgEl" alt="${_esc(fname)}"></div>`;
        const stage = body.querySelector("#pvImgStage");
        const img = body.querySelector("#pvImgEl");
        img.src = imgSrc;
        img.onerror = () => hint("图片加载失败，请点击右上角下载查看");
        const applyTransform = () => {
          img.style.transform = `scale(${scale}) rotate(${rot}deg)`;
          const lbl = toolbar.querySelector("#pvZoomLbl");
          if (lbl) lbl.textContent = Math.round(scale * 100) + "%";
        };
        toolbar.querySelector("#pvZoomOut").onclick = () => { scale = Math.max(0.2, +(scale - 0.2).toFixed(2)); applyTransform(); };
        toolbar.querySelector("#pvZoomIn").onclick = () => { scale = Math.min(4, +(scale + 0.25).toFixed(2)); applyTransform(); };
        toolbar.querySelector("#pvZoomReset").onclick = () => { scale = 1; rot = 0; applyTransform(); };
        toolbar.querySelector("#pvRotL").onclick = () => { rot -= 90; applyTransform(); };
        toolbar.querySelector("#pvRotR").onclick = () => { rot += 90; applyTransform(); };
        const chkBtn = toolbar.querySelector("#pvChecker");
        chkBtn.onclick = () => {
          checker = !checker;
          stage.classList.toggle("checker", checker);
          chkBtn.classList.toggle("active", checker);
        };
        img.ondblclick = () => { scale = scale === 1 ? 1.8 : 1; applyTransform(); };
        const svgSrcBtn = toolbar.querySelector("#pvSvgSrc");
        if (svgSrcBtn) {
          svgSrcBtn.onclick = async () => {
            const buf = await getBuffer();
            renderPreviewContent({ ...opts, ext: "xml", rawBufferPromise: async () => buf });
          };
        }
        _activeCleanup = () => { if (revokable) URL.revokeObjectURL(revokable); };
        return;
      }

      // 2. 视频 & 音频（配合后端 Range 206，或 ZIP 内内存 Blob）
      if (VIDEO_EXTS.has(ext) && (url || rawBufferPromise)) {
        setToolbar("");
        let mediaSrc = url;
        let revokable = null;
        if (!mediaSrc && rawBufferPromise) {
          const buf = await getBuffer();
          mediaSrc = URL.createObjectURL(new Blob([buf], { type: getMimeType(fname) }));
          revokable = mediaSrc;
        }
        body.innerHTML = `<div class="pvMediaBox"><video controls playsinline preload="metadata" src="${mediaSrc}"></video></div>`;
        body.querySelector("video").onerror = () => hint("浏览器不支持此视频编码，请点击右上角下载用本地播放器打开");
        if (revokable) _activeCleanup = () => { URL.revokeObjectURL(revokable); };
        return;
      }
      if (AUDIO_EXTS.has(ext) && (url || rawBufferPromise)) {
        setToolbar("");
        let mediaSrc = url;
        let revokable = null;
        if (!mediaSrc && rawBufferPromise) {
          const buf = await getBuffer();
          mediaSrc = URL.createObjectURL(new Blob([buf], { type: getMimeType(fname) }));
          revokable = mediaSrc;
        }
        body.innerHTML = `<div class="pvMediaBox"><div style="margin-bottom:12px;color:var(--accent)">${PV_ICONS.music}</div><div style="margin-bottom:12px;font-weight:600">${_esc(fname)}</div><audio controls preload="metadata" src="${mediaSrc}"></audio></div>`;
        body.querySelector("audio").onerror = () => hint("浏览器不支持此音频格式，请点击右上角下载");
        if (revokable) _activeCleanup = () => { URL.revokeObjectURL(revokable); };
        return;
      }

      // 3. PDF（PDF.js 高清多页懒渲染 + 文本层 + 缩放 + 页码跳转 + 原生兜底）
      if (ext === "pdf") {
        loadCssOnce("pvPdfViewerCss", "static/pdf_viewer.min.css");
        await loadScriptOnce("static/pdf.min.js");
        const buf = await getBuffer();
        const byteLen = buf.byteLength;
        const pdfjs = global.pdfjsLib;
        if (!pdfjs) throw new Error("PDF.js 未加载");
        const base = _apiBase().replace(/\/$/, "");
        pdfjs.GlobalWorkerOptions.workerSrc = base + "/static/pdf.worker.min.js?v=" + PV_BUILD;
        const pdfDoc = await pdfjs.getDocument({ data: new Uint8Array(buf.slice(0)) }).promise;
        const totalPages = pdfDoc.numPages || 1;
        setSub(`PDF · ${totalPages} 页 · ${_formatBytes(byteLen)}`);

        let zoomMode = "fit"; // "fit" or number
        let zoomVal = 1.0;

        setToolbar(
          `<div class="pvTbGroup">
             <button class="pvBtn iconOnly" id="pvPdfPrev" title="上一页">${PV_ICONS.prev}</button>
             <input class="pvInput" id="pvPdfGo" type="number" min="1" max="${totalPages}" value="1" style="width:48px;text-align:center">
             <span class="pvTbLabel">/ ${totalPages}</span>
             <button class="pvBtn iconOnly" id="pvPdfNext" title="下一页">${PV_ICONS.next}</button>
           </div>
           <div class="pvTbGroup">
             <button class="pvBtn iconOnly" id="pvPdfOut" title="缩小">${PV_ICONS.minus}</button>
             <span class="pvTbLabel" id="pvPdfScaleLbl">适应</span>
             <button class="pvBtn iconOnly" id="pvPdfIn" title="放大">${PV_ICONS.plus}</button>
             <button class="pvBtn active" id="pvPdfFit">适应宽度</button>
           </div>` +
            (url ? `<button class="pvBtn" id="pvPdfNative">${PV_ICONS.extOpen}<span>原生打开</span></button>` : "")
        );

        body.innerHTML = `<div class="pvPdfStack" id="pvPdfStack"></div>`;
        const stack = body.querySelector("#pvPdfStack");
        const goInput = toolbar.querySelector("#pvPdfGo");
        const scaleLbl = toolbar.querySelector("#pvPdfScaleLbl");
        const fitBtn = toolbar.querySelector("#pvPdfFit");
        const firstPage = await pdfDoc.getPage(1);
        const baseVp = firstPage.getViewport({ scale: 1 });

        const computeScale = () => {
          if (zoomMode === "fit") {
            const availW = Math.max(280, body.clientWidth - 36);
            return Math.min(2.2, availW / baseVp.width);
          }
          return zoomVal;
        };

        let pageBoxes = [];
        let observer = null;
        let renderSeq = 0;

        const renderPageIntoBox = async (pageNum, box, scale, seq) => {
          if (box.dataset.rendered === String(seq) || box.dataset.rendering === String(seq)) return;
          box.dataset.rendering = String(seq);
          try {
            const page = await pdfDoc.getPage(pageNum);
            if (seq !== renderSeq) return;
            const vp = page.getViewport({ scale });
            const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
            box.style.width = Math.floor(vp.width) + "px";
            box.style.height = Math.floor(vp.height) + "px";
            box.innerHTML = `<canvas></canvas><div class="textLayer"></div><div class="pvPdfNum">${pageNum} / ${totalPages}</div>`;
            const canvas = box.querySelector("canvas");
            canvas.width = Math.floor(vp.width * dpr);
            canvas.height = Math.floor(vp.height * dpr);
            canvas.style.width = Math.floor(vp.width) + "px";
            canvas.style.height = Math.floor(vp.height) + "px";
            const ctx = canvas.getContext("2d");
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            await page.render({ canvasContext: ctx, viewport: vp }).promise;
            if (seq !== renderSeq) return;
            const textLayerDiv = box.querySelector(".textLayer");
            textLayerDiv.style.setProperty("--scale-factor", String(scale));
            const tc = await page.getTextContent();
            if (seq !== renderSeq) return;
            if (pdfjs.renderTextLayer) {
              pdfjs.renderTextLayer({
                textContentSource: tc,
                container: textLayerDiv,
                viewport: vp,
                textDivs: [],
              });
            }
            box.dataset.rendered = String(seq);
          } catch (_) {
            /* ignore canceled page */
          } finally {
            delete box.dataset.rendering;
          }
        };

        const rebuildPages = () => {
          renderSeq += 1;
          const seq = renderSeq;
          if (observer) observer.disconnect();
          const sc = computeScale();
          scaleLbl.textContent = zoomMode === "fit" ? `适应 (${Math.round(sc * 100)}%)` : `${Math.round(sc * 100)}%`;
          fitBtn.classList.toggle("active", zoomMode === "fit");
          stack.innerHTML = "";
          pageBoxes = [];
          const estW = Math.floor(baseVp.width * sc);
          const estH = Math.floor(baseVp.height * sc);

          for (let p = 1; p <= totalPages; p++) {
            const box = document.createElement("div");
            box.className = "pvPdfPage";
            box.dataset.page = String(p);
            box.style.width = estW + "px";
            box.style.height = estH + "px";
            box.innerHTML = `<div class="pvPdfNum">${p} / ${totalPages}</div>`;
            stack.appendChild(box);
            pageBoxes.push(box);
          }

          observer = new IntersectionObserver(
            (entries) => {
              for (const ent of entries) {
                if (ent.isIntersecting) {
                  const pnum = Number(ent.target.dataset.page);
                  renderPageIntoBox(pnum, ent.target, sc, seq);
                }
              }
            },
            { root: body, rootMargin: "600px 0px" }
          );
          pageBoxes.forEach((b) => observer.observe(b));
          renderPageIntoBox(1, pageBoxes[0], sc, seq);
        };

        const scrollToPage = (p) => {
          const target = Math.max(1, Math.min(totalPages, p));
          goInput.value = String(target);
          const box = pageBoxes[target - 1];
          if (box) box.scrollIntoView({ behavior: "smooth", block: "start" });
        };

        const onScroll = () => {
          const mid = body.scrollTop + body.clientHeight * 0.35;
          for (let i = 0; i < pageBoxes.length; i++) {
            const b = pageBoxes[i];
            if (b.offsetTop + b.offsetHeight >= mid) {
              goInput.value = String(i + 1);
              break;
            }
          }
        };
        body.addEventListener("scroll", onScroll, { passive: true });

        toolbar.querySelector("#pvPdfPrev").onclick = () => scrollToPage(Number(goInput.value || 1) - 1);
        toolbar.querySelector("#pvPdfNext").onclick = () => scrollToPage(Number(goInput.value || 1) + 1);
        goInput.onchange = () => scrollToPage(Number(goInput.value || 1));
        toolbar.querySelector("#pvPdfOut").onclick = () => {
          zoomVal = Math.max(0.4, +((zoomMode === "fit" ? computeScale() : zoomVal) - 0.2).toFixed(2));
          zoomMode = "fixed";
          rebuildPages();
        };
        toolbar.querySelector("#pvPdfIn").onclick = () => {
          zoomVal = Math.min(3.0, +((zoomMode === "fit" ? computeScale() : zoomVal) + 0.25).toFixed(2));
          zoomMode = "fixed";
          rebuildPages();
        };
        fitBtn.onclick = () => { zoomMode = "fit"; rebuildPages(); };
        const natBtn = toolbar.querySelector("#pvPdfNative");
        if (natBtn) natBtn.onclick = () => window.open(url, "_blank", "noopener");

        _keyHandler = (e) => {
          if (e.key === "ArrowLeft" || e.key === "PageUp") scrollToPage(Number(goInput.value || 1) - 1);
          else if (e.key === "ArrowRight" || e.key === "PageDown") scrollToPage(Number(goInput.value || 1) + 1);
        };
        document.addEventListener("keydown", _keyHandler);
        _activeCleanup = () => {
          if (observer) observer.disconnect();
          body.removeEventListener("scroll", onScroll);
          try { pdfDoc.destroy(); } catch (_) {}
        };
        rebuildPages();
        return;
      }

      // 4. Word (.docx)：docx-preview 原生排版还原 + mammoth 阅读模式切换
      if (ext === "docx") {
        await loadScriptOnce("static/jszip.min.js");
        const buf = await getBuffer();
        let mode = "layout"; // "layout" | "reader"
        let docScale = 1;

        const renderWord = async () => {
          if (mode === "layout") {
            try {
              await loadScriptOnce("static/docx-preview.min.js");
              if (!global.docx || typeof global.docx.renderAsync !== "function") throw new Error("docx-preview 未就绪");
              setToolbar(
                `<div class="pvTbGroup">
                   <button class="pvBtn active" id="pvWordLayout">原版排版</button>
                   <button class="pvBtn" id="pvWordReader">纯净阅读</button>
                 </div>
                 <div class="pvTbGroup">
                   <button class="pvBtn iconOnly" id="pvWordOut" title="缩小">${PV_ICONS.minus}</button>
                   <span class="pvTbLabel" id="pvWordScaleLbl">100%</span>
                   <button class="pvBtn iconOnly" id="pvWordIn" title="放大">${PV_ICONS.plus}</button>
                   <button class="pvBtn" id="pvWordFit">适应屏幕</button>
                 </div>`
              );
              body.innerHTML = `<div class="pvDocxOuter"><div class="pvDocxZoom" id="pvDocxZoom"><div id="pvDocxStage"></div></div></div>`;
              const stage = body.querySelector("#pvDocxStage");
              const zoomBox = body.querySelector("#pvDocxZoom");
              await global.docx.renderAsync(buf, stage, null, {
                className: "docx",
                inWrapper: true,
                ignoreWidth: false,
                ignoreHeight: false,
                ignoreFonts: false,
                breakPages: true,
                useBase64URL: true,
                renderHeaders: true,
                renderFooters: true,
                renderFootnotes: true,
                renderEndnotes: true,
              });
              const fitToWidth = () => {
                const sec = stage.querySelector("section.docx");
                const w = sec ? sec.offsetWidth : 794;
                const avail = Math.max(260, body.clientWidth - 28);
                docScale = avail < w ? +(avail / w).toFixed(3) : 1;
                applyWordScale();
              };
              const applyWordScale = () => {
                zoomBox.style.transform = `scale(${docScale})`;
                const h = stage.scrollHeight;
                zoomBox.style.height = Math.ceil(h * docScale) + "px";
                const lbl = toolbar.querySelector("#pvWordScaleLbl");
                if (lbl) lbl.textContent = Math.round(docScale * 100) + "%";
              };
              fitToWidth();
              toolbar.querySelector("#pvWordOut").onclick = () => { docScale = Math.max(0.35, +(docScale - 0.1).toFixed(2)); applyWordScale(); };
              toolbar.querySelector("#pvWordIn").onclick = () => { docScale = Math.min(2.0, +(docScale + 0.15).toFixed(2)); applyWordScale(); };
              toolbar.querySelector("#pvWordFit").onclick = fitToWidth;
              toolbar.querySelector("#pvWordReader").onclick = () => { mode = "reader"; renderWord(); };
              return;
            } catch (e) {
              mode = "reader";
            }
          }
          // 纯净阅读模式 / 兜底（mammoth）
          await loadScriptOnce("static/mammoth.browser.min.js");
          setToolbar(
            `<div class="pvTbGroup">
               <button class="pvBtn" id="pvWordLayout">原版排版</button>
               <button class="pvBtn active" id="pvWordReader">纯净阅读</button>
             </div>`
          );
          const r = await global.mammoth.convertToHtml({ arrayBuffer: buf });
          body.innerHTML = `<div class="pvPaper">${_sanitize(r.value)}</div>`;
          toolbar.querySelector("#pvWordLayout").onclick = () => { mode = "layout"; renderWord(); };
        };
        await renderWord();
        return;
      }

      // 5. PowerPoint (.pptx)：HiDPI 画布 + 页码跳转 + 键盘 ←/→
      if (ext === "pptx") {
        await loadScriptOnce("static/jszip.min.js");
        await loadScriptOnce("static/chart.umd.min.js");
        await loadScriptOnce("static/PptxViewJS.min.js");
        const buf = await getBuffer();
        body.innerHTML = `<div class="pvSlideStage"><div class="pvSlideFrame"><canvas id="pvCanvas"></canvas></div></div>`;
        const canvas = body.querySelector("#pvCanvas");
        const viewer = new global.PptxViewJS.PPTXViewer({
          canvas,
          slideSizeMode: "fit",
          backgroundColor: "#ffffff",
        });
        await viewer.loadFile(buf);
        const total = viewer.getSlideCount() || 0;
        if (total <= 0) {
          hint("该演示文稿没有幻灯片");
          return;
        }
        setSub(`PPTX · ${total} 页 · ${_formatBytes(buf.byteLength)}`);
        let optsHtml = "";
        for (let i = 0; i < total; i++) {
          optsHtml += `<option value="${i}">第 ${i + 1} / ${total} 页</option>`;
        }
        setToolbar(
          `<div class="pvTbGroup">
             <button class="pvBtn iconOnly" id="pvPrev" title="上一页">${PV_ICONS.prev}</button>
             <select class="pvInput" id="pvSlideSel">${optsHtml}</select>
             <button class="pvBtn iconOnly" id="pvNext" title="下一页">${PV_ICONS.next}</button>
           </div>`
        );
        const prevBtn = toolbar.querySelector("#pvPrev");
        const nextBtn = toolbar.querySelector("#pvNext");
        const sel = toolbar.querySelector("#pvSlideSel");
        let isRendering = false;
        const showSlide = async (i) => {
          if (isRendering || i < 0 || i >= total) return;
          isRendering = true;
          try {
            await viewer.render(null, { slideIndex: i });
            sel.value = String(i);
            prevBtn.disabled = i <= 0;
            nextBtn.disabled = i >= total - 1;
          } finally {
            isRendering = false;
          }
        };
        await showSlide(0);
        prevBtn.onclick = () => showSlide(Number(sel.value) - 1);
        nextBtn.onclick = () => showSlide(Number(sel.value) + 1);
        sel.onchange = () => showSlide(Number(sel.value));
        _keyHandler = (e) => {
          if (e.key === "ArrowLeft" || e.key === "PageUp") showSlide(Number(sel.value) - 1);
          else if (e.key === "ArrowRight" || e.key === "PageDown" || e.key === " ") showSlide(Number(sel.value) + 1);
        };
        document.addEventListener("keydown", _keyHandler);
        return;
      }

      // 6. Excel / CSV / TSV：Sheet 标签页 + 合并单元格 + 固定表头行列号 + 搜索 + 单元格详情
      if (["xlsx", "xls", "csv", "tsv"].includes(ext)) {
        await loadScriptOnce("static/xlsx.full.min.js");
        const buf = await getBuffer();
        let wb;
        if (ext === "csv" || ext === "tsv") {
          const textData = smartDecodeBytes(buf);
          wb = global.XLSX.read(textData, { type: "string", FS: ext === "tsv" ? "\t" : "," });
        } else {
          wb = global.XLSX.read(buf, { type: "array" });
        }
        const sheets = wb.SheetNames || [];
        if (!sheets.length) {
          hint("表格为空");
          return;
        }
        let activeIdx = 0;
        let filterKw = "";
        let rowLimit = 500;

        setToolbar(
          `<input class="pvInput" id="pvSheetSearch" placeholder="筛选当前工作表行…" style="width:190px">
           <span class="pvTbLabel" id="pvSheetStats"></span>`
        );

        body.innerHTML =
          `<div class="pvSheetTabs" id="pvSheetTabs"></div>` +
          `<div class="pvExcelWrap" id="pvExcelWrap"></div>` +
          `<div class="pvCellInspector" id="pvCellBox">` +
          `<span class="pvTbLabel" id="pvCellRef" style="font-weight:600"></span>` +
          `<div class="pvCellVal" id="pvCellVal"></div>` +
          `<button class="pvBtn" id="pvCellCopy">复制单元格</button>` +
          `</div>`;

        const tabsEl = body.querySelector("#pvSheetTabs");
        const wrapEl = body.querySelector("#pvExcelWrap");
        const statsEl = toolbar.querySelector("#pvSheetStats");
        const searchEl = toolbar.querySelector("#pvSheetSearch");
        const cellBox = body.querySelector("#pvCellBox");
        const cellRefEl = body.querySelector("#pvCellRef");
        const cellValEl = body.querySelector("#pvCellVal");

        const cellCopyBtn = body.querySelector("#pvCellCopy");
        if (cellCopyBtn) {
          cellCopyBtn.onclick = async () => {
            const ok = await _copy(cellValEl.textContent || "");
            if (ok) showToast("已复制单元格内容");
          };
        }

        const renderTabs = () => {
          tabsEl.style.display = sheets.length > 1 ? "flex" : "none";
          tabsEl.innerHTML = sheets
            .map((n, i) => `<button class="pvSheetTab ${i === activeIdx ? "active" : ""}" data-idx="${i}">${_esc(n)}</button>`)
            .join("");
          tabsEl.querySelectorAll(".pvSheetTab").forEach((btn) => {
            btn.onclick = () => {
              activeIdx = Number(btn.dataset.idx);
              rowLimit = 500;
              renderTabs();
              renderActiveSheet();
            };
          });
        };

        const renderActiveSheet = () => {
          const name = sheets[activeIdx];
          const sheet = wb.Sheets[name];
          if (!sheet || !sheet["!ref"]) {
            wrapEl.innerHTML = '<div id="pvHint">该工作表为空</div>';
            statsEl.textContent = "0 行";
            return;
          }
          const range = global.XLSX.utils.decode_range(sheet["!ref"]);
          const totalRows = range.e.r - range.s.r + 1;
          const totalCols = Math.min(range.e.c - range.s.c + 1, 80);
          const merges = Array.isArray(sheet["!merges"]) ? sheet["!merges"] : [];
          const mergeHead = new Map();
          const mergeSkip = new Set();
          for (const m of merges) {
            mergeHead.set(`${m.s.r},${m.s.c}`, {
              rs: m.e.r - m.s.r + 1,
              cs: m.e.c - m.s.c + 1,
            });
            for (let r = m.s.r; r <= m.e.r; r++) {
              for (let c = m.s.c; c <= m.e.c; c++) {
                if (r !== m.s.r || c !== m.s.c) mergeSkip.add(`${r},${c}`);
              }
            }
          }

          let thead = `<thead><tr><th class="pvRowNum">#</th>`;
          for (let c = 0; c < totalCols; c++) {
            thead += `<th>${colLetters(range.s.c + c)}</th>`;
          }
          thead += `</tr></thead>`;

          const kw = filterKw.trim().toLowerCase();
          let shown = 0;
          let tbody = `<tbody>`;
          for (let r = range.s.r; r <= range.e.r; r++) {
            const rowVals = [];
            let rowMatch = !kw;
            for (let c = range.s.c; c < range.s.c + totalCols; c++) {
              const addr = global.XLSX.utils.encode_cell({ r, c });
              const cell = sheet[addr];
              const txt = cell ? (cell.w !== undefined ? String(cell.w) : (cell.v !== undefined ? String(cell.v) : "")) : "";
              rowVals.push({ r, c, txt });
              if (!rowMatch && txt.toLowerCase().includes(kw)) rowMatch = true;
            }
            if (!rowMatch) continue;
            if (shown >= rowLimit) break;
            shown++;
            const rowCls = r === range.s.r && !kw ? ' class="pvExcelFirstRow"' : "";
            tbody += `<tr${rowCls}><td class="pvRowNum">${r + 1}</td>`;
            for (const cv of rowVals) {
              const k = `${cv.r},${cv.c}`;
              if (!kw && mergeSkip.has(k)) continue;
              const mg = !kw ? mergeHead.get(k) : null;
              const span = mg ? `${mg.rs > 1 ? ` rowspan="${mg.rs}"` : ""}${mg.cs > 1 ? ` colspan="${mg.cs}"` : ""}` : "";
              const ref = global.XLSX.utils.encode_cell({ r: cv.r, c: cv.c });
              tbody += `<td${span} data-ref="${ref}" data-val="${_esc(cv.txt)}" title="${_esc(cv.txt)}">${_esc(cv.txt)}</td>`;
            }
            tbody += `</tr>`;
          }
          tbody += `</tbody>`;
          let moreHtml = "";
          if (totalRows > rowLimit && !kw) {
            moreHtml = `<div style="padding:10px;text-align:center"><button class="pvBtn" id="pvLoadMoreRows">加载更多行（当前已显示 ${shown} / ${totalRows} 行）</button></div>`;
          }
          wrapEl.innerHTML = `<table class="pvExcelTable">${thead}${tbody}</table>${moreHtml}`;
          statsEl.textContent = `${totalRows} 行 × ${totalCols} 列`;
          const moreBtn = wrapEl.querySelector("#pvLoadMoreRows");
          if (moreBtn) {
            moreBtn.onclick = () => { rowLimit += 1000; renderActiveSheet(); };
          }
          wrapEl.querySelectorAll("tbody td[data-ref]").forEach((td) => {
            td.onclick = () => {
              cellRefEl.textContent = td.dataset.ref;
              cellValEl.textContent = td.dataset.val || "(空)";
              cellBox.classList.add("show");
            };
          });
        };

        searchEl.oninput = (e) => {
          filterKw = e.target.value || "";
          renderActiveSheet();
        };
        renderTabs();
        renderActiveSheet();
        return;
      }

      // 7. Markdown (.md / .markdown)：精美纸张视图 + 代码高亮 + 源码切换
      if (ext === "md" || ext === "markdown") {
        syncHljsTheme();
        await loadScriptOnce("static/highlight.min.js").catch(() => {});
        const buf = await getBuffer();
        const rawText = smartDecodeBytes(buf);
        const MAX_CHARS = 800 * 1024;
        const truncated = rawText.length > MAX_CHARS;
        const sample = truncated ? rawText.slice(0, MAX_CHARS) : rawText;
        let viewMode = "rendered";

        const renderMdView = () => {
          setToolbar(
            `<div class="pvTbGroup">
               <button class="pvBtn ${viewMode === "rendered" ? "active" : ""}" id="pvMdRen">阅读视图</button>
               <button class="pvBtn ${viewMode === "source" ? "active" : ""}" id="pvMdSrc">源码</button>
             </div>
             <button class="pvBtn" id="pvCopyAll">${PV_ICONS.copy}<span>复制全文</span></button>`
          );
          const notice = truncated
            ? '<div class="pvTruncHint">文件较大，仅在线预览前 800KB，完整内容请点击右上角下载</div>'
            : "";
          if (viewMode === "rendered") {
            body.innerHTML = notice + `<div class="pvMdPaper">${_renderMd(sample)}</div>`;
            if (global.hljs) {
              body.querySelectorAll(".pvMdPaper pre code").forEach((el) => {
                try { global.hljs.highlightElement(el); } catch (_) {}
              });
            }
            if (typeof global.enhanceCodeBlocks === "function") {
              global.enhanceCodeBlocks(body);
            }
          } else {
            body.innerHTML = notice;
            const pre = document.createElement("pre");
            pre.className = "pvText wrap";
            pre.textContent = sample;
            body.appendChild(pre);
          }
          toolbar.querySelector("#pvMdRen").onclick = () => { viewMode = "rendered"; renderMdView(); };
          toolbar.querySelector("#pvMdSrc").onclick = () => { viewMode = "source"; renderMdView(); };
          toolbar.querySelector("#pvCopyAll").onclick = async () => {
            if (await _copy(rawText)) showToast("已复制全文");
          };
        };
        renderMdView();
        return;
      }

      // 8. HTML / XML / SVG / 代码 / JSON / 日志 / 文本
      const textCodeExts = new Set([
        "txt", "log", "json", "jsonl", "ipynb", "csv", "tsv", "html", "htm", "xml",
        "yaml", "yml", "sh", "bash", "zsh", "bat", "cmd", "ps1", "sql", "ini",
        "conf", "cfg", "toml", "diff", "patch", ...Object.keys(CODE_LANG_MAP),
      ]);
      if (textCodeExts.has(ext)) {
        syncHljsTheme();
        await loadScriptOnce("static/highlight.min.js").catch(() => {});
        const buf = await getBuffer();
        const rawText = smartDecodeBytes(buf);
        const MAX_CHARS = 800 * 1024;
        const truncated = rawText.length > MAX_CHARS;
        let sample = truncated ? rawText.slice(0, MAX_CHARS) : rawText;

        let isFormattedJson = ext === "json" || ext === "ipynb";
        let wrapLines = ext === "txt" || ext === "log";
        let htmlPreviewMode = ext === "html" || ext === "htm";

        const getDisplayText = () => {
          if (isFormattedJson && (ext === "json" || ext === "ipynb")) {
            try { return JSON.stringify(JSON.parse(sample), null, 2); } catch (_) {}
          }
          return sample;
        };

        const renderCodeView = () => {
          const isHtml = ext === "html" || ext === "htm";
          const isJson = ext === "json" || ext === "ipynb";
          setToolbar(
            (isHtml
              ? `<div class="pvTbGroup">
                   <button class="pvBtn ${htmlPreviewMode ? "active" : ""}" id="pvHtmlPreview">${PV_ICONS.eye}<span>沙盒预览</span></button>
                   <button class="pvBtn ${!htmlPreviewMode ? "active" : ""}" id="pvHtmlSource">${PV_ICONS.code}<span>源码</span></button>
                 </div>`
              : "") +
              (isJson
                ? `<button class="pvBtn ${isFormattedJson ? "active" : ""}" id="pvJsonFmt">${PV_ICONS.sparkle}<span>格式化 JSON</span></button>`
                : "") +
              `<button class="pvBtn ${wrapLines ? "active" : ""}" id="pvWrapBtn">${PV_ICONS.wrap}<span>自动换行</span></button>
               <button class="pvBtn" id="pvCopyCodeAll">${PV_ICONS.copy}<span>复制全文</span></button>`
          );

          const notice = truncated
            ? '<div class="pvTruncHint">文件较大，仅在线预览前 800KB，完整内容请点击右上角下载</div>'
            : "";

          if (isHtml && htmlPreviewMode) {
            body.innerHTML = notice + `<iframe class="pvSandboxFrame" id="pvHtmlFrame" sandbox="allow-scripts"></iframe>`;
            body.querySelector("#pvHtmlFrame").srcdoc = rawText;
          } else {
            const dispText = getDisplayText();
            const lang = CODE_LANG_MAP[ext];
            let linesHtml = "";
            let highlightedHtml = "";
            if (global.hljs && lang && dispText.length < 300000) {
              try {
                highlightedHtml = global.hljs.highlight(dispText, { language: lang, ignoreIllegals: true }).value;
              } catch (_) {}
            }
            if (highlightedHtml) {
              const splitLines = highlightedHtml.split(/\r?\n/);
              linesHtml = splitLines
                .map((l, idx) => `<tr><td class="pvLineNo">${idx + 1}</td><td class="pvLineCode">${l || " "}</td></tr>`)
                .join("");
            } else {
              const splitLines = dispText.split(/\r?\n/);
              linesHtml = splitLines
                .map((l, idx) => `<tr><td class="pvLineNo">${idx + 1}</td><td class="pvLineCode">${_esc(l) || " "}</td></tr>`)
                .join("");
            }
            body.innerHTML =
              notice +
              `<div class="pvCodeWrap ${wrapLines ? "wrap" : ""}"><table class="pvCodeTable">${linesHtml}</table></div>`;
          }

          const pBtn = toolbar.querySelector("#pvHtmlPreview");
          const sBtn = toolbar.querySelector("#pvHtmlSource");
          if (pBtn && sBtn) {
            pBtn.onclick = () => { htmlPreviewMode = true; renderCodeView(); };
            sBtn.onclick = () => { htmlPreviewMode = false; renderCodeView(); };
          }
          const jfBtn = toolbar.querySelector("#pvJsonFmt");
          if (jfBtn) jfBtn.onclick = () => { isFormattedJson = !isFormattedJson; renderCodeView(); };
          toolbar.querySelector("#pvWrapBtn").onclick = () => { wrapLines = !wrapLines; renderCodeView(); };
          toolbar.querySelector("#pvCopyCodeAll").onclick = async () => {
            if (await _copy(rawText)) showToast("已复制全文");
          };
        };
        renderCodeView();
        return;
      }

      // 9. ZIP 压缩包：交互式文件树 + 点击包内任意文件直接预览
      if (ext === "zip") {
        await loadScriptOnce("static/jszip.min.js");
        const buf = await getBuffer();
        const zip = await global.JSZip.loadAsync(buf);
        const entries = Object.values(zip.files).sort((a, b) => {
          if (a.dir !== b.dir) return a.dir ? -1 : 1;
          return a.name.localeCompare(b.name);
        });
        setSub(`ZIP · ${entries.filter((e) => !e.dir).length} 个文件 · ${_formatBytes(buf.byteLength)}`);
        const renderZipTree = () => {
          setToolbar(`<span class="pvTbLabel">点击压缩包内任意文件可直接在线预览</span>`);
          if (!entries.length) {
            hint("压缩包为空");
            return;
          }
          body.innerHTML = `<div class="pvZipList">${entries
            .map((ent, idx) => {
              const iconHtml = ent.dir
                ? `<span style="color:var(--accent);display:inline-flex">${PV_ICONS.folder}</span>`
                : getFileBadgeHtml(ent.name, true);
              const sz = ent.dir ? "目录" : _formatBytes((ent._data && ent._data.uncompressedSize) || 0);
              return `<div class="pvZipRow ${ent.dir ? "dir" : ""}" data-zidx="${idx}">
                ${iconHtml}
                <span class="pvZipName">${_esc(ent.name)}</span>
                <span class="pvZipSize">${_esc(sz)}</span>
              </div>`;
            })
            .join("")}</div>`;
          body.querySelectorAll(".pvZipRow:not(.dir)").forEach((row) => {
            row.onclick = () => {
              const ent = entries[Number(row.dataset.zidx)];
              const childName = ent.name.split("/").pop() || ent.name;
              const childExt = (childName.split(".").pop() || "").toLowerCase();
              root.querySelector("#pvTitle").textContent = childName;
              setSub(`压缩包内文件 · ${ent.name}`);
              renderPreviewContent({
                fname: childName,
                ext: childExt,
                url: "",
                rawBufferPromise: () => ent.async("arraybuffer"),
                root,
                body,
                toolbar,
                setSub,
                onBackToZip: () => {
                  root.querySelector("#pvTitle").textContent = fname;
                  setSub(`ZIP · ${entries.filter((e) => !e.dir).length} 个文件 · ${_formatBytes(buf.byteLength)}`);
                  renderZipTree();
                },
              });
            };
          });
        };
        renderZipTree();
        return;
      }

      // 10. 旧版二进制 Office (.doc / .ppt / .rtf) 及其他不可直渲格式
      if (ext === "rtf") {
        const buf = await getBuffer();
        const raw = smartDecodeBytes(buf);
        const plain = raw
          .replace(/\{\\[^{}]+\}/g, "")
          .replace(/\\par[d]?/g, "\n")
          .replace(/\\[a-z]+-?\d*\s?/gi, "")
          .replace(/[{}]/g, "")
          .trim();
        body.innerHTML = `<div class="pvPaper"><pre style="white-space:pre-wrap;font-family:inherit;margin:0">${_esc(plain || "(未能提取文本)")}</pre></div>`;
        return;
      }

      const extraDesc = ["doc", "ppt"].includes(ext)
        ? `旧版二进制 Office 格式（.${_esc(ext)}）暂不支持浏览器原生直渲，请点击右上角「下载」或用本地办公应用打开查看。`
        : `该格式（.${_esc(ext)}）暂不支持在线渲染预览，可点击右上角「下载」查看。`;
      hint(
        extraDesc +
          (url
            ? `<br><a href="${url}&download=1" download="${_esc(fname)}" style="color:var(--accent)">点此直接下载 ${_esc(fname)}</a>`
            : "")
      );
    } catch (e) {
      hint(
        "预览失败：" +
          _esc(String((e && e.message) || e)) +
          (url
            ? `<br><a href="${url}&download=1" download="${_esc(fname)}" style="color:var(--accent)">点此下载原文件查看</a>`
            : "")
      );
    }
  }

  async function previewFile(encPath) {
    const path = decodeURIComponent(encPath);
    const fname = path.split(/[\\/]/).pop() || "文件";
    const ext = (fname.split(".").pop() || "").toLowerCase();
    const url = buildFileUrl(path);
    const root = ensurePreviewOverlay();
    const body = root.querySelector("#pvBody");
    const toolbar = root.querySelector("#pvToolbar");
    root.querySelector("#pvTitleIcon").innerHTML = getFileBadgeHtml(fname, true);
    root.querySelector("#pvTitle").textContent = fname;
    const subEl = root.querySelector("#pvSub");
    const setSub = (txt) => { if (subEl) subEl.textContent = txt || path; };
    setSub(path);

    const triggerDownload = () => {
      const a = document.createElement("a");
      a.href = url + "&download=1";
      a.download = fname;
      a.rel = "noopener";
      document.body.appendChild(a);
      a.click();
      a.remove();
    };

    const isDoc = ["docx", "doc", "pptx", "ppt", "xlsx", "xls", "pdf", "rtf"].includes(ext);
    getFileBlob(path).catch(() => {});

    const isIOS =
      /iPhone|iPad|iPod/.test(navigator.userAgent) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const wpsBtn = root.querySelector("#pvWps");
    const wpsModal = root.querySelector("#pvWpsModal");
    const wpsCancel = root.querySelector("#pvWpsCancel");
    const wpsProceed = root.querySelector("#pvWpsProceed");

    if (wpsBtn) {
      // Only show the dedicated WPS jump button on iOS where it launches WPS via system handoff;
      // on Android / Desktop, Download & system Share cover external app opening cleanly without duplication.
      if (isDoc && isIOS) {
        wpsBtn.style.display = "inline-flex";
        wpsBtn.onclick = () => {
          if (wpsModal) wpsModal.classList.add("show");
          else window.location.href = url;
        };
      } else {
        wpsBtn.style.display = "none";
      }
    }

    if (wpsCancel && wpsProceed && wpsModal) {
      wpsCancel.onclick = (e) => { e.stopPropagation(); wpsModal.classList.remove("show"); };
      wpsProceed.onclick = (e) => { e.stopPropagation(); wpsModal.classList.remove("show"); window.location.href = url; };
      wpsModal.onclick = (e) => { if (e.target === wpsModal) wpsModal.classList.remove("show"); };
    }

    const isTouchDevice =
      isIOS ||
      /Android|Mobile|HarmonyOS/i.test(navigator.userAgent) ||
      Boolean((navigator.maxTouchPoints || 0) > 0 && window.matchMedia && window.matchMedia("(pointer: coarse)").matches);
    const dlBtn = root.querySelector("#pvDownload");
    if (dlBtn) {
      dlBtn.style.display = "inline-flex";
      dlBtn.onclick = () => triggerDownload();
    }
    const shareBtn = root.querySelector("#pvShare");
    if (shareBtn) {
      if (navigator.share && isTouchDevice) {
        shareBtn.style.display = "inline-flex";
        shareBtn.onclick = () => shareFileDirectly(encPath);
      } else {
        shareBtn.style.display = "none";
      }
    }

    root.hidden = false;
    await renderPreviewContent({ fname, ext, url, rawBufferPromise: null, root, body, toolbar, setSub });
  }

  // 全局挂载，供各页面 msgHtml 与交互事件直接调用
  global.getFileIcon = getFileIcon;
  global.getFileBadgeHtml = getFileBadgeHtml;
  global.normLocalPath = normLocalPath;
  global.extractLocalFiles = extractLocalFiles;
  global.mergeMessageFiles = mergeMessageFiles;
  global.buildFileCardsHtml = buildFileCardsHtml;
  global.getFileBlob = getFileBlob;
  global.shareFileDirectly = shareFileDirectly;
  global.previewFile = previewFile;
  global.ensurePreviewOverlay = ensurePreviewOverlay;
})(window);
