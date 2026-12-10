import { useEffect, useRef, type PointerEvent, type ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface ModalDialogProps {
  open: boolean;
  onClose: () => void;
  labelledBy?: string;
  ariaLabel?: string;
  className?: string;
  innerClassName?: string;
  children: ReactNode;
}

function isPointerOutsideDialog(event: PointerEvent<HTMLDialogElement>, dialog: HTMLDialogElement): boolean {
  const rect = dialog.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return false;
  return (
    event.clientX < rect.left ||
    event.clientX > rect.right ||
    event.clientY < rect.top ||
    event.clientY > rect.bottom
  );
}

/**
 * Native modal <dialog> wrapper using showModal() for top-layer rendering,
 * inert background, Esc handling, and focus restoration (with jsdom fallback).
 */
export function ModalDialog({
  open,
  onClose,
  labelledBy,
  ariaLabel,
  className,
  innerClassName,
  children,
}: ModalDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const pressedOutsideRef = useRef(false);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) return;

    previousFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;

    if (typeof dialog.showModal === 'function') {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute('open', '');
    }

    return () => {
      if (typeof dialog.close === 'function') {
        if (dialog.open) dialog.close();
      } else {
        dialog.removeAttribute('open');
      }
      const prev = previousFocusRef.current;
      if (prev && prev.isConnected && document.activeElement === document.body) {
        prev.focus();
      }
    };
  }, [open]);

  if (!open) return null;

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={labelledBy}
      aria-label={labelledBy ? undefined : ariaLabel}
      {...({ closedby: 'any' } as Record<string, string>)}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onPointerDown={(event) => {
        if (dialogRef.current) {
          pressedOutsideRef.current = isPointerOutsideDialog(event, dialogRef.current);
        }
      }}
      onPointerUp={(event) => {
        if (
          pressedOutsideRef.current &&
          dialogRef.current &&
          isPointerOutsideDialog(event, dialogRef.current)
        ) {
          onClose();
        }
        pressedOutsideRef.current = false;
      }}
      className={cn(
        'm-auto w-[calc(100vw-2rem)] overflow-hidden rounded-[6px] border border-[rgba(241,245,249,0.14)] bg-[#0d1016] p-0 text-[#f1f5f9] shadow-none',
        className,
      )}
    >
      <div className={cn('flex max-h-[85vh] flex-col overflow-hidden', innerClassName)}>
        {children}
      </div>
    </dialog>
  );
}
