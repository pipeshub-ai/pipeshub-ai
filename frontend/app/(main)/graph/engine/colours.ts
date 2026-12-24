import { colourFor, PALETTE } from '@/app/(main)/data-explorer/engine/palette';
import { kindKey, type Family } from '../model/families';
import type { GraphNode } from '../types';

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
  light: { calls: '#6550b9', types: '#c2410c', binds: '#c2410c', imports: '#0d65c2', members: '#656c73' },
  dark: { calls: '#a89bff', types: '#ff9a5c', binds: '#ff9a5c', imports: '#78b4ff', members: '#9ba1a6' },
};

// A pill's fill by kind, quiet enough that its name reads in the theme's own text colour.
export const KIND_FILL: Record<'light' | 'dark', { type: string; callable: string; other: string }> = {
  light: { type: '#e8eefe', callable: '#e3f4ec', other: '#f1f2f4' },
  dark: { type: '#1c2a4d', callable: '#16332a', other: '#25282c' },
};

// What the nodes are drawn in: the data explorer's palette, one fixed entry per kind, so a class, a function, a file
// and a folder never share a hue (a hash of the name can). Kinds not listed fall back to the explorer's own pick.
const KIND_SLOT: Record<string, number> = {
  function: 0, method: 5, class: 1, interface: 9, enum: 11, module: 7, variable: 6, constant: 6, imports: 6,
  file: 2, folder: 3, app: 4, record_group: 10, user: 7,
};
export const nodeColour = (kind: string): string => (kind in KIND_SLOT ? PALETTE[KIND_SLOT[kind]] : colourFor(kind));

/** The kind a node is drawn and listed as: a knowledge record is a file or a folder, any other node keeps its own kind. */
export const drawnKind = (node: Pick<GraphNode, 'id' | 'kind' | 'properties'>): string => kindKey(node) || node.id.split(':')[0] || 'node';
