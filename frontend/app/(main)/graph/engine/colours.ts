import type { Family } from '../model/families';

// Node colours by kind: one place for the drawing and the legend, so they cannot drift apart.
export const KIND_COLOUR: Record<string, string> = {
  function: '#3f8f6b',
  method: '#3f8f6b',
  class: '#4f6fd0',
  interface: '#4f6fd0',
  imports: '#6b6b6b',
};
export const DEFAULT_COLOUR = '#5f6f6a';

// Lines by family, per theme. The canvas cannot read the theme's display-p3 colour values, so the hues are written
// out here. A named link's verb is drawn in its line's hue, so each holds 4.5:1 against its page, as text must.
export const FAMILY_COLOUR: Record<'light' | 'dark', Record<Family, string>> = {
  light: { calls: '#6550b9', types: '#c2410c', imports: '#0d65c2', members: '#656c73' },
  dark: { calls: '#a89bff', types: '#ff9a5c', imports: '#78b4ff', members: '#9ba1a6' },
};

// A pill's fill by kind, quiet enough that its name reads in the theme's own text colour.
export const KIND_FILL: Record<'light' | 'dark', { type: string; callable: string; other: string }> = {
  light: { type: '#e8eefe', callable: '#e3f4ec', other: '#f1f2f4' },
  dark: { type: '#1c2a4d', callable: '#16332a', other: '#25282c' },
};
