import type { AppearanceSettings, ColorStyle, ThemeMode } from '../types/api';

const APPEARANCE_STORAGE_KEY = 'claudevm-studio-appearance-v2';
const PREV_APPEARANCE_KEY = 'claudevm-studio-appearance-v1';
const LEGACY_THEME_KEY = 'claudevm-studio-theme';

export interface ColorStyleMeta {
  id: ColorStyle;
  label: string;
  desc: string;
  swatchLight: string;
  swatchDark: string;
  accentLight: string;
  accentDark: string;
  satBase: number;
  satSpan: number;
}

export const COLOR_STYLE_PRESETS: ColorStyleMeta[] = [
  {
    id: 'apple',
    label: '苹果柔光',
    desc: '默认・弱化版 iOS 27 液态玻璃',
    swatchLight: 'linear-gradient(135deg, #dce9fb 0%, #ecf0fa 48%, #f3e4dc 100%)',
    swatchDark: 'linear-gradient(135deg, #2b2935 0%, #16263f 52%, #242140 100%)',
    accentLight: '#cf6d4b',
    accentDark: '#df8c6f',
    satBase: 122,
    satSpan: 64,
  },
  {
    id: 'cool',
    label: '苹果冰蓝',
    desc: '清透冰雾与经典系统蓝',
    swatchLight: 'linear-gradient(135deg, #dbeafe 0%, #e8f1fb 55%, #93c5fd 100%)',
    swatchDark: 'linear-gradient(135deg, #0e1a2e 0%, #173052 55%, #2563eb 100%)',
    accentLight: '#007aff',
    accentDark: '#3b95ff',
    satBase: 120,
    satSpan: 55,
  },
  {
    id: 'warm',
    label: '暖陶雅致',
    desc: '羊皮纸柔光与 Claude 暖陶',
    swatchLight: 'linear-gradient(135deg, #f6efe6 0%, #efe2d3 55%, #e2b89e 100%)',
    swatchDark: 'linear-gradient(135deg, #1b1512 0%, #33251d 55%, #b86245 100%)',
    accentLight: '#c56342',
    accentDark: '#df8d70',
    satBase: 118,
    satSpan: 48,
  },
  {
    id: 'neutral',
    label: '极简石墨',
    desc: '低饱和纯中性玻璃',
    swatchLight: 'linear-gradient(135deg, #f2f3f5 0%, #e5e7eb 55%, #d5d9e0 100%)',
    swatchDark: 'linear-gradient(135deg, #12151a 0%, #232832 58%, #343b47 100%)',
    accentLight: '#2b3039',
    accentDark: '#e2e6ed',
    satBase: 106,
    satSpan: 24,
  },
];

/** Default: refined, softened Apple iOS 27 Liquid Glass (translucent, balanced, non-glaring) */
export const DEFAULT_APPEARANCE: AppearanceSettings = {
  theme: 'light',
  colorStyle: 'apple',
  glassOpacity: 46,
  blurPx: 28,
  glowIntensity: 40,
  rimIntensity: 48,
};

function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, Math.round(value)));
}

function isColorStyle(v: unknown): v is ColorStyle {
  return v === 'apple' || v === 'cool' || v === 'warm' || v === 'neutral';
}

function isThemeMode(v: unknown): v is ThemeMode {
  return v === 'light' || v === 'dark';
}

export function loadInitialAppearance(): AppearanceSettings {
  try {
    const raw = window.localStorage.getItem(APPEARANCE_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<AppearanceSettings>;
      return {
        theme: isThemeMode(parsed.theme) ? parsed.theme : DEFAULT_APPEARANCE.theme,
        colorStyle: isColorStyle(parsed.colorStyle) ? parsed.colorStyle : DEFAULT_APPEARANCE.colorStyle,
        glassOpacity: clamp(parsed.glassOpacity ?? DEFAULT_APPEARANCE.glassOpacity, 18, 94),
        blurPx: clamp(parsed.blurPx ?? DEFAULT_APPEARANCE.blurPx, 0, 48),
        glowIntensity: clamp(parsed.glowIntensity ?? DEFAULT_APPEARANCE.glowIntensity, 0, 100),
        rimIntensity: clamp(parsed.rimIntensity ?? DEFAULT_APPEARANCE.rimIntensity, 0, 100),
      };
    }
    // Preserve previous light/dark choice when migrating to the refined Apple default
    const prevRaw = window.localStorage.getItem(PREV_APPEARANCE_KEY);
    if (prevRaw) {
      const prev = JSON.parse(prevRaw) as Partial<AppearanceSettings>;
      if (isThemeMode(prev.theme)) {
        return { ...DEFAULT_APPEARANCE, theme: prev.theme };
      }
    }
    const legacyTheme = window.localStorage.getItem(LEGACY_THEME_KEY);
    if (isThemeMode(legacyTheme)) {
      return { ...DEFAULT_APPEARANCE, theme: legacyTheme };
    }
  } catch {
    // ignore storage errors
  }
  return { ...DEFAULT_APPEARANCE };
}

export function saveAppearance(settings: AppearanceSettings): void {
  try {
    window.localStorage.setItem(APPEARANCE_STORAGE_KEY, JSON.stringify(settings));
    window.localStorage.setItem(LEGACY_THEME_KEY, settings.theme);
  } catch {
    // ignore storage errors
  }
}

export function applyAppearanceToDom(settings: AppearanceSettings): void {
  const root = document.documentElement;
  root.setAttribute('data-theme', settings.theme);
  root.setAttribute('data-style', settings.colorStyle);

  const isDark = settings.theme === 'dark';
  const preset = COLOR_STYLE_PRESETS.find((p) => p.id === settings.colorStyle) ?? COLOR_STYLE_PRESETS[0];

  const op = clamp(settings.glassOpacity, 18, 94) / 100;
  const blur = clamp(settings.blurPx, 0, 48);
  const glow = clamp(settings.glowIntensity, 0, 100) / 100;
  const rim = clamp(settings.rimIntensity, 0, 100) / 100;

  // Translucent smoked-glass range in dark mode, airy luminous white crystal in light mode
  const surfaceAlpha = isDark ? (0.14 + op * 0.68) : (0.18 + op * 0.72);
  const surfaceHiAlpha = Math.min(0.95, surfaceAlpha + (isDark ? 0.08 : 0.14));
  const surfaceMidAlpha = isDark ? Math.max(0.10, surfaceAlpha - 0.05) : Math.max(0.14, surfaceAlpha - 0.08);
  const surfaceStrongAlpha = Math.min(0.95, surfaceAlpha + 0.10);
  const pillAlpha = Math.min(0.94, surfaceAlpha + (isDark ? 0.08 : 0.16));
  const innerAlpha = isDark ? (0.12 + op * 0.44) : (0.14 + op * 0.46);
  const inputAlpha = isDark ? (0.26 + op * 0.50) : (0.28 + op * 0.54);

  // Subtle top diagonal milky sheen for genuine Liquid Glass optical lift in dark mode
  const sheenAlpha = isDark ? (0.015 + rim * 0.085) : 0;

  // Backdrop blur & balanced color saturation (avoids harsh 210% blow-out at default)
  const backdropSat = Math.round(preset.satBase + glow * preset.satSpan);
  const pillBlur = Math.round(blur * 0.78);

  // Ambient orb opacity & status dot halo (0 = completely clean flat gradient)
  const orbOpacity = glow === 0 ? 0 : Number(Math.pow(glow, 0.92).toFixed(3));
  const dotGlowPx = glow === 0 ? 0 : Number((1.5 + glow * 8.0).toFixed(1));
  const dotGlowAlpha = glow === 0 ? 0 : Number((0.12 + glow * 0.65).toFixed(3));
  const brandGlowAlpha = glow === 0 ? 0 : Number((0.10 + glow * 0.30).toFixed(3));

  // Beveled outer rim vs softer nested inner hairline for clean spatial hierarchy
  const borderAlpha = isDark
    ? (0.04 + rim * 0.22)
    : (0.28 + rim * 0.68);
  const borderInnerAlpha = isDark
    ? (0.03 + rim * 0.115)
    : (0.04 + rim * 0.105);
  const outerOutlineAlpha = isDark
    ? (0.18 + rim * 0.22)
    : (0.045 + rim * 0.065);
  const specTopAlpha = isDark
    ? (rim * 0.46)
    : (0.24 + rim * 0.74);
  const specSideAlpha = isDark
    ? (rim * 0.20)
    : (0.12 + rim * 0.48);
  const specBottomAlpha = isDark
    ? (rim * 0.08)
    : (0.02 + rim * 0.04);
  const specInnerTopAlpha = isDark
    ? (rim * 0.18)
    : (0.22 + rim * 0.56);

  const vars: Record<string, string> = {
    '--glass-blur': `${blur}px`,
    '--glass-pill-blur': `${pillBlur}px`,
    '--glass-sat': `${backdropSat}%`,
    '--a-surface': surfaceAlpha.toFixed(3),
    '--a-surface-hi': surfaceHiAlpha.toFixed(3),
    '--a-surface-mid': surfaceMidAlpha.toFixed(3),
    '--a-surface-strong': surfaceStrongAlpha.toFixed(3),
    '--a-pill': pillAlpha.toFixed(3),
    '--a-inner': innerAlpha.toFixed(3),
    '--a-input': inputAlpha.toFixed(3),
    '--a-sheen': sheenAlpha.toFixed(3),
    '--orb-opacity': String(orbOpacity),
    '--dot-glow-px': `${dotGlowPx}px`,
    '--dot-glow-alpha': String(dotGlowAlpha),
    '--brand-glow-alpha': String(brandGlowAlpha),
    '--a-border': borderAlpha.toFixed(3),
    '--a-border-inner': borderInnerAlpha.toFixed(3),
    '--a-outline': outerOutlineAlpha.toFixed(3),
    '--a-spec-top': specTopAlpha.toFixed(3),
    '--a-spec-side': specSideAlpha.toFixed(3),
    '--a-spec-bottom': specBottomAlpha.toFixed(3),
    '--a-spec-inner': specInnerTopAlpha.toFixed(3),
  };

  for (const [key, val] of Object.entries(vars)) {
    root.style.setProperty(key, val);
  }
}

export function isDefaultAppearanceValues(settings: AppearanceSettings): boolean {
  return (
    settings.colorStyle === DEFAULT_APPEARANCE.colorStyle &&
    settings.glassOpacity === DEFAULT_APPEARANCE.glassOpacity &&
    settings.blurPx === DEFAULT_APPEARANCE.blurPx &&
    settings.glowIntensity === DEFAULT_APPEARANCE.glowIntensity &&
    settings.rimIntensity === DEFAULT_APPEARANCE.rimIntensity
  );
}
