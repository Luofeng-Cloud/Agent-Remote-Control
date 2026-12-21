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

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      setTitle(initialTitle);
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open, initialTitle]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const clean = title.trim();
    if (!clean || saving) return;
    setSaving(true);
    try {
      await onSubmit(clean);
      onClose();
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="rename-dialog-title"
      {...({ closedby: 'any' } as Record<string, string>)}
      onClose={onClose}
    >
      <form onSubmit={handleSubmit} style={{ padding: 20, width: 'min(420px, 88vw)', display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h1 id="rename-dialog-title" style={{ margin: 0, fontSize: 'var(--text-lg)' }}>
          重命名会话
        </h1>
        <input
          className="field-input"
          type="text"
          maxLength={80}
          required
          autoFocus
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
          <button
            type="button"
            className="header-pill-btn"
            onClick={onClose}
          >
            取消
          </button>
          <button type="submit" className="btn-primary" style={{ height: 32 }} disabled={saving || !title.trim()}>
            {saving ? '保存中...' : '保存'}
          </button>
        </div>
      </form>
    </dialog>
  );
}
