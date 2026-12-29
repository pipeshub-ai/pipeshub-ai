'use client';

/**
 * Theme-aware static brand / connector artwork.
 *
 * - Same-origin SVG under `/icons/` or `/assets/`: sanitized and inlined when the file uses
 *   `currentColor`, so the parent `color` CSS prop controls the glyph (same idea as file-type icons).
 * - Otherwise: plain `<img>` in a neutral box (no tile) by default. Use `variant="tiled"` for a padded
 *   square behind the image when needed.
 *
 * Use `mode="bitmap"` to skip fetch (remote `http(s)` URLs or when you want synchronous render only).
 */

import React, { useEffect, useState } from 'react';
import DOMPurify from 'dompurify';

// ---------------------------------------------------------------------------
// URL + SVG helpers (pure)
// ---------------------------------------------------------------------------

/** Folders of static artwork whose SVGs may be fetched and inlined. */
const STATIC_ASSET_PREFIXES = ['/icons/', '/assets/'];

/** Stands in for the page origin, so the server render and the browser give the same answer. */
const PLACEHOLDER_ORIGIN = 'http://page.invalid';

/**
 * The path to fetch when `src` is static artwork of this app, else null. The URL parser decides, as it does for
 * `fetch`: `//host/x.svg` and `/\host/x.svg` name another host, and `/icons/../x` leaves the folder.
 */
function localAssetPath(src: string): string | null {
  const t = src.trim();
  if (!t.startsWith('/')) return null;
  try {
    const url = new URL(t, PLACEHOLDER_ORIGIN);
    if (url.origin !== PLACEHOLDER_ORIGIN) return null;
    if (!STATIC_ASSET_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) return null;
    return url.pathname + url.search;
  } catch {
    return null;
  }
}

function isSvgPath(src: string): boolean {
  return src.trim().toLowerCase().endsWith('.svg');
}

function svgMarkupUsesCurrentColor(svgText: string): boolean {
  return svgText.toLowerCase().includes('currentcolor');
}

function buildInlineSvgMarkup(svgText: string, size: number): string | null {
  // An HTML page answered in place of a missing icon can hold an <svg> too; only an SVG file is inlined.
  const source = new DOMParser().parseFromString(svgText, 'image/svg+xml');
  if (source.documentElement?.tagName.toLowerCase() !== 'svg') return null;

  const clean = DOMPurify.sanitize(svgText, {
    USE_PROFILES: { svg: true },
    // Not needed for a glyph: page-wide CSS, a picture loaded from elsewhere, a link.
    FORBID_TAGS: ['style', 'image', 'a'],
    RETURN_DOM_FRAGMENT: true,
  });
  const root = clean.firstElementChild;
  if (root?.tagName.toLowerCase() !== 'svg') return null;

  // Set on the sanitized element: editing the markup as text afterwards could undo the sanitizing.
  root.setAttribute('width', String(size));
  root.setAttribute('height', String(size));
  root.setAttribute('focusable', 'false');
  root.setAttribute('aria-hidden', 'true');
  root.setAttribute('style', 'display:block');
  return root.outerHTML;
}

// ---------------------------------------------------------------------------
// Fetch cache (dedupe across palette rows / chips)
// ---------------------------------------------------------------------------

const svgTextCache = new Map<string, Promise<string>>();

function loadSvgTextOnce(src: string): Promise<string> {
  const existing = svgTextCache.get(src);
  if (existing) return existing;
  const p = fetch(src).then((r) => {
    if (!r.ok) throw new Error(String(r.status));
    return r.text();
  });
  svgTextCache.set(src, p);
  return p;
}

// ---------------------------------------------------------------------------
// Outer box (flat vs optional tile)
// ---------------------------------------------------------------------------

function tileOuterSize(size: number, tilePadding: number): number {
  return size + tilePadding * 2;
}

function outerIconBoxStyle(params: {
  size: number;
  variant: 'flat' | 'tiled';
  tilePadding: number;
  tileBackground: string;
  tileBorder: string;
}): React.CSSProperties {
  if (params.variant === 'flat') {
    return {
      display: 'inline-flex',
      alignItems: 'center',
      justifyContent: 'center',
      width: params.size,
      minWidth: params.size,
      height: params.size,
      boxSizing: 'border-box',
      flexShrink: 0,
      lineHeight: 0,
    };
  }
  const outer = tileOuterSize(params.size, params.tilePadding);
  return {
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    width: outer,
    minWidth: outer,
    height: outer,
    boxSizing: 'border-box',
    borderRadius: 'var(--radius-1)',
    background: params.tileBackground,
    border: `1px solid ${params.tileBorder}`,
    flexShrink: 0,
  };
}

// ---------------------------------------------------------------------------
// Presentational subcomponents
// ---------------------------------------------------------------------------

type BitmapImgProps = {
  src: string;
  size: number;
  className?: string;
  fallbackSrc?: string;
  variant: 'flat' | 'tiled';
  tilePadding: number;
  tileBackground: string;
  tileBorder: string;
};

function BitmapImg({
  src,
  size,
  className,
  fallbackSrc,
  variant,
  tilePadding,
  tileBackground,
  tileBorder,
}: BitmapImgProps) {
  return (
    <span
      className={className}
      style={outerIconBoxStyle({ size, variant, tilePadding, tileBackground, tileBorder })}
    >
      <img
        src={src}
        width={size}
        height={size}
        alt=""
        style={{ objectFit: 'contain', display: 'block' }}
        onError={(e) => {
          if (!fallbackSrc) return;
          e.currentTarget.onerror = null;
          e.currentTarget.src = fallbackSrc;
        }}
      />
    </span>
  );
}

type InlineSvgProps = {
  html: string;
  size: number;
  color: string;
  className?: string;
};

function InlineSvgMarkUp({ html, size, color, className }: InlineSvgProps) {
  return (
    <span
      className={className}
      style={{
        color,
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        flexShrink: 0,
        lineHeight: 0,
        width: size,
        height: size,
      }}
      // Sanitized by `buildInlineSvgMarkup`.
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}

export type ThemeableAssetIconMode = 'auto' | 'bitmap';

export type ThemeableAssetIconVariant = 'flat' | 'tiled';

export type ThemeableAssetIconProps = {
  src: string;
  size: number;
  /** Used when SVG is inlined with `currentColor`. */
  color?: string;
  className?: string;
  fallbackSrc?: string;
  /**
   * `auto` — SVG under `/icons/` or `/assets/`: try `currentColor` inline, else `<img>`.
   * Any other `src`, or `bitmap`: `<img>` only (no fetch).
   */
  mode?: ThemeableAssetIconMode;
  /** `flat` (default): no square behind the glyph. `tiled`: padded square + border (legacy). */
  variant?: ThemeableAssetIconVariant;
  tilePadding?: number;
  tileBackground?: string;
  tileBorder?: string;
};

type AutoSvgBodyProps = Omit<ThemeableAssetIconProps, 'mode'> & {
  /** `src` as resolved by `localAssetPath`; the only thing that is fetched. */
  assetPath: string;
  variant: ThemeableAssetIconVariant;
  tilePadding: number;
  tileBackground: string;
  tileBorder: string;
};

function AutoLocalSvg({
  src,
  assetPath,
  size,
  color,
  className,
  fallbackSrc,
  variant,
  tilePadding,
  tileBackground,
  tileBorder,
}: AutoSvgBodyProps) {
  const [phase, setPhase] = useState<'loading' | 'inline' | 'bitmap'>('loading');
  const [inlineHtml, setInlineHtml] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setPhase('loading');
    setInlineHtml(null);

    loadSvgTextOnce(assetPath)
      .then((text) => {
        if (cancelled) return;
        if (svgMarkupUsesCurrentColor(text)) {
          const html = buildInlineSvgMarkup(text, size);
          if (html) {
            setInlineHtml(html);
            setPhase('inline');
            return;
          }
        }
        setPhase('bitmap');
      })
      .catch(() => {
        if (!cancelled) setPhase('bitmap');
      });

    return () => {
      cancelled = true;
    };
  }, [assetPath, size]);

  if (phase === 'loading') {
    return (
      <span
        className={className}
        style={{
          ...outerIconBoxStyle({ size, variant, tilePadding, tileBackground, tileBorder }),
          opacity: 0.35,
        }}
        aria-hidden
      />
    );
  }

  if (phase === 'inline' && inlineHtml) {
    return <InlineSvgMarkUp html={inlineHtml} size={size} color={color} className={className} />;
  }

  return (
    <BitmapImg
      src={src}
      size={size}
      className={className}
      fallbackSrc={fallbackSrc}
      variant={variant}
      tilePadding={tilePadding}
      tileBackground={tileBackground}
      tileBorder={tileBorder}
    />
  );
}

// ---------------------------------------------------------------------------
// Public presets + root component
// ---------------------------------------------------------------------------

/** Shared `color` defaults for agent-builder surfaces (spread onto `ThemeableAssetIcon`). Icons render flat (no tile). */
export const themeableAssetIconPresets = {
  agentBuilderSidebar: {
    color: 'var(--text-secondary)',
  },
  agentBuilderCategoryRow: {
    color: 'var(--text-secondary)',
  },
  flowNodeHeader: {
    color: 'var(--text-secondary)',
  },
  flowNodeWell: {
    color: 'var(--agent-flow-text-muted)',
  },
} as const satisfies Record<string, Partial<ThemeableAssetIconProps>>;

const DEFAULT_COLOR = 'var(--slate-11)';
const DEFAULT_TILE_BG = 'var(--gray-2)';
const DEFAULT_TILE_BORDER = 'var(--gray-6)';
const DEFAULT_TILE_PADDING = 3;

export function ThemeableAssetIcon({
  src,
  size,
  color = DEFAULT_COLOR,
  className,
  fallbackSrc,
  mode = 'auto',
  variant = 'flat',
  tilePadding = DEFAULT_TILE_PADDING,
  tileBackground = DEFAULT_TILE_BG,
  tileBorder = DEFAULT_TILE_BORDER,
}: ThemeableAssetIconProps) {
  const assetPath = mode === 'bitmap' || !isSvgPath(src) ? null : localAssetPath(src);

  if (assetPath === null) {
    return (
      <BitmapImg
        src={src}
        size={size}
        className={className}
        fallbackSrc={fallbackSrc}
        variant={variant}
        tilePadding={tilePadding}
        tileBackground={tileBackground}
        tileBorder={tileBorder}
      />
    );
  }

  return (
    <AutoLocalSvg
      src={src}
      assetPath={assetPath}
      size={size}
      color={color}
      className={className}
      fallbackSrc={fallbackSrc}
      variant={variant}
      tilePadding={tilePadding}
      tileBackground={tileBackground}
      tileBorder={tileBorder}
    />
  );
}
