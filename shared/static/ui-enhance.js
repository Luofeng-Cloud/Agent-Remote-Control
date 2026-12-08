/* ==========================================================================
   Agent Remote Control - Shared UI Enhancement Kit
   SVG Icons, Smart Tool/Diff/Terminal Renderer, Syntax Highlighting, FAB
   ========================================================================== */
(function (global) {
  "use strict";

  const UI_BUILD = "20261208e";

  // Crisp stroke SVG icon library
  const ICONS = {
    sun: '<svg class="ui-ico" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>',
    moon: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>',
    logout: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>',
    search: '<svg class="ui-ico sm" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
    x: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    back: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></svg>',
    edit: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>',
    more: '<svg class="ui-ico" viewBox="0 0 24 24"><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="5" cy="12" r="1.4" fill="currentColor" stroke="none"/></svg>',
    plus: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    send: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="M12 19V5m0 0-6 6m6-6 6 6"/></svg>',
    stop: '<svg class="ui-ico xs" viewBox="0 0 24 24"><rect x="5" y="5" width="14" height="14" rx="2.5" fill="currentColor" stroke="none"/></svg>',
    chevronDown: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>',
    arrowDown: '<svg class="ui-ico" viewBox="0 0 24 24"><path d="M12 5v14m0 0-6-6m6 6 6-6"/></svg>',
    copy: '<svg class="ui-ico xs" viewBox="0 0 24 24"><rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>',
    check: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
    sparkle: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M12 3l1.9 5.3L19 10l-5.1 1.7L12 17l-1.9-5.3L5 10l5.1-1.7L12 3Z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8L19 15Z"/></svg>',
    terminal: '<svg class="ui-ico sm" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>',
    diff: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M12 3v14M5 10h14M5 21h14"/></svg>',
    wrench: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76Z"/></svg>',
    folder: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg>',
    msg: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
    pin: '<svg class="ui-ico xs" viewBox="0 0 24 24"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16h14v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>',
    archive: '<svg class="ui-ico sm" viewBox="0 0 24 24"><rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/></svg>',
    file: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/></svg>',
    download: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    share: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><polyline points="16 6 12 2 8 6"/><line x1="12" y1="2" x2="12" y2="15"/></svg>',
    extOpen: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>',
    loader: '<svg class="ui-ico sm ui-spin" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
    warn: '<svg class="ui-ico sm" viewBox="0 0 24 24"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>',
  };

  function icon(name) {
    return ICONS[name] || "";
  }

  function esc(s) {
    if (typeof global.escapeHtml === "function") return global.escapeHtml(s);
    return String(s || "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );
  }

  function apiBase() {
    const raw = typeof global.API_BASE === "string"
      ? global.API_BASE
      : location.pathname.replace(/\/(index\.html)?$/, "/");
    return raw.endsWith("/") ? raw : raw + "/";
  }

  // ---------- Highlight.js theme & lazy loader ----------
  let _hljsPromise = null;
  function syncHljsTheme() {
    const isLight = document.documentElement.dataset.theme === "light";
    const base = apiBase().replace(/\/$/, "");
    const href = base + "/static/" + (isLight ? "hljs-github.min.css" : "hljs-github-dark.min.css") + "?v=" + UI_BUILD;
    let link = document.getElementById("uiHljsThemeCss");
    if (!link) {
      link = document.createElement("link");
      link.id = "uiHljsThemeCss";
      link.rel = "stylesheet";
      document.head.appendChild(link);
    }
    if (link.getAttribute("data-src") !== href) {
      link.setAttribute("data-src", href);
      link.href = href;
    }
  }

  function ensureHljs() {
    if (global.hljs) return Promise.resolve(global.hljs);
    if (_hljsPromise) return _hljsPromise;
    _hljsPromise = new Promise((resolve) => {
      const s = document.createElement("script");
      const base = apiBase().replace(/\/$/, "");
      s.src = base + "/static/highlight.min.js?v=" + UI_BUILD;
      s.async = true;
      s.onload = () => resolve(global.hljs || null);
      s.onerror = () => resolve(null);
      document.head.appendChild(s);
    });
    return _hljsPromise;
  }

  // ---------- Theme buttons update (SVG icons) ----------
  function updateThemeButtons(isLight) {
    const homeBtn = document.getElementById("themeBtnHome");
    const chatBtn = document.getElementById("themeBtnChat");
    if (homeBtn) {
      homeBtn.innerHTML = isLight
        ? `${icon("moon")}<span>暗色</span>`
        : `${icon("sun")}<span>亮色</span>`;
      homeBtn.title = isLight ? "切换到暗色主题" : "切换到明亮主题";
    }
    if (chatBtn) {
      chatBtn.innerHTML = isLight ? icon("moon") : icon("sun");
      chatBtn.title = isLight ? "切换到暗色主题" : "切换到明亮主题";
    }
    syncHljsTheme();
  }

  // ---------- Smart Tool Output Parser & Formatter ----------
  function renderDiffHtml(diffText) {
    const lines = String(diffText || "").replace(/\r\n/g, "\n").split("\n");
    return `<div class="toolDiff">${lines.map((line) => {
      let cls = "ctx";
      if (line.startsWith("@@")) cls = "hunk";
      else if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
      else if (line.startsWith("+")) cls = "add";
      else if (line.startsWith("-")) cls = "del";
      return `<div class="diffLine ${cls}">${esc(line) || " "}</div>`;
    }).join("")}</div>`;
  }

  function extractDiffTarget(diffText) {
    const m = String(diffText || "").match(/^\+\+\+\s+(?:b\/)?(.+)$/m) ||
              String(diffText || "").match(/^---\s+(?:a\/)?(.+)$/m);
    if (!m) return "";
    const p = m[1].trim();
    const parts = p.split(/[\\/]/);
    return parts[parts.length - 1] || p;
  }

  function firstSummaryLine(text) {
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n")
      .map((l) => l.trim()).filter(Boolean);
    if (!lines.length) return "(空输出)";
    const first = lines[0];
    const extra = lines.length > 1 ? ` (+${lines.length - 1} 行)` : "";
    return (first.length > 72 ? first.slice(0, 72) + "…" : first) + extra;
  }

  function parseToolPayload(toolName, rawText) {
    const raw = String(rawText || "");
    const tName = String(toolName || "tool");
    const lowerName = tName.toLowerCase();
    let parsed = null;
    const trimmed = raw.trim();
    if ((trimmed.startsWith("{") && trimmed.endsWith("}")) || (trimmed.startsWith("[") && trimmed.endsWith("]"))) {
      try { parsed = JSON.parse(trimmed); } catch (_) {}
    }

    // 1. JSON Object handling
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const hasDiff = typeof parsed.diff === "string" && parsed.diff.trim().length > 0;
      const hasTerm = ("output" in parsed) || ("stdout" in parsed) || ("stderr" in parsed) || ("exit_code" in parsed);

      // 1a. Patch / Diff JSON
      if (hasDiff) {
        const ok = parsed.success !== false && !parsed.error;
        const target = extractDiffTarget(parsed.diff) || parsed.path || parsed.file || "";
        const note = typeof parsed.note === "string" ? parsed.note : "";
        const errText = parsed.error ? String(parsed.error) : "";
        const statusCls = ok ? "ok" : "err";
        const statusLabel = ok ? "已应用" : "失败";
        const bodyHtml =
          `<div class="toolCardTools">` +
          `<span class="toolCardMetaText">${esc(target || "差异预览")}</span>` +
          `<button type="button" class="copyCodeBtn toolCopyBtn" data-copy-target="diff">${icon("copy")}<span>复制</span></button>` +
          `</div>` +
          (note ? `<div class="toolNoteBanner">${esc(note)}</div>` : "") +
          (errText ? `<div class="toolErrBanner">${esc(errText)}</div>` : "") +
          renderDiffHtml(parsed.diff);
        return {
          statusCls,
          statusLabel,
          ico: icon("diff"),
          summary: target ? target : firstSummaryLine(parsed.diff),
          bodyHtml,
          copyText: parsed.diff,
        };
      }

      // 1b. Terminal / Command JSON
      if (hasTerm) {
        const out = [parsed.output, parsed.stdout].filter((v) => typeof v === "string" && v.length > 0).join("\n");
        const errOut = [parsed.stderr, parsed.error].filter((v) => typeof v === "string" && v.length > 0).join("\n");
        const exitCode = typeof parsed.exit_code === "number" ? parsed.exit_code : null;
        let statusCls = "ok";
        let statusLabel = "完成";
        if (exitCode !== null) {
          if (exitCode === 0) { statusCls = "ok"; statusLabel = "exit 0"; }
          else if (exitCode === 130) { statusCls = "warn"; statusLabel = "exit 130"; }
          else { statusCls = "err"; statusLabel = "exit " + exitCode; }
        } else if (errOut || parsed.success === false) {
          statusCls = "err";
          statusLabel = "错误";
        }
        const combined = out || errOut || "(无输出)";
        const copyVal = [out, errOut].filter(Boolean).join("\n");
        const lineCnt = combined.replace(/\r\n/g, "\n").split("\n").length;
        const bodyHtml =
          `<div class="toolCardTools">` +
          `<span class="toolCardMetaText">${lineCnt} 行输出</span>` +
          `<button type="button" class="copyCodeBtn toolCopyBtn">${icon("copy")}<span>复制</span></button>` +
          `</div>` +
          (errOut && out ? `<div class="toolErrBanner">${esc(errOut)}</div>` : "") +
          `<pre class="toolPre">${esc(out || errOut || "(无输出)")}</pre>`;
        return {
          statusCls,
          statusLabel,
          ico: icon("terminal"),
          summary: firstSummaryLine(combined),
          bodyHtml,
          copyText: copyVal,
        };
      }

      // 1c. Generic structured JSON (read_file, search, etc.)
      const isErr = parsed.success === false || parsed.ok === false || Boolean(parsed.error);
      const statusCls = isErr ? "err" : (parsed.success === true || parsed.ok === true ? "ok" : "info");
      const statusLabel = isErr ? "失败" : (statusCls === "ok" ? "成功" : "JSON");
      const summaryParts = [];
      if (parsed.path || parsed.file) summaryParts.push(String(parsed.path || parsed.file).split(/[\\/]/).pop());
      if (parsed.message) summaryParts.push(String(parsed.message));
      if (parsed.error) summaryParts.push(String(parsed.error));
      if (!summaryParts.length) {
        const keys = Object.keys(parsed).slice(0, 4).join(", ");
        summaryParts.push(keys ? `{ ${keys} }` : "{}");
      }
      const pretty = JSON.stringify(parsed, null, 2);
      const bodyHtml =
        `<div class="toolCardTools">` +
        `<span class="toolCardMetaText">JSON · ${pretty.split("\n").length} 行</span>` +
        `<button type="button" class="copyCodeBtn toolCopyBtn">${icon("copy")}<span>复制</span></button>` +
        `</div>` +
        `<pre class="toolPre">${esc(pretty)}</pre>`;
      return {
        statusCls,
        statusLabel,
        ico: lowerName.includes("term") || lowerName.includes("bash") || lowerName.includes("shell") ? icon("terminal") : icon("wrench"),
        summary: summaryParts.join(" · "),
        bodyHtml,
        copyText: pretty,
      };
    }

    // 2. Raw unified diff text
    if (/^---\s+.+\n\+\+\+\s+.+\n@@/m.test(raw)) {
      const target = extractDiffTarget(raw);
      return {
        statusCls: "info",
        statusLabel: "Diff",
        ico: icon("diff"),
        summary: target || firstSummaryLine(raw),
        bodyHtml:
          `<div class="toolCardTools">` +
          `<span class="toolCardMetaText">${esc(target || "差异内容")}</span>` +
          `<button type="button" class="copyCodeBtn toolCopyBtn">${icon("copy")}<span>复制</span></button>` +
          `</div>` +
          renderDiffHtml(raw),
        copyText: raw,
      };
    }

    // 3. Plain text tool output
    const isTerm = /term|bash|shell|cmd|exec|run/i.test(lowerName);
    const hasErr = /\b(error|exception|traceback|failed)\b/i.test(raw.slice(0, 300));
    const lineCnt = raw ? raw.replace(/\r\n/g, "\n").split("\n").length : 0;
    return {
      statusCls: hasErr ? "err" : "info",
      statusLabel: hasErr ? "异常" : `${lineCnt} 行`,
      ico: isTerm ? icon("terminal") : icon("wrench"),
      summary: firstSummaryLine(raw),
      bodyHtml:
        `<div class="toolCardTools">` +
        `<span class="toolCardMetaText">${lineCnt} 行输出</span>` +
        `<button type="button" class="copyCodeBtn toolCopyBtn">${icon("copy")}<span>复制</span></button>` +
        `</div>` +
        `<pre class="toolPre">${esc(raw || "(无输出)")}</pre>`,
      copyText: raw,
    };
  }

  function renderToolMessage(m, fmtTimeFn, opts) {
    opts = opts || {};
    const rawAll = String(m.content || "");
    const maxLen = opts.full ? rawAll.length : 12000;
    const isLong = !opts.full && (m.truncated || rawAll.length > 12000);
    const sample = rawAll.slice(0, maxLen);
    const info = parseToolPayload(m.tool_name || "工具", sample);
    const safeId = esc(String(m.id));
    const timeStr = (m.timestamp && typeof fmtTimeFn === "function") ? fmtTimeFn(m.timestamp) : "";
    const openAttr = opts.open ? " open" : "";
    const expander = isLong
      ? `<div class="expander" data-id="${safeId}" data-role="tool">展开全部输出…</div>`
      : "";
    return `<details class="toolCard ${info.statusCls}" data-copy-raw="${esc(info.copyText || sample)}"${openAttr}>
      <summary class="toolCardHead">
        <span class="toolCardIco">${info.ico}</span>
        <span class="toolCardName">${esc(m.tool_name || "工具")}</span>
        <span class="toolStatusPill ${info.statusCls}">${esc(info.statusLabel)}</span>
        <span class="toolCardSummary">${esc(info.summary)}</span>
        ${timeStr ? `<span class="toolCardTime">${esc(timeStr)}</span>` : ""}
        <span class="toolCardCaret">${icon("chevronDown")}</span>
      </summary>
      <div class="toolCardBody">${info.bodyHtml}</div>
    </details>${expander}`;
  }

  function renderReasoningBlock(reasoning) {
    if (!reasoning) return "";
    const len = String(reasoning).trim().length;
    return `<details class="reasoningWrap">
      <summary class="reasoningSummary">
        <span class="reasoningIco">${icon("sparkle")}</span>
        <span>思考过程</span>
        <span class="reasoningMeta">${len} 字</span>
        <span class="reasoningCaret">${icon("chevronDown")}</span>
      </summary>
      <div class="reasoningBody">${esc(reasoning)}</div>
    </details>`;
  }

  function renderToolChip(tc) {
    const label = tc && tc.summary ? `${tc.name}: ${tc.summary}` : (tc && tc.name ? tc.name : "tool");
    return `<span class="toolchip" title="${esc(label)}">${icon("wrench")}<span>${esc(label)}</span></span>`;
  }

  function renderWhoBar(role, name, timeStr, logoSrc, canCopy) {
    const avatar = role === "assistant" && logoSrc
      ? `<img class="whoAvatar" src="${esc(logoSrc)}" alt="">`
      : "";
    const copyBtn = canCopy
      ? `<button type="button" class="msgCopyBtn" title="复制内容">${icon("copy")}</button>`
      : "";
    return `<div class="who">${avatar}<span class="whoName">${esc(name)}</span>${timeStr ? `<span class="whoTime">${esc(timeStr)}</span>` : ""}${copyBtn}</div>`;
  }

  // ---------- Enhanced Code Blocks (Language Header + Highlight + Copy) ----------
  function doCopy(text) {
    if (typeof global.copyText === "function") return global.copyText(text);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
    }
    return Promise.resolve(false);
  }

  function enhanceCodeBlocks(container) {
    const root = container || document;
    const pres = root.querySelectorAll(".bubble pre, .pvMdPaper pre");
    let needHljs = false;

    pres.forEach((pre) => {
      if (pre.classList.contains("toolPre") || pre.classList.contains("pvText")) return;
      if (pre.querySelector(".codeHeader")) return;

      const codeEl = pre.querySelector("code");
      let lang = "";
      if (codeEl && codeEl.className) {
        const m = codeEl.className.match(/language-([a-z0-9_+-]+)/i);
        if (m) lang = m[1];
      }
      if (codeEl) needHljs = true;

      pre.classList.add("hasCodeHeader");
      const oldBtn = pre.querySelector(".copyCodeBtn");
      if (oldBtn) oldBtn.remove();

      const header = document.createElement("div");
      header.className = "codeHeader";
      header.innerHTML = `<span class="codeLang">${esc(lang || "code")}</span>`;

      const btn = document.createElement("button");
      btn.className = "copyCodeBtn";
      btn.type = "button";
      btn.title = "复制代码";
      btn.innerHTML = `${icon("copy")}<span>复制</span>`;
      btn.onclick = async (e) => {
        e.stopPropagation();
        const text = codeEl ? codeEl.innerText : pre.innerText;
        const ok = await doCopy(text);
        if (ok) {
          btn.innerHTML = `${icon("check")}<span>已复制</span>`;
          btn.classList.add("copied");
          setTimeout(() => {
            btn.innerHTML = `${icon("copy")}<span>复制</span>`;
            btn.classList.remove("copied");
          }, 1800);
        }
      };
      header.appendChild(btn);
      pre.insertBefore(header, pre.firstChild);
    });

    if (needHljs) {
      syncHljsTheme();
      ensureHljs().then((hljs) => {
        if (!hljs) return;
        root.querySelectorAll(".bubble pre code, .pvMdPaper pre code").forEach((el) => {
          if (el.dataset.highlighted) return;
          if ((el.textContent || "").length > 60000) return;
          try {
            hljs.highlightElement(el);
            el.dataset.highlighted = "1";
          } catch (_) {}
        });
      });
    }
  }

  // ---------- Shared Viewport Sync (iOS Standalone PWA Fix + Safe Android/Tablet/Desktop Support) ----------
  let _lastAppH = 0;
  function isIOSDevice() {
    const nav = global.navigator;
    if (!nav) return false;
    if (nav.standalone === true) return true;
    const ua = nav.userAgent || "";
    if (/iPhone|iPad|iPod/i.test(ua)) return true;
    return nav.platform === "MacIntel" && (nav.maxTouchPoints || 0) > 1;
  }

  function isStandaloneMode() {
    if (global.navigator && global.navigator.standalone === true) return true;
    if (global.matchMedia) {
      return (
        global.matchMedia("(display-mode: standalone)").matches ||
        global.matchMedia("(display-mode: fullscreen)").matches
      );
    }
    return false;
  }

  function getStandalonePhysicalSize() {
    const sw = (global.screen && global.screen.width) || 0;
    const sh = (global.screen && global.screen.height) || 0;
    if (!sw || !sh) return null;
    const isLandscape = Boolean(
      (global.matchMedia && global.matchMedia("(orientation: landscape)").matches) ||
      (!global.matchMedia && global.innerWidth > global.innerHeight)
    );
    return {
      w: isLandscape ? Math.max(sw, sh) : Math.min(sw, sh),
      h: isLandscape ? Math.min(sw, sh) : Math.max(sw, sh),
    };
  }

  // Apply iOS standalone class synchronously in <head> before first paint to avoid flash
  if (document.documentElement) {
    document.documentElement.classList.toggle("is-ios-standalone", isStandaloneMode() && isIOSDevice());
  }

  function syncViewport(onKeyboardOpen) {
    const vv = global.visualViewport;
    const docEl = document.documentElement;
    const standalone = isStandaloneMode();
    const iosStandalone = standalone && isIOSDevice();
    docEl.classList.toggle("is-standalone", standalone);
    docEl.classList.toggle("is-ios-standalone", iosStandalone);

    const innerW = global.innerWidth || 0;
    const innerH = global.innerHeight || 0;
    const vvH = vv ? vv.height : innerH;
    const vvTop = vv ? (vv.offsetTop || 0) : 0;

    let kbOpen = false;
    let curH = vvH || innerH;

    // Strictly gate physical screen.height override to iOS Standalone PWA (black-translucent WebKit chin bug).
    // On Android/Windows/macOS PWAs, screen.height includes system nav/task bars and innerHeight is already exact.
    const phys = iosStandalone ? getStandalonePhysicalSize() : null;
    const isFullWidthIOSStandalone = Boolean(phys && phys.w > 0 && Math.abs(innerW - phys.w) <= 12);

    if (isFullWidthIOSStandalone) {
      docEl.style.setProperty("--root-h", Math.round(phys.h) + "px");
      kbOpen = Boolean(phys.h - vvH > 140);
      if (kbOpen) {
        curH = Math.round(vvH);
        docEl.style.setProperty("--app-h", curH + "px");
        docEl.style.setProperty("--app-top", Math.round(vvTop) + "px");
      } else {
        curH = Math.round(phys.h);
        docEl.style.setProperty("--app-h", curH + "px");
        docEl.style.setProperty("--app-top", "0px");
      }
    } else {
      docEl.style.removeProperty("--root-h");
      kbOpen = Boolean(vv && innerH - vvH > 120);
      if (kbOpen) {
        curH = Math.round(vvH);
        docEl.style.setProperty("--app-h", curH + "px");
        docEl.style.setProperty("--app-top", Math.round(vvTop) + "px");
      } else {
        curH = innerH;
        docEl.style.removeProperty("--app-h");
        docEl.style.setProperty("--app-top", "0px");
      }
    }

    docEl.classList.toggle("kb-open", kbOpen);
    if (_lastAppH > 0 && _lastAppH - curH > 120 && typeof onKeyboardOpen === "function") {
      onKeyboardOpen();
    }
    _lastAppH = curH;
  }

  function positionPopover(popoverEl, anchorEl) {
    if (!popoverEl || !anchorEl) return;
    const r = anchorEl.getBoundingClientRect();
    const vv = global.visualViewport;
    const vLeft = vv ? vv.offsetLeft : 0;
    const vTop = vv ? vv.offsetTop : 0;
    const vW = vv ? vv.width : global.innerWidth;
    const iosStandalone = isStandaloneMode() && isIOSDevice();
    const phys = iosStandalone ? getStandalonePhysicalSize() : null;
    const fullH = (phys && Math.abs((global.innerWidth || 0) - phys.w) <= 12)
      ? phys.h
      : Math.max(document.documentElement.clientHeight || 0, global.innerHeight || 0);
    const vH = vv && fullH - vv.height > 140 ? vv.height : fullH;
    popoverEl.style.maxHeight = Math.min(520, Math.max(220, vH - 24)) + "px";
    const w = popoverEl.offsetWidth;
    const h = popoverEl.offsetHeight;
    const left = Math.min(Math.max(vLeft + 8, r.left), vLeft + vW - w - 8);
    let top = r.top - h - 10;
    if (top < vTop + 8) top = Math.min(r.bottom + 10, vTop + vH - h - 8);
    if (top < vTop + 8) top = vTop + 8;
    popoverEl.style.left = Math.round(left) + "px";
    popoverEl.style.top = Math.round(top) + "px";
  }

  function shouldEnterSend() {
    if (global.matchMedia) {
      if (global.matchMedia("(pointer: fine)").matches) return true;
      if (global.matchMedia("(pointer: coarse)").matches) return false;
    }
    return !((global.navigator && global.navigator.maxTouchPoints > 0) && (global.innerWidth || 0) <= 1024);
  }

  function syncComposerPlaceholders(appLabel) {
    const enterSend = shouldEnterSend();
    const homeInput = document.getElementById("homeInput");
    const msgInput = document.getElementById("msgInput");
    if (homeInput) {
      homeInput.placeholder = enterSend ? "输入内容，直接新建会话…（Enter 发送）" : "输入内容，直接新建会话…";
    }
    if (msgInput && appLabel) {
      msgInput.placeholder = enterSend ? `给 ${appLabel} 发消息…（Enter 发送）` : `给 ${appLabel} 发消息…`;
    }
  }

  // ---------- Global Delegated Handlers & Widgets ----------
  function initUIWidgets() {
    // 1. Tool card copy button & message copy button delegation
    document.addEventListener("click", async (e) => {
      const toolCopy = e.target.closest && e.target.closest(".toolCopyBtn");
      if (toolCopy) {
        e.preventDefault();
        e.stopPropagation();
        const card = toolCopy.closest(".toolCard");
        const raw = card ? (card.getAttribute("data-copy-raw") || "") : "";
        const ok = await doCopy(raw);
        if (ok) {
          toolCopy.innerHTML = `${icon("check")}<span>已复制</span>`;
          toolCopy.classList.add("copied");
          setTimeout(() => {
            toolCopy.innerHTML = `${icon("copy")}<span>复制</span>`;
            toolCopy.classList.remove("copied");
          }, 1800);
        }
        return;
      }

      const msgCopy = e.target.closest && e.target.closest(".msgCopyBtn");
      if (msgCopy) {
        e.preventDefault();
        e.stopPropagation();
        const msgEl = msgCopy.closest(".msg");
        const body = msgEl && (msgEl.querySelector(".msgBody") || msgEl.querySelector(".bubble"));
        const text = body ? body.innerText : "";
        if (!text) return;
        const ok = await doCopy(text);
        if (ok) {
          msgCopy.innerHTML = icon("check");
          msgCopy.classList.add("copied");
          setTimeout(() => {
            msgCopy.innerHTML = icon("copy");
            msgCopy.classList.remove("copied");
          }, 1600);
        }
      }
    });

    // 2. Search clear button
    const searchInput = document.getElementById("searchInput");
    const searchClear = document.getElementById("searchClear");
    if (searchInput && searchClear) {
      const syncClear = () => searchClear.classList.toggle("show", Boolean(searchInput.value));
      searchInput.addEventListener("input", syncClear);
      searchClear.onclick = () => {
        searchInput.value = "";
        syncClear();
        searchInput.dispatchEvent(new Event("input", { bubbles: true }));
        searchInput.focus();
      };
      syncClear();
    }

    // 3. Scroll-to-bottom floating action button
    const chatWrap = document.getElementById("chatWrap");
    const msgsEl = document.getElementById("msgs");
    if (chatWrap && msgsEl && !document.getElementById("scrollBottomBtn")) {
      const fab = document.createElement("button");
      fab.id = "scrollBottomBtn";
      fab.type = "button";
      fab.title = "回到底部";
      fab.innerHTML = icon("arrowDown");
      chatWrap.appendChild(fab);

      const updateFab = () => {
        const hidden = msgsEl.style.display === "none";
        const dist = msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight;
        fab.classList.toggle("show", !hidden && dist > 220);
      };
      msgsEl.addEventListener("scroll", updateFab, { passive: true });
      fab.onclick = () => {
        msgsEl.scrollTo({ top: msgsEl.scrollHeight, behavior: "smooth" });
      };
      // Also refresh visibility when messages change
      const mo = new MutationObserver(() => requestAnimationFrame(updateFab));
      const listEl = document.getElementById("msgList");
      if (listEl) mo.observe(listEl, { childList: true });
      const headMo = new MutationObserver(() => requestAnimationFrame(updateFab));
      headMo.observe(msgsEl, { attributes: true, attributeFilter: ["style"] });
    }

    // 4. Initial theme button & hljs sync
    const isLight = document.documentElement.dataset.theme === "light";
    updateThemeButtons(isLight);

    // 5. Initial viewport sync & PWA Service Worker auto-update/reload on foreground resume
    syncViewport();
    setTimeout(() => syncViewport(), 120);
    if ("serviceWorker" in navigator) {
      const hadController = Boolean(navigator.serviceWorker.controller);
      let reloadedForSw = false;
      navigator.serviceWorker.addEventListener("controllerchange", () => {
        if (!hadController || reloadedForSw) return;
        reloadedForSw = true;
        global.location.reload();
      });
      const checkSwUpdate = () => {
        navigator.serviceWorker.getRegistration().then((reg) => {
          if (reg) reg.update().catch(() => {});
        }).catch(() => {});
      };
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") {
          syncViewport();
          checkSwUpdate();
        }
      });
      global.addEventListener("pageshow", () => {
        syncViewport();
        checkSwUpdate();
      });
    } else {
      global.addEventListener("pageshow", () => syncViewport());
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initUIWidgets);
  } else {
    initUIWidgets();
  }

  global.UIKit = {
    build: UI_BUILD,
    icon,
    updateThemeButtons,
    syncHljsTheme,
    syncViewport,
    positionPopover,
    shouldEnterSend,
    syncComposerPlaceholders,
    renderToolMessage,
    renderReasoningBlock,
    renderToolChip,
    renderWhoBar,
    enhanceCodeBlocks,
  };
})(window);
