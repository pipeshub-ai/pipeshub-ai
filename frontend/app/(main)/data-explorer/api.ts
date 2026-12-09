import { apiClient, type ProcessedError } from '@/lib/api';
import type {
  ExpandRequest,
  ExplorerSession,
  ExplorerStatus,
  FailureKind,
  GraphPage,
  GraphSchema,
  NodeDetail,
  SearchRequest,
  SessionReason,
} from './types';

const BASE = '/api/v1/data-explorer';
export const SESSION_HEADER = 'X-Data-Explorer-Session';

/** What a failed read means for the page. 412 is the server's "no explorer session"; the login itself is fine. */
export function classifyFailure(error: unknown): FailureKind {
  const status = (error as ProcessedError | undefined)?.statusCode;
  switch (status) {
    case 412:
      return 'session';
    case 401:
    case 403:
      return 'refused';
    case 404:
      return 'notFound';
    case 422:
      return 'tooSlow';
    case 429:
      return 'rateLimited';
    case 400:
      return 'invalid';
    default:
      return 'unavailable';
  }
}

// The page words every failure in its own notices; the app-wide toast would stay up until dismissed.
const quiet = { suppressErrorToast: () => true };

function withSession(session: ExplorerSession) {
  return { headers: { [SESSION_HEADER]: session.token }, ...quiet };
}

/** The explorer's reads. The server decides what may be seen; nothing here filters or keeps data. */
export const DataExplorerApi = {
  /** `null` when the server has the explorer off (404). */
  async status(): Promise<ExplorerStatus | null> {
    try {
      const { data } = await apiClient.get<ExplorerStatus>(`${BASE}/status`, quiet);
      return data;
    } catch (error) {
      if ((error as ProcessedError)?.statusCode === 404) return null;
      throw error;
    }
  },

  async startSession(reason: SessionReason, minutes: number): Promise<ExplorerSession> {
    const { data } = await apiClient.post<Omit<ExplorerSession, 'reason'>>(`${BASE}/session`, { reason, minutes }, quiet);
    return { ...data, reason };
  },

  async schema(session: ExplorerSession): Promise<GraphSchema> {
    const { data } = await apiClient.post<GraphSchema>(`${BASE}/graph/schema`, {}, withSession(session));
    return data;
  },

  async search(session: ExplorerSession, body: SearchRequest): Promise<GraphPage> {
    const { data } = await apiClient.post<GraphPage>(`${BASE}/graph/search`, body, withSession(session));
    return { nodes: data.nodes ?? [], edges: data.edges ?? [], nextCursor: data.nextCursor ?? null };
  },

  async node(session: ExplorerSession, collection: string, id: string): Promise<NodeDetail> {
    const { data } = await apiClient.post<NodeDetail>(`${BASE}/graph/node`, { collection, id }, withSession(session));
    return data;
  },

  async expand(session: ExplorerSession, body: ExpandRequest): Promise<GraphPage> {
    const { data } = await apiClient.post<GraphPage>(`${BASE}/graph/expand`, body, withSession(session));
    return { nodes: data.nodes ?? [], edges: data.edges ?? [], nextCursor: data.nextCursor ?? null };
  },
};

export type DataExplorerApiType = typeof DataExplorerApi;
