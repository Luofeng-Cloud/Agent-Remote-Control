import { useEffect, useRef } from 'react';
import { FileCode2, FileText, X } from 'lucide-react';
import type { RewindPreview } from '../types';

export type RewindConfirmAction = 'fill' | 'resend' | 'files_only';

interface RewindDialogProps {
  open: boolean;
  mode: 'native' | 'fork';
  intent: 'rewind' | 'regenerate';
  priorTurnCount: number;
  editedContent: string;
  onEditedContentChange: (val: string) => void;
  removedCount: number;
  preview: RewindPreview | null;
  previewLoading: boolean;
  restoreFiles: boolean;
  saving: boolean;
  error: string;
  onRestoreFilesChange: (checked: boolean) => void;
  onClose: () => void;
  onConfirm: (action: RewindConfirmAction) => void;
}

function fileIconExt(path: string): boolean {
  return /\.(ts|tsx|js|jsx|mjs|cjs|py|pyw|java|c|cpp|h|hpp|cs|go|rs|rb|php|sh|bash|ps1|bat|cmd|sql|json|jsonl|yaml|yml|toml|xml|html|htm|css|scss|diff|patch)$/i.test(path);
}

function baseName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

export function RewindDialog({
  open,
  mode,
  intent,
  priorTurnCount,
  editedContent,
  onEditedContentChange,
  removedCount,
  preview,
  previewLoading,
  restoreFiles,
  saving,
  error,
  onRestoreFilesChange,
  onClose,
  onConfirm,
}: RewindDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  // Safari fallback for closedby="any"
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || 'closedBy' in HTMLDialogElement.prototype) return;
    let outsideDown = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => { outsideDown = isOutside(e); };
    const onUp = (e: PointerEvent) => {
      if (outsideDown && isOutside(e) && !saving) dlg.close();
    };
    dlg.addEventListener('pointerdown', onDown);
    dlg.addEventListener('pointerup', onUp);
    return () => {
      dlg.removeEventListener('pointerdown', onDown);
      dlg.removeEventListener('pointerup', onUp);
    };
  }, [saving]);

  const files = preview?.has_checkpoint ? preview.files || [] : [];
  const hasFiles = files.length > 0;
  const willRestoreFiles = restoreFiles && hasFiles;

  const titleText =
    intent === 'regenerate'
      ? '重新生成回复'
      : mode === 'native'
        ? '撤回并编辑消息'
        : '安全回退（分支重开 / 还原文件）';

  const subtitleText =
    mode === 'native'
      ? willRestoreFiles
        ? `将撤回本条及后续共 ${removedCount} 条对话记录，并同时还原选中的文件改动。`
        : `将撤回本条及后续共 ${removedCount} 条对话记录；工作区文件保持不变。`
      : priorTurnCount > 0
        ? `原会话将完整保留（不修改客户端数据库）。会携带此前 ${priorTurnCount} 轮上下文开启干净分支会话${willRestoreFiles ? '，并同步还原下方文件改动' : ''}。`
        : `原会话将完整保留（不修改客户端数据库）。将从头开启干净分支会话${willRestoreFiles ? '，并同步还原下方文件改动' : ''}。`;

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="rewind-dialog-title"
      {...(!saving ? ({ closedby: 'any' } as Record<string, string>) : {})}
      onCancel={(e) => {
        if (saving) e.preventDefault();
      }}
      onClose={onClose}
    >
      <div className="rewind-content">
        <div className="rewind-head">
          <h1 id="rewind-dialog-title" className="rewind-title">
            {titleText}
          </h1>
          <button
            type="button"
            className="icon-btn"
            aria-label="关闭弹窗"
            disabled={saving}
            onClick={onClose}
          >
            <X size={16} />
          </button>
        </div>

        <p className="rewind-subtitle">{subtitleText}</p>

        <textarea
          className="rewind-edit-input mono"
          aria-label="编辑重发内容"
          rows={3}
          disabled={saving}
          value={editedContent}
          onChange={(e) => onEditedContentChange(e.target.value)}
          placeholder="可在此修改指令后再发送或填回输入框..."
        />

        {previewLoading ? (
          <div className="rewind-note">正在扫描工作区文件变更...</div>
        ) : hasFiles ? (
          <div className="rewind-files-section">
            <label className="rewind-check-row">
              <input
                type="checkbox"
                checked={restoreFiles}
                disabled={saving}
                onChange={(e) => onRestoreFilesChange(e.target.checked)}
              />
              <span>同时还原文件更改（{files.length} 个文件）</span>
            </label>
            <div className={`rewind-file-list${restoreFiles ? '' : ' dimmed'}`} aria-label="文件变更列表">
              {files.map((f) => {
                const name = baseName(f.path);
                const isCode = fileIconExt(f.path);
                return (
                  <div key={`${f.action}:${f.path}`} className="rewind-file-row" title={f.path}>
                    <span className="rewind-file-icon" aria-hidden="true">
                      {isCode ? <FileCode2 size={14} /> : <FileText size={14} />}
                    </span>
                    <span className="rewind-file-name mono">{name}</span>
                    <span className="rewind-file-stat tabular mono">
                      {f.action === 'delete' ? (
                        <span className="rewind-stat-del">删除</span>
                      ) : f.action === 'restore' ? (
                        <span className="rewind-stat-add">恢复</span>
                      ) : f.binary ? (
                        <span className="rewind-stat-muted">二进制</span>
                      ) : (
                        <>
                          <span className="rewind-stat-add">+{f.additions ?? 0}</span>{' '}
                          <span className="rewind-stat-del">-{f.deletions ?? 0}</span>
                        </>
                      )}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        ) : (
          <div className="rewind-note">
            {preview?.reason || '该条未记录文件快照，仅回退对话历史（原生撤回已自动备份原记录）。'}
          </div>
        )}

        {error ? <div className="login-err" role="alert">{error}</div> : null}

        <div className="rewind-footer">
          <button
            type="button"
            className="header-pill-btn"
            autoFocus
            disabled={saving}
            onClick={onClose}
          >
            取消
          </button>
          {hasFiles ? (
            <button
              type="button"
              className="header-pill-btn"
              disabled={saving}
              onClick={() => onConfirm('files_only')}
            >
              仅还原文件
            </button>
          ) : null}
          {intent === 'regenerate' ? (
            <button
              type="button"
              className={`btn-primary btn-sm${mode === 'native' ? ' btn-danger' : ''}`}
              disabled={saving || !editedContent.trim()}
              onClick={() => onConfirm('resend')}
            >
              {saving ? '处理中...' : mode === 'native' ? '撤回并重新生成' : '分支重新生成'}
            </button>
          ) : (
            <>
              <button
                type="button"
                className="header-pill-btn"
                disabled={saving}
                onClick={() => onConfirm('fill')}
              >
                {mode === 'native' ? '撤回并填回' : '分支并填回'}
              </button>
              <button
                type="button"
                className={`btn-primary btn-sm${mode === 'native' ? ' btn-danger' : ''}`}
                disabled={saving || !editedContent.trim()}
                onClick={() => onConfirm('resend')}
              >
                {saving ? '处理中...' : mode === 'native' ? '撤回并重发' : '分支并发送'}
              </button>
            </>
          )}
        </div>
      </div>
    </dialog>
  );
}
