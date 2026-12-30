import type { GraphEdge, GraphNode, NodeId } from '../types';

const basename = (path?: string): string => (path ? path.split('/').pop() ?? path : '');

/** A symbol's own name, owner first (`Emitter.fire`), from its qualified name; a placeholder keeps its label. */
function nameOf(n: GraphNode): string {
  const qualified = n.qualifiedName?.replace(/^[a-z_]+:/, '');
  return qualified && !/[@#]/.test(qualified) ? qualified : (n.label ?? n.id);
}

/**
 * The name each node is shown by: its owner-qualified name (or label), made unique within the view. A name that appears twice gets its file
 * ("constructor · dom.ts"); when the file cannot tell them apart either (two `fire`s in event.ts, a file's loose
 * statements, whose label already names the file), it gets the line instead. Same-name knowledge items (two `Docs`
 * folders) get their parent's name, and failing that a short id suffix, never the whole id.
 */
export function displayLabels(nodes: Record<NodeId, GraphNode>, edges: Record<string, GraphEdge> = {}): Record<NodeId, string> {
  const byLabel = new Map<string, GraphNode[]>();
  for (const n of Object.values(nodes)) {
    const label = nameOf(n);
    byLabel.set(label, [...(byLabel.get(label) ?? []), n]);
  }
  const out: Record<NodeId, string> = {};
  for (const [label, same] of byLabel) {
    const files = new Set(same.map((n) => basename(n.file)));
    for (const n of same) {
      const file = basename(n.file);
      const line = n.line ? `:${n.line}` : '';
      if (same.length === 1 || !file) out[n.id] = label;
      else if (label.includes(file)) out[n.id] = `${label}${line}`;
      else out[n.id] = files.size === same.length ? `${label} · ${file}` : `${label} · ${file}${line}`;
    }
  }
  // The item a neighbour edge says holds this one (the knowledge graph's PARENT_CHILD runs parent to child).
  const parentOf = (n: GraphNode): string | undefined => {
    const edge = Object.values(edges).find((e) => e.type === 'PARENT_CHILD' && e.to === n.id && nodes[e.from]);
    return edge ? nameOf(nodes[edge.from]) : undefined;
  };
  // A knowledge id is a kind and a uuid: four characters of it tell siblings apart. A code id is short already.
  const shortId = (id: string): string => (id.startsWith('block:') ? id : `#${id.replace(/^[a-z_]+:/, '').slice(0, 4)}`);
  // Rarely file and line collide too (index.ts:1 in two packages): the whole path, then the parent, then the id, tells them apart.
  const passes = [
    (n: GraphNode) => (n.file ? `${nameOf(n)} · ${n.file}${n.line ? `:${n.line}` : ''}` : out[n.id]),
    (n: GraphNode) => (parentOf(n) ? `${out[n.id]} · ${parentOf(n)}` : out[n.id]),
    (n: GraphNode) => `${out[n.id]} · ${shortId(n.id)}`,
  ];
  for (const pass of passes) {
    const seen = new Map<string, number>();
    for (const name of Object.values(out)) seen.set(name, (seen.get(name) ?? 0) + 1);
    for (const n of Object.values(nodes)) if ((seen.get(out[n.id]) ?? 0) > 1) out[n.id] = pass(n);
  }
  return out;
}
