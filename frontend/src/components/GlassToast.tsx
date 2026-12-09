import { createPortal } from 'react-dom';
import { AnimatePresence, motion, type PanInfo } from 'motion/react';
import { AlertTriangle, CheckCircle2, Info, X, XCircle } from 'lucide-react';
import type { ToastTone } from '../types/api';
import { SPRING_TOAST } from '../utils/springs';

export interface ToastNotice {
  id: number;
  text: string;
  tone: ToastTone;
}

interface GlassToastProps {
  notice: ToastNotice | null;
  /** Keep the HUD pill inside the topbar band when a live WinForms RDP HWND is attached underneath */
  avoidRdpStage?: boolean;
  /** Explicit top offset override in px (e.g. inside fullscreen 38px bar) */
  topPx?: number;
  /** Compact capsule density for the 38px fullscreen strip */
  compact?: boolean;
  /** Offset left edge so the capsule centers cleanly above the main content column */
  sidebarOffsetPx?: number;
  onDismiss: () => void;
  onPause?: () => void;
  onResume?: () => void;
}

function ToneIcon({ tone }: { tone: ToastTone }) {
  switch (tone) {
    case 'ok':
      return <CheckCircle2 size={15} className="toast-icon ok" />;
    case 'warn':
      return <AlertTriangle size={15} className="toast-icon warn" />;
    case 'danger':
      return <XCircle size={15} className="toast-icon danger" />;
    default:
      return <Info size={15} className="toast-icon info" />;
  }
}

export function GlassToast({
  notice,
  avoidRdpStage = false,
  topPx,
  compact = false,
  sidebarOffsetPx = 0,
  onDismiss,
  onPause,
  onResume,
}: GlassToastProps) {
  if (typeof document === 'undefined') return null;

  const handleDragEnd = (_: MouseEvent | TouchEvent | PointerEvent, info: PanInfo) => {
    // Carry release velocity upward to dismiss naturally (iOS notification banner feel)
    if (info.offset.y < -24 || info.velocity.y < -220) {
      onDismiss();
    }
  };

  return createPortal(
    <div
      className="toast-viewport"
      style={{
        top: topPx !== undefined ? topPx : avoidRdpStage ? 18 : 94,
        paddingLeft: sidebarOffsetPx > 0 ? `${sidebarOffsetPx}px` : undefined,
      }}
      aria-live="polite"
      aria-atomic="true"
    >
      <AnimatePresence mode="wait">
        {notice && (
          <motion.div
            key={notice.id}
            role="status"
            className={`toast-capsule ${notice.tone} ${compact ? 'compact' : ''}`}
            initial={{ opacity: 0, y: -16, scale: 0.92 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{
              opacity: 0,
              y: -12,
              scale: 0.94,
              transition: { duration: 0.16, ease: [0.32, 0.72, 0, 1] },
            }}
            transition={SPRING_TOAST}
            drag="y"
            dragConstraints={{ top: -80, bottom: 8 }}
            dragElastic={{ top: 0.35, bottom: 0.12 }}
            dragSnapToOrigin
            onDragEnd={handleDragEnd}
            onMouseEnter={onPause}
            onMouseLeave={onResume}
            title="可向上轻推或点击关闭"
          >
            <ToneIcon tone={notice.tone} />
            <span className="toast-text">{notice.text}</span>
            <button
              type="button"
              className="toast-close"
              onClick={onDismiss}
              aria-label="关闭提示"
            >
              <X size={13} />
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>,
    document.body
  );
}
