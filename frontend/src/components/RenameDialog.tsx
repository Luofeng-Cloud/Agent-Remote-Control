import { useEffect, useRef, useState, type FormEvent } from 'react';

interface RenameDialogProps {
  open: boolean;
  initialTitle: string;
  onClose: () => void;
  onSubmit: (title: string) => Promise<void>;
}

export function RenameDialog({ open, initialTitle, onClose, onSubmit }: RenameDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [title, setTitle] = useState(initialTitle);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const submitSeqRef = useRef(0);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      submitSeqRef.current += 1;
      setTitle(initialTitle);
      setError('');
      setSaving(false);
      dlg.showModal();
    } else if (!open && dlg.open) {
      submitSeqRef.current += 1;
      dlg.close();
    }
  }, [open, initialTitle]);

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

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const clean = title.trim();
    if (!clean || saving) return;
    const seq = ++submitSeqRef.current;
    setSaving(true);
    setError('');
    try {
      await onSubmit(clean);
      if (seq === submitSeqRef.current) onClose();
    } catch (err) {
      if (seq === submitSeqRef.current) {
        setError(err instanceof Error ? err.message : '重命名失败');
      }
    } finally {
      if (seq === submitSeqRef.current) setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="rename-dialog-title"
      {...(!saving ? ({ closedby: 'any' } as Record<string, string>) : {})}
      onCancel={(e) => {
        if (saving) e.preventDefault();
      }}
      onClose={() => {
        if (!saving) onClose();
      }}
    >
      <form onSubmit={handleSubmit} style={{ padding: 20, width: 'min(420px, 88vw)', display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h2 id="rename-dialog-title" style={{ margin: 0, fontSize: 'var(--text-lg)' }}>
          重命名会话
        </h2>
        <input
          className="field-input"
          type="text"
          maxLength={80}
          required
          autoFocus
          disabled={saving}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
        {error ? <div className="login-err" role="alert">{error}</div> : null}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
          <button
            type="button"
            className="header-pill-btn"
            disabled={saving}
            onClick={onClose}
          >
            取消
          </button>
          <button type="submit" className="btn-primary btn-sm" disabled={saving || !title.trim()}>
            {saving ? '保存中...' : '保存'}
          </button>
        </div>
      </form>
    </dialog>
  );
}
