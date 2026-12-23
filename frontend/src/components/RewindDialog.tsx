import { useEffect, useRef } from 'react';
import { FileCode2, FileText, X } from 'lucide-react';
import type { RewindPreview } from '../types';

interface RewindDialogProps {
  open: boolean;
  targetContent: string;
  removedCount: number;
  preview: RewindPreview | null;
  previewLoading: boolean;
  restoreFiles: boolean;
  saving: boolean;
  error: string;
  onRestoreFilesChange: (checked: boolean) => void;
  onClose: () => void;
  onConfirm: () => void;
}

function fileIconExt(path: string): boolean {
  return /\.(ts|tsx|js|jsx|mjs|cjs|py|pyw|java|c|cpp|h|hpp|cs|go|rs|rb|php|sh|bash|ps1|bat|cmd|sql|json|jsonl|yaml|yml|toml|xml|html|htm|css|scss|diff|patch)$/i.test(path);
}

function baseName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

export function RewindDialog({
  open,
  targetContent,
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
          <h2 id="rewind-dialog-title" className="rewind-title">
            确认撤销
          </h2>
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

        <p className="rewind-subtitle">
          {willRestoreFiles
            ? `确认此撤销操作将执行以下更改（同时撤回本条及后续共 ${removedCount} 条对话）：`
            : `仅会还原对话（本条及后续共 ${removedCount} 条记录）；您的文件将保持不变。`}
        </p>

        {targetContent ? (
          <div className="rewind-quote mono">{targetContent}</div>
        ) : null}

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
              <span>还原文件更改（{files.length} 个文件）</span>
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
            {preview?.reason || '该条未记录文件快照，仅回退对话历史（系统已自动备份原记录）。'}
          </div>
        )}

        {error ? <div className="login-err" role="alert">{error}</div> : null}

        <div className="rewind-footer">
          <button
            type="button"
            className="header-pill-btn"
            disabled={saving}
            onClick={onClose}
          >
            取消
          </button>
          <button
            type="button"
            className="btn-primary btn-sm btn-danger"
            disabled={saving}
            onClick={onConfirm}
          >
            {saving ? '撤回中...' : '确认撤回'}
          </button>
        </div>
      </div>
    </dialog>
  );
}
