import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from 'react';
import { ArrowUp, FileText, GitFork, Paperclip, Pause, Play, Square, Undo2, X } from 'lucide-react';
import type {
  AgentId,
  AgentMeta,
  EffortOption,
  ForkContextPayload,
  ModelGroup,
  PendingAttachment,
  QueuedMessage,
  SessionQueueState,
  WorkspaceOption,
} from '../types';
import { api, buildFileUrl, UnauthorizedError } from '../lib/api';
import { isMobileViewport, isTouchPrimaryDevice } from '../lib/iosViewport';

export interface RestoreDraftPayload {
  seq: number;
  text: string;
  attachments?: PendingAttachment[];
  mode?: 'append' | 'replace';
}

interface ComposerProps {
  agentId: AgentId;
  agent: AgentMeta | undefined;
  isNewSession: boolean;
  sessionId: string | null;
  isRunning: boolean;
  isExternalRunning?: boolean;
  modelGroups: ModelGroup[];
  selectedModel: string;
  effortOptions: EffortOption[];
  selectedEffort: string;
  selectedPermission: string;
  workspaces: WorkspaceOption[];
  selectedWorkspace: string;
  queue: SessionQueueState;
  restoreDraft: RestoreDraftPayload | null;
  forkContext?: ForkContextPayload | null;
  onClearForkContext?: () => void;
  onModelChange: (m: string) => void;
  onEffortChange: (e: string) => void;
  onPermissionChange: (p: string) => void;
  onWorkspaceChange: (w: string) => void;
  onSend: (text: string, attachments: PendingAttachment[]) => Promise<void>;
  onEnqueue: (text: string, attachments: PendingAttachment[]) => Promise<void>;
  onRemoveQueueItem: (item: QueuedMessage, restore: boolean) => Promise<void>;
  onPrioritizeQueueItem: (itemId: string) => Promise<void>;
  onSendNowQueueItem: (itemId: string) => Promise<void>;
  onPauseQueue: () => Promise<void>;
  onResumeQueue: () => Promise<void>;
  onClearQueue: () => Promise<void>;
  onDismissError?: () => void;
  onRetryLast?: () => Promise<void> | void;
  canRetryLast?: boolean;
  onPreviewAttachment?: (att: PendingAttachment) => void;
  onAbort: () => void;
  externalError?: string;
}

function draftStorageKey(agentId: AgentId, sid: string | null): string {
  return `arc2-draft:${agentId}:${sid || 'new'}`;
}

function readDraft(key: string): string {
  try {
    return localStorage.getItem(key) || '';
  } catch {
    return '';
  }
}

function persistDraft(key: string, value: string): void {
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {
    // ignore storage errors
  }
}

export function Composer({
  agentId,
  agent,
  isNewSession,
  sessionId,
  isRunning,
  isExternalRunning = false,
  modelGroups,
  selectedModel,
  effortOptions,
  selectedEffort,
  selectedPermission,
  workspaces,
  selectedWorkspace,
  queue,
  restoreDraft,
  forkContext = null,
  onClearForkContext,
  onModelChange,
  onEffortChange,
  onPermissionChange,
  onWorkspaceChange,
  onSend,
  onEnqueue,
  onRemoveQueueItem,
  onPrioritizeQueueItem,
  onSendNowQueueItem,
  onPauseQueue,
  onResumeQueue,
  onClearQueue,
  onDismissError,
  onRetryLast,
  canRetryLast = false,
  onPreviewAttachment,
  onAbort,
  externalError,
}: ComposerProps) {
  const [text, setText] = useState('');
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [uploadingState, setUploadingState] = useState<{ key: string; seq: number } | null>(null);
  const [sendingState, setSendingState] = useState<{ key: string; seq: number } | null>(null);
  const [errMsg, setErrMsg] = useState('');
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const taRef = useRef<HTMLTextAreaElement | null>(null);
  const draftKey = draftStorageKey(agentId, sessionId);
  const draftKeyRef = useRef<string>(draftKey);
  draftKeyRef.current = draftKey;
  const textRef = useRef(text);
  textRef.current = text;
  const lastRestoreSeqRef = useRef(0);
  const uploadSeqRef = useRef(0);
  const sendSeqRef = useRef(0);

  const uploading = uploadingState?.key === draftKey;
  const sending = sendingState?.key === draftKey;

  const canUploadFile = agent?.capabilities.upload_file !== false;
  const canUploadImage = agent?.capabilities.upload_image !== false;
  const canUploadAny = canUploadFile || canUploadImage;
  const canEffort = agent?.capabilities.effort !== false;

  const workspaceLabels = useMemo(() => {
    const counts = new Map<string, number>();
    for (const w of workspaces) {
      counts.set(w.label, (counts.get(w.label) || 0) + 1);
    }
    const labels = new Map<string, string>();
    const used = new Map<string, number>();
    for (const w of workspaces) {
      if ((counts.get(w.label) || 0) <= 1) {
        labels.set(w.path, w.label);
        continue;
      }
      const parts = w.path.split(/[\\/]/).filter(Boolean);
      const parent = parts[parts.length - 2] || '';
      const shortParent = /^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(parent) ? parent.slice(0, 8) : parent;
      let candidate = shortParent ? `${shortParent}/${w.label}` : w.path;
      if ((used.get(candidate) || 0) > 0) {
        const grand = parts[parts.length - 3] || '';
        const shortGrand = /^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(grand) ? grand.slice(0, 8) : grand;
        candidate = shortGrand ? `${shortGrand}/${candidate}` : w.path;
      }
      used.set(candidate, (used.get(candidate) || 0) + 1);
      labels.set(w.path, candidate);
    }
    return labels;
  }, [workspaces]);

  const resizeTextarea = (el: HTMLTextAreaElement | null) => {
    if (!el) return;
    const maxH = isMobileViewport() ? 112 : 180;
    const prevScrollTop = el.scrollTop;
    el.style.height = 'auto';
    const nextH = Math.min(el.scrollHeight, maxH);
    el.style.height = `${nextH}px`;
    if (el.scrollHeight > maxH) {
      el.scrollTop = prevScrollTop;
    }
  };

  // Per-session draft isolation & persistence
  useEffect(() => {
    const key = draftKeyRef.current;
    const saved = readDraft(key);
    setText(saved);
    setAttachments([]);
    setErrMsg('');
    window.requestAnimationFrame(() => {
      resizeTextarea(taRef.current);
    });
  }, [agentId, sessionId]);

  useEffect(() => {
    setErrMsg('');
    setAttachments((prev) =>
      prev.filter((att) => (att.is_image ? canUploadImage : canUploadFile))
    );
  }, [agent?.id, canUploadFile, canUploadImage]);

  // Restore text/attachments into composer when requested (undo / restore-to-input)
  useEffect(() => {
    if (!restoreDraft || restoreDraft.seq <= lastRestoreSeqRef.current) return;
    lastRestoreSeqRef.current = restoreDraft.seq;
    const incomingText = restoreDraft.text || '';
    const incomingAtts = restoreDraft.attachments || [];
    if (!incomingText.trim() && incomingAtts.length === 0) return;

    const prev = textRef.current;
    const next =
      restoreDraft.mode === 'replace' || !prev.trim()
        ? incomingText
        : `${prev}${prev.endsWith('\n') ? '' : '\n\n'}${incomingText}`;
    setText(next);
    persistDraft(draftKeyRef.current, next);

    if (incomingAtts.length > 0) {
      setAttachments((prev) => {
        let hasImg = prev.some((a) => a.is_image);
        let hasFile = prev.some((a) => !a.is_image);
        const out = [...prev];
        for (const a of incomingAtts) {
          if (a.is_image && !hasImg && canUploadImage) {
            hasImg = true;
            out.push(a);
          } else if (!a.is_image && !hasFile && canUploadFile) {
            hasFile = true;
            out.push(a);
          }
        }
        return out;
      });
    }

    window.requestAnimationFrame(() => {
      const ta = taRef.current;
      if (!ta) return;
      ta.focus();
      resizeTextarea(ta);
      const end = ta.value.length;
      try {
        ta.setSelectionRange(end, end);
      } catch {
        // ignore
      }
    });
  }, [restoreDraft, canUploadFile, canUploadImage]);

  const handleUploadFiles = async (fileList: FileList | File[]) => {
    const arr = Array.from(fileList);
    if (arr.length === 0) return;
    const originKey = draftKeyRef.current;
    if (!canUploadAny) {
      if (draftKeyRef.current === originKey) {
        setErrMsg(`${agent?.short_name || '当前 Agent'} 暂不支持上传附件`);
      }
      return;
    }
    const seq = ++uploadSeqRef.current;
    setUploadingState({ key: originKey, seq });
    setErrMsg('');
    try {
      let hasImage = attachments.some((a) => a.is_image);
      let hasFile = attachments.some((a) => !a.is_image);
      const uploaded: PendingAttachment[] = [];
      let skippedLimit = 0;
      let skippedUnsupportedImg = 0;
      let skippedUnsupportedFile = 0;
      for (const f of arr) {
        const isImg = f.type.startsWith('image/') || /\.(png|jpe?g|gif|webp|bmp)$/i.test(f.name);
        if (isImg && !canUploadImage) {
          skippedUnsupportedImg += 1;
          continue;
        }
        if (!isImg && !canUploadFile) {
          skippedUnsupportedFile += 1;
          continue;
        }
        if ((isImg && hasImage) || (!isImg && hasFile)) {
          skippedLimit += 1;
          continue;
        }
        const res = await api.uploadFile(f);
        if (res.is_image) hasImage = true;
        else hasFile = true;
        uploaded.push(res);
      }
      if (draftKeyRef.current !== originKey) return;
      if (uploaded.length > 0) {
        setAttachments((prev) => [...prev, ...uploaded]);
      }
      if (skippedUnsupportedImg > 0 && skippedUnsupportedFile === 0) {
        setErrMsg(`${agent?.short_name || '当前 Agent'} 暂不支持图片附件，已跳过`);
      } else if (skippedUnsupportedFile > 0 && skippedUnsupportedImg === 0) {
        setErrMsg(`${agent?.short_name || '当前 Agent'} 暂不支持非图片文件，已跳过`);
      } else if (skippedUnsupportedImg > 0 || skippedUnsupportedFile > 0) {
        setErrMsg(`${agent?.short_name || '当前 Agent'} 暂不支持部分附件类型，已跳过`);
      } else if (skippedLimit > 0) {
        setErrMsg('单条消息最多同时附加 1 张图片和 1 个文件，多余附件已跳过');
      }
    } catch (err) {
      if (err instanceof UnauthorizedError) return;
      if (draftKeyRef.current === originKey) {
        setErrMsg(err instanceof Error ? err.message : '上传失败');
      }
    } finally {
      setUploadingState((cur) => (cur && cur.seq === seq ? null : cur));
    }
  };

  const queuedCount = queue.items.length;
  const hasInput = Boolean(text.trim() || attachments.length > 0);
  const busy = isRunning || Boolean(isExternalRunning);
  const shouldQueue = !isNewSession && (busy || queuedCount > 0);

  const submitQueued = async () => {
    if (sending || uploading) return;
    const trimmed = text.trim();
    if (!trimmed && attachments.length === 0) return;
    const originKey = draftKeyRef.current;
    const prevText = text;
    const prevAtts = attachments;
    const seq = ++sendSeqRef.current;
    setSendingState({ key: originKey, seq });
    setErrMsg('');
    setText('');
    setAttachments([]);
    persistDraft(originKey, '');
    if (taRef.current) taRef.current.style.height = 'auto';
    try {
      await onEnqueue(trimmed, prevAtts);
    } catch (err) {
      if (prevText && !readDraft(originKey)) {
        persistDraft(originKey, prevText);
      }
      if (draftKeyRef.current === originKey) {
        setText((cur) => (cur ? cur : prevText));
        setAttachments((cur) => (cur.length > 0 ? cur : prevAtts));
        if (prevAtts.length > 0 || prevText) {
          window.requestAnimationFrame(() => resizeTextarea(taRef.current));
        }
        setErrMsg(err instanceof Error ? err.message : '加入队列失败');
      }
    } finally {
      setSendingState((cur) => (cur && cur.seq === seq ? null : cur));
    }
  };

  const submit = async () => {
    if (uploading || sending) return;
    if (shouldQueue) {
      await submitQueued();
      return;
    }
    if (isRunning) return;
    const trimmed = text.trim();
    if (!trimmed && attachments.length === 0) return;
    const originKey = draftKeyRef.current;
    const prevText = text;
    const prevAtts = attachments;
    const seq = ++sendSeqRef.current;
    setSendingState({ key: originKey, seq });
    setErrMsg('');
    setText('');
    setAttachments([]);
    persistDraft(originKey, '');
    if (taRef.current) {
      taRef.current.style.height = 'auto';
    }
    try {
      await onSend(trimmed, prevAtts);
    } catch (err) {
      if (prevText && !readDraft(originKey)) {
        persistDraft(originKey, prevText);
      }
      if (draftKeyRef.current === originKey) {
        setText((cur) => (cur ? cur : prevText));
        setAttachments((cur) => (cur.length > 0 ? cur : prevAtts));
        if (prevAtts.length > 0 || prevText) {
          window.requestAnimationFrame(() => resizeTextarea(taRef.current));
        }
        setErrMsg(err instanceof Error ? err.message : '发送失败');
      }
    } finally {
      setSendingState((cur) => (cur && cur.seq === seq ? null : cur));
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== 'Enter' || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    const touchLike = isMobileViewport() || isTouchPrimaryDevice();
    if (touchLike) {
      if (e.metaKey || e.ctrlKey) {
        e.preventDefault();
        void submit();
      }
      return;
    }
    if (!e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = e.clipboardData?.files;
    if (files && files.length > 0) {
      e.preventDefault();
      void handleUploadFiles(files);
    }
  };

  const onDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    if (e.dataTransfer?.files?.length) {
      void handleUploadFiles(e.dataTransfer.files);
    }
  };

  const permModes = agent?.capabilities.permission_modes || [];
  const displayErr = errMsg || externalError || '';

  const pauseLabel =
    queue.pause_reason === 'error'
      ? '已暂停 · 出错'
      : queue.pause_reason === 'aborted'
        ? '已暂停 · 已停止'
        : '已暂停';

  return (
    <div className="composer-dock">
      <div
        className="composer-box"
        onDragOver={(e) => e.preventDefault()}
        onDrop={onDrop}
      >
        {queuedCount > 0 ? (
          <div className={`queue-panel${queue.paused ? ' is-paused' : ''}`} aria-label="待发队列">
            <div className="queue-head">
              <span className="queue-title">
                <span className="queue-badge tabular">{queuedCount}</span>
                <span>待发队列</span>
                {queue.paused ? <span className="queue-paused-tag">{pauseLabel}</span> : null}
              </span>
              <div className="queue-head-actions">
                {queue.paused ? (
                  <button type="button" className="queue-mini-btn" onClick={() => void onResumeQueue()}>
                    <Play size={11} /> 继续
                  </button>
                ) : (
                  <button type="button" className="queue-mini-btn" onClick={() => void onPauseQueue()}>
                    <Pause size={11} /> 暂停
                  </button>
                )}
                <button type="button" className="queue-mini-btn danger" onClick={() => void onClearQueue()}>
                  清空
                </button>
              </div>
            </div>
            {queue.paused && queue.last_error ? (
              <div className="queue-error-hint">{queue.last_error}</div>
            ) : null}
            <div className="queue-list">
              {queue.items.map((item, idx) => {
                const label =
                  item.text ||
                  (item.image_name
                    ? `[图片] ${item.image_name}`
                    : item.file_name
                      ? `[文件] ${item.file_name}`
                      : '附件');
                return (
                  <div key={item.id} className="queue-row">
                    <span className="queue-idx tabular">{idx + 1}</span>
                    <span className="queue-text" title={label}>
                      {label}
                      {item.text && item.image_name ? <em className="queue-att-tag"> · 图</em> : null}
                      {item.text && item.file_name ? <em className="queue-att-tag"> · 文件</em> : null}
                    </span>
                    <div className="queue-row-actions">
                      {idx > 0 ? (
                        <button
                          type="button"
                          className="queue-pin-btn"
                          title="置顶插队"
                          aria-label="置顶插队"
                          onClick={() => void onPrioritizeQueueItem(item.id)}
                        >
                          置顶
                        </button>
                      ) : null}
                      <button
                        type="button"
                        className="queue-act-btn"
                        title="撤回到输入框编辑"
                        aria-label="撤回到输入框编辑"
                        onClick={() => void onRemoveQueueItem(item, true)}
                      >
                        <Undo2 size={13} />
                      </button>
                      <button
                        type="button"
                        className="queue-act-btn"
                        title="打断当前并立即发送"
                        aria-label="立即插队发送"
                        onClick={() => void onSendNowQueueItem(item.id)}
                      >
                        <Play size={12} />
                      </button>
                      <button
                        type="button"
                        className="queue-act-btn"
                        title="移出队列"
                        aria-label="移出队列"
                        onClick={() => void onRemoveQueueItem(item, false)}
                      >
                        <X size={13} />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}

        {isNewSession && forkContext ? (
          <div className="fork-context-bar">
            <GitFork size={13} aria-hidden="true" />
            <span className="fork-context-text">
              分支自「{forkContext.sourceTitle}」· 已附带前 {forkContext.turnCount} 轮上下文
            </span>
            {onClearForkContext ? (
              <button
                type="button"
                className="fork-context-close"
                title="清除分支上下文"
                aria-label="清除分支上下文"
                onClick={onClearForkContext}
              >
                <X size={13} />
              </button>
            ) : null}
          </div>
        ) : null}

        {attachments.length > 0 ? (
          <div className="composer-attachments">
            {attachments.map((att, idx) => (
              <div key={`${att.path}-${idx}`} className="attach-pill">
                {att.is_image ? (
                  <button
                    type="button"
                    className="attach-thumb-btn"
                    title="点击预览图片"
                    aria-label={`预览图片 ${att.name}`}
                    onClick={() => onPreviewAttachment?.(att)}
                  >
                    <img
                      src={buildFileUrl(att.path, agentId, false)}
                      alt={att.name}
                      className="attach-thumb"
                    />
                  </button>
                ) : (
                  <FileText size={13} />
                )}
                <span className="mono">{att.name}</span>
                <button
                  type="button"
                  aria-label="移除附件"
                  onClick={() => setAttachments((p) => p.filter((_, i) => i !== idx))}
                >
                  <X size={13} />
                </button>
              </div>
            ))}
          </div>
        ) : null}

        {displayErr ? (
          <div className="composer-error-bar" role="alert">
            <span className="composer-error-text">{displayErr}</span>
            {canRetryLast && !isRunning && onRetryLast ? (
              <button type="button" className="composer-error-btn" onClick={() => void onRetryLast()}>
                重试
              </button>
            ) : null}
            {onDismissError ? (
              <button
                type="button"
                className="composer-error-close"
                aria-label="关闭错误提示"
                onClick={() => {
                  setErrMsg('');
                  onDismissError();
                }}
              >
                <X size={13} />
              </button>
            ) : null}
          </div>
        ) : null}

        <textarea
          ref={taRef}
          rows={1}
          className="composer-textarea"
          value={text}
          onChange={(e) => {
            const next = e.target.value;
            setText(next);
            persistDraft(draftKeyRef.current, next);
            resizeTextarea(e.target);
          }}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          placeholder={`向 ${agent?.short_name || 'Agent'} 发送指令...`}
        />

        <div className="composer-bar">
          <div className="composer-controls">
            {canUploadAny ? (
              <>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept={canUploadImage && !canUploadFile ? 'image/*' : undefined}
                  multiple
                  hidden
                  onChange={(e) => {
                    if (e.target.files) void handleUploadFiles(e.target.files);
                    e.target.value = '';
                  }}
                />
                <button
                  type="button"
                  className="icon-btn"
                  title={
                    canUploadImage && canUploadFile
                      ? '上传图片或文件'
                      : canUploadImage
                        ? '上传图片'
                        : '上传文件'
                  }
                  aria-label="上传附件"
                  disabled={uploading}
                  onClick={() => fileInputRef.current?.click()}
                >
                  <Paperclip size={16} />
                </button>
              </>
            ) : null}

            {modelGroups.length > 0 ? (
              <select
                className="ctrl-select"
                aria-label="选择模型"
                title={selectedModel || undefined}
                value={selectedModel}
                onChange={(e) => onModelChange(e.target.value)}
              >
                {selectedModel && !modelGroups.some((g) => g.models.some((m) => m.model === selectedModel)) ? (
                  <optgroup label="当前会话模型">
                    <option value={selectedModel}>{selectedModel}</option>
                  </optgroup>
                ) : null}
                {modelGroups.map((g) => (
                  <optgroup key={g.provider} label={g.name}>
                    {g.models.map((m) => (
                      <option key={m.key} value={m.model}>
                        {m.label}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </select>
            ) : null}

            {canEffort && effortOptions.length > 0 ? (
              <select
                className="ctrl-select"
                aria-label="推理强度"
                value={selectedEffort}
                onChange={(e) => onEffortChange(e.target.value)}
              >
                {effortOptions.map((ef) => (
                  <option key={ef.value} value={ef.value}>
                    推理: {ef.label}
                  </option>
                ))}
              </select>
            ) : null}

            {permModes.length > 0 ? (
              <select
                className="ctrl-select"
                aria-label="权限模式"
                value={selectedPermission}
                onChange={(e) => onPermissionChange(e.target.value)}
              >
                {permModes.map((pm) => (
                  <option key={pm} value={pm}>
                    {pm}
                  </option>
                ))}
              </select>
            ) : null}

            {isNewSession && workspaces.length > 0 ? (
              <select
                className="ctrl-select"
                aria-label="工作目录"
                title={selectedWorkspace || undefined}
                value={selectedWorkspace}
                onChange={(e) => onWorkspaceChange(e.target.value)}
              >
                {workspaces.map((w) => (
                  <option key={w.path} value={w.path} title={w.path}>
                    目录: {workspaceLabels.get(w.path) || w.label}
                  </option>
                ))}
              </select>
            ) : null}
          </div>

          <div className="composer-send-group">
            {isRunning && !hasInput ? (
              <button
                type="button"
                className="send-btn stop"
                title="停止当前任务"
                aria-label="停止当前任务"
                onClick={onAbort}
              >
                <Square size={14} fill="currentColor" />
              </button>
            ) : (
              <button
                type="button"
                className={`send-btn${shouldQueue ? ' queued' : ''}`}
                title={
                  shouldQueue
                    ? queuedCount > 0
                      ? `加入待发队列（当前 ${queuedCount} 条等待）`
                      : '加入待发队列'
                    : '发送'
                }
                aria-label={shouldQueue ? '加入待发队列' : '发送'}
                disabled={sending || uploading || !hasInput || (isNewSession && isRunning)}
                onClick={() => void submit()}
              >
                {shouldQueue && queuedCount > 0 ? (
                  <span className="send-queue-badge tabular">{queuedCount + 1}</span>
                ) : null}
                <ArrowUp size={17} />
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
