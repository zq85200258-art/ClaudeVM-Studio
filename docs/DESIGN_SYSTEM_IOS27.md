# iOS 27 Liquid Glass — Design System Spec (`ClaudeVM Studio` v1.2)

## 1. Visual Philosophy

Inspired by Apple's iOS 27 / macOS Liquid Glass aesthetic, tuned for **long-session legibility and visual restraint** rather than aggressive neon bloom:

- **Softened Apple Default (`apple`)**: Retains authentic translucent iOS 27 Liquid Glass refraction, multi-tone daylight/midnight ambient glow, and beveled specular rims — toned down from harsh neon bloom (`glass_opacity: 46%`, `blur_px: 28 px`, `glow_intensity: 40%`, `rim_intensity: 48%`).
- **Four Color Style Presets (`data-style`)**:
  - `apple` (**Default — 苹果柔光**): Softened iOS 27 Liquid Glass with restrained warm/sky/lavender depth and muted Claude terracotta accent (`#cf6d4b` / `#e09276`). Dragging `glow_intensity` up to `80–100%` restores vivid aurora refraction.
  - `cool` (**苹果冰蓝**): Classic macOS/iOS frost blue (`#0070e6` / `#68b0ff`) over glacier mist.
  - `warm` (**暖陶雅致**): Soft parchment / espresso tint with warm terracotta accent.
  - `neutral` (**极简石墨**): Optional low-saturation monochrome pearl / graphite glass.
- **Live Optical Sliders (CSS Custom Properties, persisted in `localStorage` `v2`)**:
  - `glass_opacity` (`18–94%`, default `46%`): Controls frosted surface alpha (`--a-surface`, `--a-inner`, `--a-pill`, `--a-input`).
  - `blur_px` (`0–48 px`, default `28 px`): Controls `backdrop-filter` blur radius (`--glass-blur`).
  - `glow_intensity` (`0–100%`, default `40%`): Controls ambient background orb opacity (`--orb-opacity`, `0%` turns orbs completely off) and status-dot halos.
  - `rim_intensity` (`0–100%`, default `48%`): Controls outer specular border alpha (`--a-border`), inner softer nested border alpha (`--a-border-inner`, dark hairline in Light Mode to avoid white-on-white bleed), and top/left inner specular bevel.
- **Clear Outer-vs-Inner Depth Hierarchy**: Nested sub-tiles (`inner-tile`, `hop-node`, `step-pill`, `sidebar-footer`) always receive softer border and specular opacity than outer `glass-surface` containers to prevent wireframe clutter.

## 2. Semantic Status Tokens

| Token | Light Mode | Dark Mode | Meaning |
| :--- | :--- | :--- | :--- |
| `--ok` / `--ok-dot` | `#15803d` / `#22c55e` | `#6bd995` / `#34c759` | Verified exit IP, daemon online, logged in |
| `--warn` / `--warn-dot` | `#a16207` / `#eab308` | `#e9c964` / `#eab308` | Approaching quota, high RAM, stale heartbeat |
| `--danger` / `--danger-dot` | `#c81e1e` / `#ef4444` | `#f38882` / `#ef4444` | Exit mismatch, breaker tripped, gateway down |
| `--info` / `--info-dot` | `#1d5fc4` / `#2563eb` | `#85bbf9` / `#3b82f6` | Active connection / probing / sync |

Badge backgrounds stay soft (`0.10–0.13` alpha) so status pills remain readable without competing against primary actions.

## 3. Typography & Numeric Precision

- **UI Font Stack**: `-apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Segoe UI Variable", "Microsoft YaHei UI", sans-serif`
- **Tabular Figures (`font-variant-numeric: tabular-nums`)**: Applied to all IPs, ports, latency (`ms`), RAM (`GB`), quota gauges, slider readouts, and heartbeat timers.

## 4. Motion & WinForms RDP Z-Order Safety

- **Spring Curve**: `--ease-spring: cubic-bezier(0.22, 1, 0.36, 1)` (`180ms–280ms`), honoring `prefers-reduced-motion`.
- **Safe RDP Stage Framing**: Expanded sidebar is `244px` (`78px` collapsed); top bar is `56px`. Opening the floating quick Appearance popover on the `Desktop` tab sets `overlayOpen = true` and hides the native WinForms RDP HWND via `update_rdp_layout({ visible: false, hidden: true })` so HTML controls are never clipped behind the native window.
