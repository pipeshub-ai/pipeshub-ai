import { apiClient } from '@/lib/api';
import type { KnowledgeLimit } from '@/app/components/knowledge-limit';
import type {
  CreatePatApiResponse,
  CreatePatPayload,
  PatListApiResponse,
  PatScopesApiResponse,
  UpdatePatKnowledgeLimitResponse,
} from './types';

const BASE_URL = '/api/v1/personal-access-tokens';

export const PatApi = {
  /**
   * List the calling user's own personal access tokens.
   * GET /api/v1/personal-access-tokens
   */
  async listTokens(): Promise<PatListApiResponse> {
    const { data } = await apiClient.get<PatListApiResponse>(BASE_URL);
    return data;
  },

  /**
   * Scopes the caller may grant a new personal access token (depends on their role).
   * GET /api/v1/personal-access-tokens/scopes
   */
  async getScopes(): Promise<PatScopesApiResponse> {
    const { data } = await apiClient.get<PatScopesApiResponse>(
      `${BASE_URL}/scopes`
    );
    return data;
  },

  /**
   * Create a personal access token. The response carries the raw token
   * exactly once — the caller must show/copy it now.
   * POST /api/v1/personal-access-tokens
   */
  async createToken(body: CreatePatPayload): Promise<CreatePatApiResponse> {
    const { data } = await apiClient.post<CreatePatApiResponse>(
      BASE_URL,
      body
    );
    return data;
  },

  /**
   * Change what one of the calling user's own tokens can see; null for
   * everything they can see. The token itself does not change.
   * PATCH /api/v1/personal-access-tokens/:id
   */
  async updateKnowledgeLimit(
    id: string,
    knowledgeLimit: KnowledgeLimit | null
  ): Promise<UpdatePatKnowledgeLimitResponse> {
    const { data } = await apiClient.patch<UpdatePatKnowledgeLimitResponse>(
      `${BASE_URL}/${id}`,
      { knowledgeLimit },
      // The access panel words its own error, including when the outcome is unknown.
      { suppressErrorToast: true }
    );
    return data;
  },

  /**
   * Revoke one of the calling user's own personal access tokens.
   * DELETE /api/v1/personal-access-tokens/:id
   */
  async revokeToken(id: string, reason?: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${id}`, {
      data: reason ? { reason } : undefined,
    });
  },
};

export interface AgentSignIn {
  id: string;
  status: 'claimed' | 'consumed';
  created_at: string;
  updated_at: string;
}

export const AgentSignInApi = {
  /** GET /api/v1/agent/registrations: the agents the calling user approved. */
  async list(): Promise<AgentSignIn[]> {
    const { data } = await apiClient.get<{ registrations: AgentSignIn[] }>(
      '/api/v1/agent/registrations'
    );
    return data.registrations ?? [];
  },

  /** DELETE /api/v1/agent/registrations/:id */
  async revoke(id: string): Promise<void> {
    await apiClient.delete(`/api/v1/agent/registrations/${id}`);
  },
};
