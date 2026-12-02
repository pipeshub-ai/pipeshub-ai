import type { GraphNode, NodeId } from '../types';

const basename = (path?: string): string => (path ? path.split('/').pop() ?? path : '');

/**
 * The name each node is shown by: its label, made unique within the view. A name that appears twice gets its file
 * ("constructor · dom.ts"); when the file cannot tell them apart either (two `fire`s in event.ts, a file's loose
 * statements, whose label already names the file), it gets the line instead.
 */
export function displayLabels(nodes: Record<NodeId, GraphNode>): Record<NodeId, string> {
  const byLabel = new Map<string, GraphNode[]>();
  for (const n of Object.values(nodes)) {
    const label = n.label ?? n.id;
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
  return out;
}
