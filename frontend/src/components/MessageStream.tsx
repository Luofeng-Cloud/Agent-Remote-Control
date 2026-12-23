import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowDown, Check, ChevronDown, Copy, FileText, Image as ImageIcon, PenLine, Undo2 } from 'lucide-react';
import type { AgentId, AgentMeta, BrandMeta, ChatMessage, FileRef, PreviewTarget } from '../types';
import { copyTextToClipboard, enhanceCodeBlocks, formatRelativeTime, renderMarkdownHtml } from '../lib/markdown';
import { buildFileUrl } from '../lib/api';
import { ExecutionTimeline, type TimelineStep } from './ExecutionTimeline';

interface MessageStreamProps {
  agent: AgentMeta | undefined;
  brand?: BrandMeta;
  agentId: AgentId;
  sessionId: string | null;
  loading?: boolean;
  messages: ChatMessage[];
  liveText: string;
  liveReasoning: string;
  isRunning: boolean;
  isExternalRunning?: boolean;
  onPreviewFile: (target: PreviewTarget) => void;
  onRestoreText?: (text: string) => void;
  onRewindMessage?: (msg: ChatMessage) => void;
  canRewind?: boolean;
  onCopied?: () => void;
}

type StreamSegment =
  | { kind: 'user'; key: string; msg: ChatMessage }
  | { kind: 'timeline'; key: string; steps: TimelineStep[] }
  | { kind: 'assistant'; key: string; msg: ChatMessage; steps: TimelineStep[] };

function formatToolSummary(raw: string): string {
  const line = (raw || '').trim().split(/\r?\n/)[0] || '';
  return line.slice(0, 90);
}

function toolCallsToSteps(msg: ChatMessage): TimelineStep[] {
  if (!Array.isArray(msg.tool_calls) || msg.tool_calls.length === 0) return [];
  return msg.tool_calls.map((tc, i) => {
    const argsStr =
      typeof tc.arguments === 'string'
        ? tc.arguments
        : tc.arguments
        ? JSON.stringify(tc.arguments, null, 2)
        : '';
    const body = [argsStr, tc.result || ''].filter(Boolean).join('\n\n');
    return {
      id: `${msg.id}-tc-${i}`,
      name: tc.name || 'tool',
      summary: formatToolSummary(argsStr || tc.result || ''),
      body,
    };
  });
}

const AssistantMarkdown = memo(function AssistantMarkdown({
  content,
  agentId,
  onPreviewFile,
}: {
  content: string;
  agentId: AgentId;
  onPreviewFile: (target: PreviewTarget) => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const html = useMemo(
    () =>
      renderMarkdownHtml(content, {
        resolveFileUrl: (absPath) => buildFileUrl(absPath, agentId, false),
      }),
    [content, agentId]
  );

  useEffect(() => {
    enhanceCodeBlocks(ref.current);
  }, [html]);

  return (
    <div
      ref={ref}
      className="prose"
      dangerouslySetInnerHTML={{ __html: html }}
      onClick={(e) => {
        const a = (e.target as HTMLElement | null)?.closest('a[data-local-file]');
        if (!a) return;
        e.preventDefault();
        const p = a.getAttribute('data-local-file') || '';
        if (!p) return;
        const name = p.split(/[\\/]/).filter(Boolean).pop() || p;
        const dot = name.lastIndexOf('.');
        const ext = dot > 0 ? name.slice(dot).toLowerCase() : '';
        onPreviewFile({ name, path: p, ext });
      }}
    />
  );
});

export const MessageStream = memo(function MessageStream({
  agent,
  brand,
  agentId,
  sessionId,
  loading = false,
  messages,
  liveText,
  liveReasoning,
  isRunning,
  isExternalRunning = false,
  onPreviewFile,
  onRestoreText,
  onRewindMessage,
  canRewind = false,
  onCopied,
}: MessageStreamProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const brandIcon = agent?.icon || brand?.icon || '';
  const brandLabel = agent?.label || brand?.label || '';
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const [copiedId, setCopiedId] = useState<string | number | null>(null);
  const copiedTimerRef = useRef<number | null>(null);
  const stickBottomRef = useRef(true);

  useEffect(() => {
    return () => {
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
        copiedTimerRef.current = null;
      }
    };
  }, []);

  const segments = useMemo<StreamSegment[]>(() => {
    const out: StreamSegment[] = [];
    let pendingTools: TimelineStep[] = [];

    const flushTools = (idxKey: string) => {
      if (pendingTools.length > 0) {
        out.push({ kind: 'timeline', key: `tl-${idxKey}`, steps: pendingTools });
        pendingTools = [];
      }
    };

    messages.forEach((m, i) => {
      if (m.role === 'tool') {
        pendingTools.push({
          id: `tool-${m.id}-${i}`,
          name: m.tool_name || 'tool',
          summary: formatToolSummary(m.content),
          body: m.content || '',
          isError: Boolean(m.is_error),
        });
        return;
      }

      if (m.role === 'user') {
        flushTools(String(i));
        out.push({ kind: 'user', key: `u-${m.id}-${i}`, msg: m });
        return;
      }

      const inlineSteps = toolCallsToSteps(m);
      const mergedSteps = [...pendingTools, ...inlineSteps];
      pendingTools = [];
      out.push({
        kind: 'assistant',
        key: `a-${m.id}-${i}`,
        msg: m,
        steps: mergedSteps,
      });
    });

    flushTools('tail');
    return out;
  }, [messages]);

  useEffect(() => {
    stickBottomRef.current = true;
    setShowScrollBottom(false);
  }, [agentId, sessionId]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !stickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
    const raf = window.requestAnimationFrame(() => {
      if (scrollRef.current && stickBottomRef.current) {
        scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
      }
    });
    return () => window.cancelAnimationFrame(raf);
  }, [agentId, sessionId, messages, liveText, liveReasoning, isRunning, isExternalRunning]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickBottomRef.current = dist < 96;
    setShowScrollBottom(dist > 220);
  };

  const scrollToBottom = () => {
    const el = scrollRef.current;
    if (!el) return;
    stickBottomRef.current = true;
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
  };

  const copyMessage = (key: string | number, text: string) => {
    void copyTextToClipboard(text).then((ok) => {
      if (!ok) return;
      setCopiedId(key);
      onCopied?.();
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = window.setTimeout(() => {
        copiedTimerRef.current = null;
        setCopiedId(null);
      }, 1500);
    });
  };

  const renderFiles = (files?: FileRef[]) => {
    if (!files || files.length === 0) return null;
    return (
      <div className="file-chip-row">
        {files.map((f, idx) => (
          <button
            key={`${f.path}-${idx}`}
            type="button"
            className="file-chip-btn"
            onClick={() => onPreviewFile({ name: f.name, path: f.path, ext: f.ext })}
          >
            {f.is_image ? <ImageIcon size={14} /> : <FileText size={14} />}
            <span className="file-chip-name mono">{f.name}</span>
          </button>
        ))}
      </div>
    );
  };

  const liveTrim = liveText.trim();
  const liveReasonTrim = liveReasoning.trim();
  let liveAlreadyPersisted = false;
  if (liveTrim || liveReasonTrim) {
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i];
      if (m.role === 'user') break;
      if (m.role === 'assistant') {
        const mc = (m.content || '').trim();
        const mr = (m.reasoning || '').trim();
        const textMatch =
          !liveTrim || (mc.length > 0 && (mc.includes(liveTrim) || liveTrim.includes(mc)));
        const reasonMatch =
          !liveReasonTrim ||
          (mr.length > 0 && (mr.includes(liveReasonTrim) || liveReasonTrim.includes(mr)));
        if (textMatch && reasonMatch) {
          liveAlreadyPersisted = true;
          break;
        }
      }
    }
  }
  const hasLiveOverlay =
    Boolean(liveTrim || liveReasonTrim) &&
    !messages.some((m) => m.streaming) &&
    !liveAlreadyPersisted;

  return (
    <div className="stream-shell">
      <div className="stream-wrap" ref={scrollRef} onScroll={onScroll}>
        <div className="stream-inner">
        {segments.length === 0 && !hasLiveOverlay && !isRunning ? (
          sessionId && loading ? (
            <div className="empty-stage">
              <p className="empty-sub">正在加载会话内容...</p>
            </div>
          ) : (
            <div className="empty-stage">
              <div className="empty-logo">
                {brandIcon ? <img src={brandIcon} alt="" width={52} height={52} /> : null}
              </div>
              <h1 className="empty-title">{brandLabel || '远程工作台'}</h1>
              <p className="empty-sub">
                直接输入任务指令开始新会话，或在右侧工作区浏览代码改动与项目文件。
              </p>
            </div>
          )
        ) : null}

        {segments.map((seg) => {
          if (seg.kind === 'user') {
            const userCopyKey = `user-${seg.msg.id}-${seg.key}`;
            return (
              <div key={seg.key} className="user-msg-wrap">
                <div className="msg-user-bubble">
                  {seg.msg.content ? <div>{seg.msg.content}</div> : null}
                  {renderFiles(seg.msg.files)}
                </div>
                {seg.msg.content ? (
                  <div className="user-msg-actions">
                    <button
                      type="button"
                      className="icon-btn"
                      title="复制消息"
                      aria-label="复制消息"
                      onClick={() => copyMessage(userCopyKey, seg.msg.content || '')}
                    >
                      {copiedId === userCopyKey ? <Check size={13} /> : <Copy size={13} />}
                    </button>
                    {onRestoreText ? (
                      <button
                        type="button"
                        className="icon-btn"
                        title="填回输入框编辑"
                        aria-label="填回输入框编辑"
                        onClick={() => onRestoreText(seg.msg.content || '')}
                      >
                        <PenLine size={13} />
                      </button>
                    ) : null}
                    {canRewind && !isRunning && !isExternalRunning && seg.msg.rewind_token && onRewindMessage ? (
                      <button
                        type="button"
                        className="icon-btn danger-hover"
                        title="撤回此条及后续对话"
                        aria-label="撤回此条及后续对话"
                        onClick={() => onRewindMessage(seg.msg)}
                      >
                        <Undo2 size={13} />
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            );
          }

          if (seg.kind === 'timeline') {
            return <ExecutionTimeline key={seg.key} steps={seg.steps} />;
          }

          const { msg, steps } = seg;
          return (
            <article key={seg.key} className="msg-assistant-block">
              <div className="msg-meta-bar">
                <span style={{ fontWeight: 600, color: 'var(--fg)' }}>
                  {agent?.short_name || agent?.label || 'Agent'}
                </span>
                {msg.timestamp ? <span>{formatRelativeTime(msg.timestamp)}</span> : null}
                {msg.streaming ? <span style={{ color: 'var(--accent)' }}>正在输出...</span> : null}
                {msg.content ? (
                  <div className="msg-meta-actions">
                    <button
                      type="button"
                      className="icon-btn"
                      title="复制回复"
                      aria-label="复制回复"
                      onClick={() => copyMessage(msg.id, msg.content)}
                    >
                      {copiedId === msg.id ? <Check size={14} /> : <Copy size={14} />}
                    </button>
                  </div>
                ) : null}
              </div>

              {msg.reasoning ? (
                <details className="reasoning-details">
                  <summary>
                    <ChevronDown size={14} />
                    <span>思考过程</span>
                  </summary>
                  <div className="reasoning-body">{msg.reasoning}</div>
                </details>
              ) : null}

              {steps.length > 0 ? <ExecutionTimeline steps={steps} /> : null}

              {msg.content ? <AssistantMarkdown content={msg.content} agentId={agentId} onPreviewFile={onPreviewFile} /> : null}
              {renderFiles(msg.files)}
            </article>
          );
        })}

        {hasLiveOverlay ? (
          <article className="msg-assistant-block">
            <div className="msg-meta-bar">
              <span style={{ fontWeight: 600, color: 'var(--fg)' }}>
                {agent?.short_name || agent?.label || 'Agent'}
              </span>
              {isRunning ? <span style={{ color: 'var(--accent)' }}>正在输出...</span> : null}
            </div>
            {liveReasoning ? (
              <details className="reasoning-details" open>
                <summary>
                  <ChevronDown size={14} />
                  <span>思考过程</span>
                </summary>
                <div className="reasoning-body">{liveReasoning}</div>
              </details>
            ) : null}
            {liveText ? <AssistantMarkdown content={liveText} agentId={agentId} onPreviewFile={onPreviewFile} /> : null}
          </article>
        ) : null}

        {(isRunning || isExternalRunning) && !hasLiveOverlay && !messages.some((m) => m.streaming) ? (
          <div className="msg-meta-bar" style={{ paddingTop: 4 }}>
            <span className="status-dot running" aria-hidden="true" />
            <span>{isRunning ? '正在处理任务...' : '本地端运行中...'}</span>
          </div>
        ) : null}
        </div>
      </div>

      {showScrollBottom ? (
        <button type="button" className="scroll-bottom-btn" onClick={scrollToBottom}>
          <ArrowDown size={14} />
          <span>回到底部</span>
        </button>
      ) : null}
    </div>
  );
});
