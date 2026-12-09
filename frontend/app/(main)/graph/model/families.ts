// The kinds of link the explorer tells apart, in one place: the canvas, the chips, the details panel and the
// table all read these, so a colour, a word or a grouping cannot drift between them.

export type Family = 'calls' | 'types' | 'imports' | 'members';

/** Which end of a link the anchor is: `in` is a link that points at it (its callers), `out` one it makes. */
export type Side = 'in' | 'out';

/** In the order the groups are stacked and the chips are listed. */
export const FAMILIES: readonly Family[] = ['calls', 'types', 'imports', 'members'];

/** Every edge type the server may show (the graph view's ALLOWED_EDGE_TYPES), by family. */
export const FAMILY_TYPES: Record<Family, readonly string[]> = {
  calls: ['CALLS', 'INDIRECT_CALL'],
  types: ['INHERITS', 'IMPLEMENTS', 'OVERRIDES'],
  imports: ['IMPORTS', 'IMPORTS_FROM', 'EXPORTS', 'RE_EXPORTS'],
  // How a class names its members and a file its definitions: structure, not behaviour, so off unless asked for.
  members: ['METHOD', 'DEFINES', 'CONTAINS'],
};

export const DEFAULT_FAMILIES: readonly Family[] = ['calls', 'types', 'imports'];

export const SIDES: readonly Side[] = ['in', 'out'];

const FAMILY_OF: Record<string, Family> = Object.fromEntries(
  FAMILIES.flatMap((family) => FAMILY_TYPES[family].map((type) => [type, family])),
);

export const familyOf = (type: string): Family | null => FAMILY_OF[type] ?? null;

/** The Radix hue each family's lines and words are drawn in. Text uses step 11, lines step 10. */
export const FAMILY_HUE: Record<Family, string> = {
  calls: 'violet',
  types: 'orange',
  imports: 'blue',
  members: 'gray',
};

/**
 * The families a filter shows. An empty filter is the default set; otherwise a family is on when any of its types
 * is asked for, so a link that names only INHERITS still shows the inheritance group.
 */
export function enabledFamilies(edgeTypes: readonly string[]): Family[] {
  if (edgeTypes.length === 0) return [...DEFAULT_FAMILIES];
  const asked = new Set(edgeTypes);
  return FAMILIES.filter((family) => FAMILY_TYPES[family].some((type) => asked.has(type)));
}

/** The edge types to ask the server for, for one family under a filter: the filter's own, or the whole family. */
export function typesFor(family: Family, edgeTypes: readonly string[]): string[] {
  if (edgeTypes.length === 0) return [...FAMILY_TYPES[family]];
  const asked = new Set(edgeTypes);
  return FAMILY_TYPES[family].filter((type) => asked.has(type));
}

/**
 * The filter after a family is turned on or off. A family that stays keeps the types the filter named for it; one
 * turned on comes whole. The last family cannot be turned off: an empty filter means the default set, not nothing.
 */
export function toggleFamily(edgeTypes: readonly string[], family: Family): string[] {
  const current = enabledFamilies(edgeTypes);
  const next = current.includes(family) ? current.filter((f) => f !== family) : [...current, family];
  if (next.length === 0) return [...edgeTypes];
  const types = FAMILIES.filter((f) => next.includes(f)).flatMap((f) => (current.includes(f) ? typesFor(f, edgeTypes) : [...FAMILY_TYPES[f]]));
  // The default set is written as no filter at all, so a plain link stays plain; a narrower pick within it stays as written.
  const defaults = DEFAULT_FAMILIES.flatMap((f) => FAMILY_TYPES[f]);
  return types.length === defaults.length && defaults.every((t) => types.includes(t)) ? [] : types;
}

/** The filter that shows one family only. */
export const onlyFamily = (family: Family): string[] => [...FAMILY_TYPES[family]];

/** i18n key for how a link reads from one end: `out` "calls", `in` "called by". */
export const linkWordKey = (type: string, side: Side): string => `graph.link.${type}.${side}`;

/** i18n key for a group's heading: "Called by", "Calls", "Subtypes and overrides", … */
export const groupTitleKey = (family: Family, side: Side): string => `graph.group.${side}.${family}`;

export const familyLabelKey = (family: Family): string => `graph.family.${family}`;
