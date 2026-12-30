import type { GraphNode } from '../types';

export interface PreviewedRecord {
  id: string;
  name: string;
}

/** The record a node stands for, when it is one with a file to show: not a folder, a team or a symbol. */
export function previewableRecord(node: GraphNode | undefined): PreviewedRecord | null {
  if (!node || node.kind !== 'record' || node.properties?.isFolder === true || !node.id.startsWith('record:')) return null;
  return { id: node.id.slice('record:'.length), name: node.label || node.id };
}
