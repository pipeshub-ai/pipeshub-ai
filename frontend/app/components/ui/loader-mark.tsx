'use client';

import React from 'react';

// public/lottie-files/Loader.lottie, shape for shape: a 400-unit square, diamonds 88 across, squares 60 across.
const DIAMOND = 'M0 -44L44 0L0 44L-44 0Z';
const SQUARE = 'M-30 -30H30V30H-30Z';
// Clockwise from the bottom, in the order they pulse (the keyframes are loader-mark-0 to -7 in globals.css)
const OUTER: [string, number, number][] = [
  [DIAMOND, 0, 156],
  [SQUARE, -126, 126],
  [DIAMOND, -156, 0],
  [SQUARE, -126, -126],
  [DIAMOND, 0, -156],
  [SQUARE, 126, -126],
  [DIAMOND, 156, 0],
  [SQUARE, 126, 126],
];

/**
 * The page loader's animation drawn in SVG and CSS, so it moves from the page's first HTML on, before any
 * script runs. It matches the `loader` Lottie the chat page plays; use it where a whole page is loading.
 */
export function LoaderMark({ size = 64 }: { size?: number | string }) {
  return (
    <svg className="loader-mark" width={size} height={size} viewBox="0 0 400 400" aria-hidden focusable="false">
      <g transform="translate(200 200)" fill="#047857">
        {OUTER.map(([d, x, y], i) => (
          <g key={i} transform={`translate(${x} ${y})`}>
            <path d={d} className={`loader-mark-${i}`} />
          </g>
        ))}
        <path d={DIAMOND} className="loader-mark-spin" />
      </g>
    </svg>
  );
}

/** Puts every loader mark on the page's clock, so one that replaces another picks up where it was. */
export function syncLoaderMark(e: AnimationEvent): void {
  if (!e.animationName.startsWith('loader-mark-') || !(e.target instanceof Element)) return;
  for (const animation of e.target.getAnimations()) {
    if ((animation as CSSAnimation).animationName?.startsWith('loader-mark-')) animation.startTime = 0;
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('animationstart', syncLoaderMark, true);
  // The mark in the page's first HTML started before this script; bring it onto the same clock
  for (const animation of document.getAnimations?.() ?? []) {
    if ((animation as CSSAnimation).animationName?.startsWith('loader-mark-')) animation.startTime = 0;
  }
}
