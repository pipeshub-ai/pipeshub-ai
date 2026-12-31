import { apiClient } from '@/lib/api';
import type { Dashboard, DashboardCapabilities, DashboardList, ResultsAnswer, ResultsRequest } from './types';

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

  async remove(id: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${encodeURIComponent(id)}`, quiet);
  },
};
