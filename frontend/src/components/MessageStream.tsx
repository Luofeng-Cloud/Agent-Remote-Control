import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowDown, Check, ChevronDown, Copy, FileText, Image as ImageIcon } from 'lucide-react';
import type { AgentId, AgentMeta, ChatMessage, FileRef, PreviewTarget } from '../types';
import { enhanceCodeBlocks, formatRelativeTime, renderMarkdownHtml } from '../lib/markdown';
import { ExecutionTimeline, type TimelineStep } from './ExecutionTimeline';

interface MessageStreamProps {
  agent: AgentMeta | undefined;
  agentId: AgentId;
  messages: ChatMessage[];
  liveText: string;
  liveReasoning: string;
  isRunning: boolean;
  onPreviewFile: (target: PreviewTarget) => void;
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

function AssistantMarkdown({ content }: { content: string }) {
  const ref = useRef<HTMLDivElement | null>(null);
  const html = useMemo(() => renderMarkdownHtml(content), [content]);

  useEffect(() => {
    enhanceCodeBlocks(ref.current);
  }, [html]);

  return (
    <div
      ref={ref}
      className="prose"
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}

export function MessageStream({
  agent,
  messages,
  liveText,
  liveReasoning,
  isRunning,
  onPreviewFile,
}: MessageStreamProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const [copiedId, setCopiedId] = useState<string | number | null>(null);
  const stickBottomRef = useRef(true);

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
    const el = scrollRef.current;
    if (!el || !stickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [segments.length, liveText, liveReasoning, isRunning]);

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

  const copyMessage = (id: string | number, text: string) => {
    navigator.clipboard?.writeText(text).then(() => {
      setCopiedId(id);
      window.setTimeout(() => setCopiedId(null), 1500);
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

  const hasLiveOverlay =
    isRunning &&
    (liveText || liveReasoning) &&
    !messages.some((m) => m.streaming);

  return (
    <div className="stream-wrap" ref={scrollRef} onScroll={onScroll}>
      <div className="stream-inner">
        {segments.length === 0 && !hasLiveOverlay ? (
          <div className="empty-stage">
            <div className="empty-logo">
              <img src={agent?.icon || 'icon-192.png'} alt="" width={52} height={52} />
            </div>
            <h1 className="empty-title">{agent?.label || '远程工作台'}</h1>
            <p className="empty-sub">
              直接输入任务指令开始新会话，或在右侧工作区浏览代码改动与项目文件。
            </p>
          </div>
        ) : null}

        {segments.map((seg) => {
          if (seg.kind === 'user') {
            return (
              <div key={seg.key} className="msg-user-row">
                <div className="msg-user-bubble">
                  {seg.msg.content ? <div>{seg.msg.content}</div> : null}
                  {renderFiles(seg.msg.files)}
                </div>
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

              {msg.content ? <AssistantMarkdown content={msg.content} /> : null}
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
              <span style={{ color: 'var(--accent)' }}>正在输出...</span>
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
            {liveText ? <AssistantMarkdown content={liveText} /> : null}
          </article>
        ) : null}

        {isRunning && !hasLiveOverlay && !messages.some((m) => m.streaming) ? (
          <div className="msg-meta-bar" style={{ paddingTop: 4 }}>
            <span className="status-dot running" aria-hidden="true" />
            <span>正在处理任务...</span>
          </div>
        ) : null}
      </div>

      {showScrollBottom ? (
        <button type="button" className="scroll-bottom-btn" onClick={scrollToBottom}>
          <ArrowDown size={14} />
          <span>回到底部</span>
        </button>
      ) : null}
    </div>
  );
}
