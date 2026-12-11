import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'motion/react';
import { SPRING_POPOVER } from '../utils/springs';

interface GlassPopoverProps {
  open: boolean;
  anchorRef?: RefObject<HTMLElement | null>;
  anchorEl?: HTMLElement | null;
  onClose: () => void;
  align?: 'start' | 'center' | 'end';
  placement?: 'bottom' | 'top';
  offset?: number;
  width?: number;
  maxWidth?: number;
  ariaLabel: string;
  className?: string;
  role?: 'dialog' | 'alertdialog' | 'status';
  showArrow?: boolean;
  children: ReactNode;
}

interface PopoverCoords {
  top: number;
  left: number;
  side: 'bottom' | 'top';
  arrowLeft: number;
  maxHeight: number;
  ready: boolean;
}

const VIEWPORT_PAD = 14;

interface PopoverLease {
  ready: Promise<boolean>;
  release: () => void;
}

export const NativePopoverContext = createContext<(() => PopoverLease) | null>(null);

export function GlassPopover({
  open,
  anchorRef,
  anchorEl,
  onClose,
  align = 'end',
  placement = 'bottom',
  offset = 10,
  width,
  maxWidth = 380,
  ariaLabel,
  className = '',
  role = 'dialog',
  showArrow = true,
  children,
}: GlassPopoverProps) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const acquire = useContext(NativePopoverContext);
  const leaseRef = useRef<PopoverLease | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const release = useCallback(() => {
    leaseRef.current?.release();
    leaseRef.current = null;
  }, []);

  useLayoutEffect(() => {
    if (!open) {
      setAcknowledged(false);
      if (!panelRef.current) release();
      return;
    }
    if (!acquire) return;
    release();
    const lease = acquire();
    leaseRef.current = lease;
    let current = true;
    void lease.ready.then((ready) => {
      if (!current) return;
      if (ready) setAcknowledged(true);
      else onCloseRef.current();
    });
    return () => {
      current = false;
      if (!panelRef.current && leaseRef.current === lease) release();
    };
  }, [acquire, open, release]);

  useLayoutEffect(() => release, [release]);
  const show = open && (!acquire || acknowledged);
  const [coords, setCoords] = useState<PopoverCoords>({
    top: 0,
    left: 0,
    side: placement,
    arrowLeft: 24,
    maxHeight: 520,
    ready: false,
  });

  const getAnchor = useCallback((): HTMLElement | null => {
    return anchorEl ?? anchorRef?.current ?? null;
  }, [anchorEl, anchorRef]);

  const recompute = useCallback(() => {
    const anchor = getAnchor();
    if (!anchor) return;

    const aRect = anchor.getBoundingClientRect();
    const panel = panelRef.current;
    const vw = window.innerWidth;
    const vh = window.innerHeight;

    const desiredW = width ? Math.min(width, vw - VIEWPORT_PAD * 2) : Math.min(maxWidth, vw - VIEWPORT_PAD * 2);
    const pWidth = panel ? Math.min(panel.offsetWidth || desiredW, vw - VIEWPORT_PAD * 2) : desiredW;
    const pHeight = panel ? panel.offsetHeight || 160 : 160;

    let left: number;
    if (align === 'start') {
      left = aRect.left;
    } else if (align === 'center') {
      left = aRect.left + aRect.width / 2 - pWidth / 2;
    } else {
      left = aRect.right - pWidth;
    }
    left = Math.max(VIEWPORT_PAD, Math.min(left, vw - VIEWPORT_PAD - pWidth));

    const spaceBelow = vh - aRect.bottom - offset - VIEWPORT_PAD;
    const spaceAbove = aRect.top - offset - VIEWPORT_PAD;

    let side: 'bottom' | 'top' = placement;
    if (placement === 'bottom' && pHeight > spaceBelow && spaceAbove > spaceBelow) {
      side = 'top';
    } else if (placement === 'top' && pHeight > spaceAbove && spaceBelow > spaceAbove) {
      side = 'bottom';
    }

    const maxHeight = Math.max(140, Math.floor(side === 'bottom' ? spaceBelow : spaceAbove));
    const renderedH = Math.min(pHeight, maxHeight);
    const rawTop = side === 'bottom' ? aRect.bottom + offset : aRect.top - offset - renderedH;
    const top = Math.max(VIEWPORT_PAD, Math.min(rawTop, vh - VIEWPORT_PAD - renderedH));

    const anchorCenterX = aRect.left + aRect.width / 2;
    const arrowLeft = Math.max(18, Math.min(pWidth - 18, anchorCenterX - left));

    setCoords({ top, left, side, arrowLeft, maxHeight, ready: true });
  }, [align, getAnchor, maxWidth, offset, placement, width]);

  useLayoutEffect(() => {
    if (!show) {
      setCoords((prev) => (prev.ready ? { ...prev, ready: false } : prev));
      return;
    }
    recompute();
    const raf = window.requestAnimationFrame(recompute);
    return () => window.cancelAnimationFrame(raf);
  }, [show, recompute]);

  useEffect(() => {
    if (!show) return;
    const onResizeOrScroll = () => recompute();
    window.addEventListener('resize', onResizeOrScroll);
    window.addEventListener('scroll', onResizeOrScroll, true);

    const panel = panelRef.current;
    const ro = panel ? new ResizeObserver(() => recompute()) : null;
    if (panel && ro) ro.observe(panel);

    return () => {
      window.removeEventListener('resize', onResizeOrScroll);
      window.removeEventListener('scroll', onResizeOrScroll, true);
      ro?.disconnect();
    };
  }, [show, recompute]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
      }
    };
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      const anchor = getAnchor();
      if (!target) return;
      if (panelRef.current?.contains(target)) return;
      if (anchor?.contains(target)) return;
      onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    window.addEventListener('mousedown', onPointerDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('mousedown', onPointerDown);
    };
  }, [open, onClose, getAnchor]);

  if (typeof document === 'undefined') return null;

  const yOffset = coords.side === 'bottom' ? -7 : 7;
  const originY = coords.side === 'bottom' ? '0px' : '100%';

  return createPortal(
    <AnimatePresence onExitComplete={() => { if (!open) release(); }}>
      {show && (
        <motion.div
          ref={panelRef}
          role={role}
          aria-label={ariaLabel}
          className={`glass-popover ${className}`.trim()}
          style={{
            position: 'fixed',
            top: coords.top,
            left: coords.left,
            width: width ? `min(${width}px, calc(100vw - ${VIEWPORT_PAD * 2}px))` : undefined,
            maxWidth: `min(${maxWidth}px, calc(100vw - ${VIEWPORT_PAD * 2}px))`,
            transformOrigin: `${coords.arrowLeft.toFixed(1)}px ${originY}`,
            visibility: coords.ready ? 'visible' : 'hidden',
          }}
          initial={{ opacity: 0, scale: 0.94, y: yOffset }}
          animate={{ opacity: 1, scale: 1, y: 0 }}
          exit={{ opacity: 0, scale: 0.95, y: yOffset * 0.65, transition: { duration: 0.14, ease: [0.32, 0.72, 0, 1] } }}
          transition={SPRING_POPOVER}
        >
          {showArrow && (
            <span
              className={`glass-popover-arrow ${coords.side}`}
              style={{ left: coords.arrowLeft }}
              aria-hidden="true"
            />
          )}
          <div className="glass-popover-body" style={{ maxHeight: coords.maxHeight - 28 }}>
            {children}
          </div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body
  );
}

interface ConfirmPopoverProps {
  open: boolean;
  anchorRef?: RefObject<HTMLElement | null>;
  anchorEl?: HTMLElement | null;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  description?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'danger' | 'primary';
  align?: 'start' | 'center' | 'end';
  placement?: 'bottom' | 'top';
  width?: number;
  disabled?: boolean;
}

export function ConfirmPopover({
  open,
  anchorRef,
  anchorEl,
  onClose,
  onConfirm,
  title,
  description,
  confirmLabel = '确定',
  cancelLabel = '取消',
  tone = 'danger',
  align = 'end',
  placement = 'bottom',
  width = 268,
  disabled = false,
}: ConfirmPopoverProps) {
  return (
    <GlassPopover
      open={open}
      anchorRef={anchorRef}
      anchorEl={anchorEl}
      onClose={onClose}
      align={align}
      placement={placement}
      width={width}
      ariaLabel={title}
      role="alertdialog"
      className="confirm-popover"
    >
      <div className="confirm-popover-title">{title}</div>
      {description && <div className="confirm-popover-desc">{description}</div>}
      <div className="confirm-popover-actions">
        <button type="button" className="btn btn-sm" onClick={onClose}>
          {cancelLabel}
        </button>
        <button
          type="button"
          className={`btn btn-sm ${tone === 'danger' ? 'btn-danger-solid' : 'btn-primary'}`}
          disabled={disabled}
          onClick={() => {
            onClose();
            onConfirm();
          }}
        >
          {confirmLabel}
        </button>
      </div>
    </GlassPopover>
  );
}
