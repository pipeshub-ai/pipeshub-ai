import { apiClient } from '@/lib/api';
import type {
  Dashboard,
  DashboardCapabilities,
  DashboardList,
  DraftDescription,
  DraftRequest,
  DraftResults,
  ResultsAnswer,
  ResultsRequest,
  SavedDashboard,
  SaveRequest,
} from './types';

const BASE_URL = '/api/v1/dashboards';

// The page says every failure in its own words, never in the server's: those can hold a word of the dashboard.
const quiet = { suppressErrorToast: true } as const;

/** Every call of the dashboards page. The server decides what may be seen; nothing here keeps an answer. */
export const DashboardsApi = {
  async capabilities(signal?: AbortSignal): Promise<DashboardCapabilities> {
    const { data } = await apiClient.get<DashboardCapabilities>(`${BASE_URL}/capabilities`, { signal, ...quiet });
    return data;
  },

  async list(params: { search?: string; page: number; limit: number }, signal?: AbortSignal): Promise<DashboardList> {
    const { data } = await apiClient.get<DashboardList>(BASE_URL, { params, signal, ...quiet });
    return data;
  },

  /** With what each tile counts in words, whose dates and names are the viewer's. */
  async open(id: string, timezone: string, signal?: AbortSignal): Promise<Dashboard> {
    const { data } = await apiClient.get<Dashboard>(`${BASE_URL}/${encodeURIComponent(id)}`, { params: { timezone }, signal, ...quiet });
    return data;
  },

  async results(id: string, request: ResultsRequest, signal?: AbortSignal): Promise<ResultsAnswer> {
    const { data } = await apiClient.post<ResultsAnswer>(`${BASE_URL}/${encodeURIComponent(id)}/results`, request, { signal, ...quiet });
    return data;
  },

  /** What the tiles of a definition count that is not stored, in words. */
  async preview(definition: unknown, timezone: string, signal?: AbortSignal): Promise<DraftDescription> {
    const { data } = await apiClient.post<DraftDescription>(`${BASE_URL}/preview`, { definition, timezone }, { signal, ...quiet });
    return data;
  },

  /** What they show now. */
  async previewResults(request: DraftRequest, signal?: AbortSignal): Promise<DraftResults> {
    const { data } = await apiClient.post<DraftResults>(`${BASE_URL}/preview`, request, { signal, ...quiet });
    return data;
  },

  /** The same key from the same person makes one dashboard, however often it is sent. */
  async create(request: SaveRequest, key: string): Promise<SavedDashboard> {
    const { data } = await apiClient.post<Pick<Dashboard, 'id' | 'version'> & { repeated?: true }>(BASE_URL, request, {
      headers: { 'Idempotency-Key': key }, ...quiet,
    });
    return { dashboard: data, savedBefore: data.repeated === true };
  },

  async remove(id: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${encodeURIComponent(id)}`, quiet);
  },
};
