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
    // An answer without its links or its page is not a graph: fail it like any failed read, so the view says so and offers a retry.
    if (!data || !Array.isArray(data.edges) || !data.page) throw new Error('Malformed graph response');
    return { ...data, nodes: (data.nodes ?? []).map(readableNode), anchors: data.anchors ?? [] };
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
  /** Functions and methods nothing else in the repository calls: the places a graph can start. */
  async entryPoints(repo: string, signal?: AbortSignal): Promise<{ qualified_name: string; file_path: string; reason?: string }[]> {
    const { data } = await apiClient.post<{ entry_points?: { qualified_name?: string; file_path?: string; reason?: string }[] }>(
      `${CODE_URL}/entry-points`,
      { repo, limit: 12 },
      { signal, ...own },
    );
    return (data?.entry_points ?? []).filter((p): p is { qualified_name: string; file_path: string; reason?: string } =>
      Boolean(p.file_path && p.qualified_name));
  },

  /** The files and folders at one path in a repository. `select` is `/` for the root, or `src/` for a folder. */
  async repoListing(repo: string, select: string, signal?: AbortSignal): Promise<{ files: { path: string }[]; directories: { path: string; select: string; files: number }[] }> {
    const { data } = await apiClient.post<{ files?: { path?: string }[]; directories?: { path?: string; select?: string; files?: number }[] }>(
      `${CODE_URL}/query`,
      { repo, select, limit: 20 },
      { signal, ...own },
    );
    return {
      files: (data?.files ?? []).filter((f): f is { path: string } => Boolean(f.path)),
      directories: (data?.directories ?? []).filter((d): d is { path: string; select: string; files: number } => Boolean(d.path && d.select)),
    };
  },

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
    const blocks = data?.blocks ?? [];
    if (!blocks.length) return null;
    // A range over lines no span holds comes back as one block per run; blank lines keep the numbering right.
    const lines: string[] = [];
    for (const block of blocks) {
      while (lines.length < block.start_line - blocks[0].start_line) lines.push('');
      lines.push(...block.code.split('\n'));
    }
    return { startLine: blocks[0].start_line, code: lines.join('\n'), webUrl: data.web_url };
  },

  async knowledgeSearch(query: string, signal?: AbortSignal): Promise<{ id: string; label?: string }[]> {
    const { data } = await apiClient.post<{ nodes?: { id: string; label?: string }[] }>(
      `${BASE_URL}/search`, { source: 'knowledge', query, limit: 20 }, { signal, ...own },
    );
    return data?.nodes ?? [];
  },

  async accessPath(nodeId: string, signal?: AbortSignal): Promise<{ nodes: { id: string; label?: string }[] }> {
    const { data } = await apiClient.post<{ nodes?: { id: string; label?: string }[] }>(
      `${BASE_URL}/access-path`, { source: 'knowledge', nodeId }, { signal, ...own },
    );
    return { nodes: data?.nodes ?? [] };
  },

  async revalidate(body: RevalidateRequest, signal?: AbortSignal): Promise<RevalidateResponse> {
    const { data } = await apiClient.post<RevalidateResponse>(`${BASE_URL}/revalidate`, body, { signal, ...own });
    return data;
  },
};
