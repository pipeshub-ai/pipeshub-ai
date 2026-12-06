import { apiClient, type ProcessedError } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { classifyGraphFailure } from './errors';
import type {
  CodeLines,
  CodeRepoInfo,
  ExpandRequest,
  ExpandResponse,
  PathRequest,
  PathResponse,
  ResolveRequest,
  ResolveResponse,
  RevalidateRequest,
  RevalidateResponse,
  SearchMatch,
  SearchMatches,
  SearchRequest,
} from './types';

const BASE_URL = '/api/v1/graph';
const CODE_URL = '/api/v1/code-graph';

// The parser's filler kinds have no name of their own ("imports:@38ce6710"), so the picture names them by their file.
const FILLER_KINDS = new Set(['imports', 'statements', 'comment', 'header']);

/**
 * A name a person can read for a node the server could only label with a hash. A file's imports stand for the file
 * (it is the file that imports something), and its loose statements are its top-level code.
 */
export function readableNode<N extends { kind?: string; file?: string; label?: string }>(node: N): N {
  if (!node.kind || !FILLER_KINDS.has(node.kind) || !node.file) return node;
  const file = node.file.split('/').pop();
  if (node.kind === 'imports') return { ...node, label: file };
  if (node.kind === 'statements') return { ...node, label: i18n.t('graph.ui.topLevelNode', { file }) };
  return { ...node, label: i18n.t('graph.ui.fillerNode', { kind: node.kind, file }) };
}

/**
 * The page words every failure it can act on in its own notices, so the app-wide error toast (which stays up until
 * dismissed) is for the one case the page leaves to it: a refused session (401, 403).
 */
export const pageHandlesFailure = (error: ProcessedError): boolean => classifyGraphFailure(error) !== 'refused';
const own = { suppressErrorToast: pageHandlesFailure };

/** The explorer's reads. Access is decided by the server for the caller's own token; nothing here filters. */
export const GraphApi = {
  async expand(body: ExpandRequest, signal?: AbortSignal): Promise<ExpandResponse> {
    const { data } = await apiClient.post<ExpandResponse>(`${BASE_URL}/expand`, body, { signal, ...own });
    return { ...data, nodes: (data.nodes ?? []).map(readableNode) };
  },

  async resolve(body: ResolveRequest, signal?: AbortSignal): Promise<ResolveResponse> {
    const { data } = await apiClient.post<ResolveResponse>(`${BASE_URL}/resolve`, body, { signal, ...own });
    return data;
  },

  async repos(signal?: AbortSignal): Promise<CodeRepoInfo[]> {
    const { data } = await apiClient.get<{ repos?: CodeRepoInfo[] }>(`${CODE_URL}/repos`, { signal, ...own });
    return data?.repos ?? [];
  },

  /** Identifier search only: its hits carry the address (repo, file, qualified name) that resolve turns into a node. */
  async search(body: SearchRequest, signal?: AbortSignal): Promise<SearchMatches> {
    const { data } = await apiClient.post<{ matches?: SearchMatch[]; truncated?: boolean }>(
      `${CODE_URL}/search`,
      { mode: 'identifier', limit: 20, ...body },
      { signal, ...own },
    );
    const matches: SearchMatches = (data?.matches ?? []).filter((m) => m.file_path && m.qualified_name);
    matches.truncated = Boolean(data?.truncated);
    return matches;
  },

  async path(body: PathRequest, signal?: AbortSignal): Promise<PathResponse> {
    const { data } = await apiClient.post<PathResponse>(`${BASE_URL}/path`, body, { signal, ...own });
    return { ...data, nodes: (data.nodes ?? []).map(readableNode), edges: data.edges ?? [] };
  },

  /** Lines `from`..`to` of a record's file, through the same access check as every code read. */
  async readLines(recordId: string, from: number, to: number, includeTests: boolean, signal?: AbortSignal): Promise<CodeLines | null> {
    const { data } = await apiClient.post<{ blocks?: { start_line: number; code: string }[]; web_url?: string }>(
      `${CODE_URL}/read`,
      { record_id: recordId, lines: `${from}-${to}`, include_tests: includeTests },
      { signal, ...own },
    );
    const block = data?.blocks?.[0];
    return block ? { startLine: block.start_line, code: block.code, webUrl: data.web_url } : null;
  },

  async knowledgeSearch(query: string, signal?: AbortSignal): Promise<{ id: string; label?: string; kind?: string }[]> {
    const { data } = await apiClient.post<{ nodes?: { id: string; label?: string; kind?: string }[] }>(
      `${BASE_URL}/search`,
      { source: 'knowledge', query, limit: 20 },
      { signal, ...own },
    );
    return data?.nodes ?? [];
  },

  async accessPath(nodeId: string, signal?: AbortSignal): Promise<{ nodes: { id: string; label?: string; kind?: string }[]; edges: { from: string; to: string; type: string }[] }> {
    const { data } = await apiClient.post<{ nodes?: { id: string; label?: string; kind?: string }[]; edges?: { from: string; to: string; type: string }[] }>(
      `${BASE_URL}/access-path`,
      { source: 'knowledge', nodeId },
      { signal, ...own },
    );
    return { nodes: data?.nodes ?? [], edges: data?.edges ?? [] };
  },

  async revalidate(body: RevalidateRequest, signal?: AbortSignal): Promise<RevalidateResponse> {
    const { data } = await apiClient.post<RevalidateResponse>(`${BASE_URL}/revalidate`, body, { signal, ...own });
    return data;
  },
};
