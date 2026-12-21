import { useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from 'react';
import { ArrowUp, FileText, Image as ImageIcon, Paperclip, Square, X } from 'lucide-react';
import type {
  AgentMeta,
  EffortOption,
  ModelGroup,
  PendingAttachment,
  WorkspaceOption,
} from '../types';
import { api } from '../lib/api';
import { isMobileViewport, isTouchPrimaryDevice } from '../lib/iosViewport';

interface ComposerProps {
  agent: AgentMeta | undefined;
  isNewSession: boolean;
  isRunning: boolean;
  modelGroups: ModelGroup[];
  selectedModel: string;
  effortOptions: EffortOption[];
  selectedEffort: string;
  selectedPermission: string;
  workspaces: WorkspaceOption[];
  selectedWorkspace: string;
  onModelChange: (m: string) => void;
  onEffortChange: (e: string) => void;
  onPermissionChange: (p: string) => void;
  onWorkspaceChange: (w: string) => void;
  onSend: (text: string, attachments: PendingAttachment[]) => Promise<void>;
  onAbort: () => void;
}

export function Composer({
  agent,
  isNewSession,
  isRunning,
  modelGroups,
  selectedModel,
  effortOptions,
  selectedEffort,
  selectedPermission,
  workspaces,
  selectedWorkspace,
  onModelChange,
  onEffortChange,
  onPermissionChange,
  onWorkspaceChange,
  onSend,
  onAbort,
}: ComposerProps) {
  const [text, setText] = useState('');
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [uploading, setUploading] = useState(false);
  const [sending, setSending] = useState(false);
  const [errMsg, setErrMsg] = useState('');
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const taRef = useRef<HTMLTextAreaElement | null>(null);

  const resizeTextarea = (el: HTMLTextAreaElement | null) => {
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  };

  const handleUploadFiles = async (fileList: FileList | File[]) => {
    const arr = Array.from(fileList);
    if (arr.length === 0) return;
    setUploading(true);
    setErrMsg('');
    try {
      const uploaded: PendingAttachment[] = [];
      for (const f of arr.slice(0, 4)) {
        uploaded.push(await api.uploadFile(f));
      }
      setAttachments((prev) => [...prev, ...uploaded]);
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : '上传失败');
    } finally {
      setUploading(false);
    }
  };

  const submit = async () => {
    if (isRunning || sending || uploading) return;
    const trimmed = text.trim();
    if (!trimmed && attachments.length === 0) return;
    setSending(true);
    setErrMsg('');
    try {
      await onSend(trimmed, attachments);
      setText('');
      setAttachments([]);
      if (taRef.current) {
        taRef.current.style.height = 'auto';
      }
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : '发送失败');
    } finally {
      setSending(false);
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== 'Enter' || e.nativeEvent.isComposing) return;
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

  return (
    <div className="composer-dock">
      <div
        className="composer-box"
        onDragOver={(e) => e.preventDefault()}
        onDrop={onDrop}
      >
        {attachments.length > 0 ? (
          <div className="composer-attachments">
            {attachments.map((att, idx) => (
              <div key={`${att.path}-${idx}`} className="attach-pill">
                {att.is_image ? <ImageIcon size={13} /> : <FileText size={13} />}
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

        {errMsg ? (
          <div style={{ fontSize: 'var(--text-sm)', color: 'var(--danger)' }}>{errMsg}</div>
        ) : null}

        <textarea
          ref={taRef}
          rows={1}
          className="composer-textarea"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            resizeTextarea(e.target);
          }}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          placeholder={`向 ${agent?.short_name || 'Agent'} 发送指令...`}
        />

        <div className="composer-bar">
          <div className="composer-controls">
            <input
              ref={fileInputRef}
              type="file"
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
              title="上传图片或文件"
              aria-label="上传附件"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
            >
              <Paperclip size={16} />
            </button>

            {modelGroups.length > 0 ? (
              <select
                className="ctrl-select"
                aria-label="选择模型"
                value={selectedModel}
                onChange={(e) => onModelChange(e.target.value)}
              >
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

            {effortOptions.length > 0 ? (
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
                value={selectedWorkspace}
                onChange={(e) => onWorkspaceChange(e.target.value)}
              >
                {workspaces.map((w) => (
                  <option key={w.path} value={w.path}>
                    目录: {w.label}
                  </option>
                ))}
              </select>
            ) : null}
          </div>

          <div className="composer-send-group">
            {isRunning ? (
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
                className="send-btn"
                title="发送"
                aria-label="发送"
                disabled={sending || uploading || (!text.trim() && attachments.length === 0)}
                onClick={() => void submit()}
              >
                <ArrowUp size={17} />
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
