import { X } from "lucide-react";
import { useEffect, useId, useRef, type ReactNode } from "react";
import { Button } from "./button";

export function Dialog({
  children,
  title,
  busy,
  compact = false,
  onClose,
}: {
  children: ReactNode;
  title: string;
  busy: boolean;
  compact?: boolean;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog
      className={compact ? "review-dialog compact-dialog" : "review-dialog"}
      ref={ref}
      aria-labelledby={titleId}
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
    >
      <div className="review-dialog-heading">
        <h2 id={titleId}>{title}</h2>
        <Button
          type="button"
          size="icon-sm"
          variant="ghost"
          aria-label="Закрыть"
          disabled={busy}
          onClick={onClose}
        >
          <X aria-hidden />
        </Button>
      </div>
      {children}
    </dialog>
  );
}
