import { RotateCcw } from 'lucide-react';
import type { AppearanceSettings, ThemeMode } from '../types/api';
import {
  COLOR_STYLE_PRESETS,
  DEFAULT_APPEARANCE,
  isDefaultAppearanceValues,
} from '../utils/appearance';
import { GlassSegmented } from './GlassSegmented';

interface AppearanceControlsProps {
  value: AppearanceSettings;
  onChange: (next: AppearanceSettings) => void;
  compact?: boolean;
  showThemeSwitch?: boolean;
  themeLayoutId?: string;
}

const COMPACT_THEME_OPTIONS: ReadonlyArray<{ value: ThemeMode; label: string }> = [
  { value: 'light', label: '浅色' },
  { value: 'dark', label: '深色' },
];

function sliderTrackBackground(current: number, min: number, max: number): string {
  const pct = Math.min(100, Math.max(0, ((current - min) / (max - min)) * 100));
  return `linear-gradient(90deg, var(--accent) 0%, var(--accent) ${pct.toFixed(1)}%, var(--track-bg) ${pct.toFixed(1)}%, var(--track-bg) 100%)`;
}

export function AppearanceControls({
  value,
  onChange,
  compact = false,
  showThemeSwitch = true,
  themeLayoutId = 'appearance-theme-seg',
}: AppearanceControlsProps) {
  const isDark = value.theme === 'dark';
  const isDefault = isDefaultAppearanceValues(value);

  const update = (patch: Partial<AppearanceSettings>) => {
    onChange({ ...value, ...patch });
  };

  const handleReset = () => {
    onChange({
      ...DEFAULT_APPEARANCE,
      theme: value.theme,
    });
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: compact ? 12 : 14 }}>
      {showThemeSwitch && (
        <div className="card-head" style={{ gap: 8 }}>
          <GlassSegmented
            value={value.theme}
            options={COMPACT_THEME_OPTIONS}
            onChange={(theme) => update({ theme })}
            layoutId={themeLayoutId}
            ariaLabel="明暗模式"
          />
          <button
            type="button"
            className="btn btn-sm"
            onClick={handleReset}
            disabled={isDefault}
            title="恢复默认苹果柔光参数（保留当前明暗模式）"
          >
            <RotateCcw size={12} />
            <span>恢复默认</span>
          </button>
        </div>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
        <div className="slider-head">
          <span className="slider-label">色彩风格</span>
          {!showThemeSwitch && (
            <button
              type="button"
              className="btn btn-sm"
              onClick={handleReset}
              disabled={isDefault}
              title="恢复默认苹果柔光参数（保留当前明暗模式）"
            >
              <RotateCcw size={12} />
              <span>恢复默认</span>
            </button>
          )}
        </div>
        <div className={`style-swatch-grid ${compact ? 'compact' : ''}`} role="radiogroup" aria-label="色彩风格">
          {COLOR_STYLE_PRESETS.map((preset) => {
            const active = value.colorStyle === preset.id;
            return (
              <button
                key={preset.id}
                type="button"
                role="radio"
                aria-checked={active}
                className={`style-swatch-card ${active ? 'active' : ''}`}
                onClick={() => update({ colorStyle: preset.id })}
              >
                <div
                  className="style-swatch-preview"
                  style={{ background: isDark ? preset.swatchDark : preset.swatchLight }}
                >
                  <span
                    className="style-swatch-dot"
                    style={{ background: isDark ? preset.accentDark : preset.accentLight }}
                  />
                </div>
                <span className="style-swatch-title">{preset.label}</span>
                {!compact && <span className="style-swatch-desc">{preset.desc}</span>}
              </button>
            );
          })}
        </div>
      </div>

      <div className={`slider-grid ${compact ? 'compact' : ''}`}>
        <label className="slider-row">
          <span className="slider-head">
            <span className="slider-label">玻璃不透明度</span>
            <span className="slider-val tabular">{value.glassOpacity}%</span>
          </span>
          <input
            type="range"
            className="glass-slider"
            min={18}
            max={94}
            step={1}
            value={value.glassOpacity}
            aria-label="玻璃不透明度"
            style={{ background: sliderTrackBackground(value.glassOpacity, 18, 94) }}
            onChange={(e) => update({ glassOpacity: Number(e.target.value) })}
          />
        </label>

        <label className="slider-row">
          <span className="slider-head">
            <span className="slider-label">背景辉光强度</span>
            <span className="slider-val tabular">
              {value.glowIntensity === 0 ? '关闭' : `${value.glowIntensity}%`}
            </span>
          </span>
          <input
            type="range"
            className="glass-slider"
            min={0}
            max={100}
            step={1}
            value={value.glowIntensity}
            aria-label="背景辉光强度"
            style={{ background: sliderTrackBackground(value.glowIntensity, 0, 100) }}
            onChange={(e) => update({ glowIntensity: Number(e.target.value) })}
          />
        </label>

        <label className="slider-row">
          <span className="slider-head">
            <span className="slider-label">磨砂模糊半径</span>
            <span className="slider-val tabular">
              {value.blurPx === 0 ? '关闭' : `${value.blurPx} px`}
            </span>
          </span>
          <input
            type="range"
            className="glass-slider"
            min={0}
            max={48}
            step={1}
            value={value.blurPx}
            aria-label="磨砂模糊半径"
            style={{ background: sliderTrackBackground(value.blurPx, 0, 48) }}
            onChange={(e) => update({ blurPx: Number(e.target.value) })}
          />
        </label>

        <label className="slider-row">
          <span className="slider-head">
            <span className="slider-label">边缘高光与描边</span>
            <span className="slider-val tabular">
              {value.rimIntensity === 0 ? '极简' : `${value.rimIntensity}%`}
            </span>
          </span>
          <input
            type="range"
            className="glass-slider"
            min={0}
            max={100}
            step={1}
            value={value.rimIntensity}
            aria-label="边缘高光与描边"
            style={{ background: sliderTrackBackground(value.rimIntensity, 0, 100) }}
            onChange={(e) => update({ rimIntensity: Number(e.target.value) })}
          />
        </label>
      </div>
    </div>
  );
}
