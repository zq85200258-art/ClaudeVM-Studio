import type { ReactNode } from 'react';
import { motion } from 'motion/react';
import { SPRING_PILL } from '../utils/springs';

export interface SegmentedOption<T extends string> {
  value: T;
  label: ReactNode;
  disabled?: boolean;
}

interface GlassSegmentedProps<T extends string> {
  value: T;
  options: ReadonlyArray<SegmentedOption<T>>;
  onChange: (next: T) => void;
  layoutId: string;
  ariaLabel: string;
  role?: 'tablist' | 'group';
}

export function GlassSegmented<T extends string>({
  value,
  options,
  onChange,
  layoutId,
  ariaLabel,
  role = 'group',
}: GlassSegmentedProps<T>) {
  return (
    <div className="segmented" role={role} aria-label={ariaLabel}>
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            disabled={opt.disabled}
            type="button"
            role={role === 'tablist' ? 'tab' : undefined}
            aria-selected={role === 'tablist' ? active : undefined}
            aria-pressed={role === 'group' ? active : undefined}
            className={active ? 'active' : ''}
            onClick={() => onChange(opt.value)}
          >
            {active && (
              <motion.span
                layoutId={layoutId}
                className="segmented-thumb"
                transition={SPRING_PILL}
                aria-hidden="true"
              />
            )}
            <span className="segmented-label">{opt.label}</span>
          </button>
        );
      })}
    </div>
  );
}
