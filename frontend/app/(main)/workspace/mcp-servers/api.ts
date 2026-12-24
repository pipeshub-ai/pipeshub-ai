import { apiClient } from '@/lib/api';
import { REVEAL_PARAMS } from '@/lib/hooks/use-secret-reveal-available';
import { desktopAuthorizeParams } from '@/lib/electron';
import type {
  McpAuthenticatePayload,
  McpCatalogResponse,
  McpCategory,
  McpPopularServer,
  McpInstancesResponse,
  McpLogoResponse,
  McpLogosResponse,
  McpMyServerEntry,
  McpMyServersResponse,
  McpOAuthAuthorizationUrlResponse,
  McpOAuthCallbackResponse,
  McpOAuthConfigPayload,
  McpOAuthConfigResponse,
  McpOAuthDiscoveryResult,
  McpServerInstance,
  McpServerInstancePayload,
  McpServerTemplate,
  McpSuccessResponse,
  McpToolRules,
  McpToolsResponse,
} from './types';
import { observeMcpDeployment } from './hub/deployment';

const BASE_URL = '/api/v1/mcp-servers';

export const McpServersApi = {
  // ── Catalog (read-only, in-memory templates) ──

  async getCatalog(params?: { page?: number; limit?: number; search?: string; category?: McpCategory }): Promise<McpCatalogResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/catalog`, { params });
    return data;
  },

  /** The organization's servers people signed in to, most used first (counts only). */
  async getPopular(limit = 6): Promise<McpPopularServer[]> {
    const { data } = await apiClient.get<{ servers: McpPopularServer[] }>(`${BASE_URL}/popular`, { params: { limit } });
    return data.servers ?? [];
  },

  async getCatalogTemplate(typeId: string): Promise<McpServerTemplate> {
    const { data } = await apiClient.get(`${BASE_URL}/catalog/${encodeURIComponent(typeId)}`);
    return data;
  },

  // ── Instances ──

  /** Admin only: the organization's servers. */
  async listInstances(): Promise<McpInstancesResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/instances`);
    return data;
  },

  async createInstance(payload: McpServerInstancePayload): Promise<McpServerInstance> {
    // The form shows the reason itself (on a field, or in one toast), so the global toast stays off.
    const { data } = await apiClient.post(`${BASE_URL}/instances`, payload, { suppressErrorToast: true });
    return data;
  },

  async getInstance(instanceId: string): Promise<McpServerInstance> {
    const { data } = await apiClient.get(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}`);
    return data;
  },

  async updateInstance(
    instanceId: string,
    payload: McpServerInstancePayload,
  ): Promise<McpServerInstance & { credentialsReset?: boolean }> {
    const { data } = await apiClient.put(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}`, payload, {
      suppressErrorToast: true,
    });
    return data;
  },

  /**
   * Recovery after a lost SECRET_KEY: deletes the org's MCP server records that cannot be read (admin session only).
   * Answers each deleted record with the agents (of the caller's org) that had it attached and have now lost it.
   */
  async deleteUnreadableInstances(): Promise<
    McpSuccessResponse & { deleted: { instanceId: string; referencingAgents: { id: string; name: string }[] }[] }
  > {
    const { data } = await apiClient.post(`${BASE_URL}/instances/delete-unreadable`, { replaceUnreadable: true });
    return data;
  },

  async deleteInstance(instanceId: string): Promise<McpSuccessResponse & { _id: string }> {
    const { data } = await apiClient.delete(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}`);
    return data;
  },

  // ── Logos (custom servers only) ──

  /** Read wherever a server is drawn, with MCP off too: a failure only shows the letter instead, so no toast. */
  async getLogos(): Promise<McpLogosResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/logos`, { suppressErrorToast: true });
    return data;
  },

  /** `logo` is a data URL; the server keeps a PNG it draws from it and returns that. */
  async setLogo(instanceId: string, logo: string): Promise<McpLogoResponse> {
    const { data } = await apiClient.put(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/logo`, { logo });
    return data;
  },

  async removeLogo(instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.delete(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/logo`);
    return data;
  },

  // ── Auth — API token / headers ──

  async authenticate(instanceId: string, payload: McpAuthenticatePayload): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/authenticate`, payload);
    return data;
  },

  async updateCredentials(instanceId: string, payload: McpAuthenticatePayload): Promise<McpSuccessResponse> {
    const { data } = await apiClient.put(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/credentials`, payload);
    return data;
  },

  async removeCredentials(instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.delete(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/credentials`);
    return data;
  },

  async autoAuthenticate(instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/auto-authenticate`);
    return data;
  },

  async reauthenticate(instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/reauthenticate`);
    return data;
  },

  // ── OAuth + DCR ──

  async getOAuthAuthorizationUrl(instanceId: string, baseUrl?: string): Promise<McpOAuthAuthorizationUrlResponse> {
    const { data } = await apiClient.get(
      `${BASE_URL}/instances/${encodeURIComponent(instanceId)}/oauth/authorize`,
      { params: { ...(baseUrl ? { baseUrl } : {}), ...desktopAuthorizeParams() } }
    );
    return data;
  },

  async completeOAuthCallback(params: { code: string; state: string }): Promise<McpOAuthCallbackResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/oauth/callback`, { params });
    return data;
  },

  async refreshOAuthToken(instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/oauth/refresh`);
    return data;
  },

  async getOAuthConfig(instanceId: string): Promise<McpOAuthConfigResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/oauth-config`);
    return data;
  },

  /** Stored OAuth client id and secret in full. Only where the deployment allows it. */
  async revealOAuthConfig(instanceId: string): Promise<McpOAuthConfigResponse> {
    const { data } = await apiClient.get(
      `${BASE_URL}/instances/${encodeURIComponent(instanceId)}/oauth-config`,
      { params: REVEAL_PARAMS },
    );
    return data;
  },

  async updateOAuthConfig(instanceId: string, payload: McpOAuthConfigPayload): Promise<McpSuccessResponse> {
    const { data } = await apiClient.put(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/oauth-config`, payload);
    return data;
  },

  /** Live probe — does this server URL support OAuth DCR, and what are its real endpoints? */
  async discoverOAuthMetadata(url: string): Promise<McpOAuthDiscoveryResult> {
    const { data } = await apiClient.post(`${BASE_URL}/oauth/discover`, { url });
    return data;
  },

  // ── Discovery / consumption ──

  /** `quiet`: the caller says what failed itself, so the API client raises no toast. */
  async getMyMcpServers(includeTools = true, { quiet = false }: { quiet?: boolean } = {}): Promise<McpMyServersResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/my-mcp-servers`, { params: { includeTools }, suppressErrorToast: quiet });
    observeMcpDeployment(data);
    return data;
  },

  /** Live unless `cached`, which answers from the tool cache when it has the list. */
  async getInstanceTools(instanceId: string, { cached = false }: { cached?: boolean } = {}): Promise<McpToolsResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/tools`, {
      params: cached ? { cached: true } : undefined,
      // A 409 (the server asks for a sign-in) and a 400 with a reasonCode (the server failed) are explained
      // where the tools would be; a toast would repeat them.
      suppressErrorToast: (error) => error.statusCode === 409 || (error.statusCode === 400 && Boolean(error.reasonCode)),
    });
    return data;
  },

  // ── Tool approval rules ──

  /** The caller's own rules, applied in all their chats. */
  async getMyToolRules(instanceId: string): Promise<McpToolRules> {
    const { data } = await apiClient.get(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/my-tool-rules`);
    return data;
  },

  async updateMyToolRules(instanceId: string, rules: McpToolRules): Promise<McpToolRules> {
    const { data } = await apiClient.put(`${BASE_URL}/instances/${encodeURIComponent(instanceId)}/my-tool-rules`, rules);
    return data;
  },

  // ── Agent-scoped (service-account agent) credentials ──
  // Mirrors the personal-scoped methods above one-to-one; Node forwards these to
  // Python's `/agents/{agentKey}/...` routes (`mcp_servers.py`), which independently
  // re-checks agent edit access regardless of the scope gate applied at the route layer.

  async getAgentMcpServers(agentKey: string, includeTools = true): Promise<McpMyServersResponse> {
    const { data } = await apiClient.get(`${BASE_URL}/agents/${encodeURIComponent(agentKey)}`, {
      params: { includeTools },
    });
    return data;
  },

  async authenticateAgentInstance(
    agentKey: string,
    instanceId: string,
    payload: McpAuthenticatePayload
  ): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(
      `${BASE_URL}/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/authenticate`,
      payload
    );
    return data;
  },

  async updateAgentInstanceCredentials(
    agentKey: string,
    instanceId: string,
    payload: McpAuthenticatePayload
  ): Promise<McpSuccessResponse> {
    const { data } = await apiClient.put(
      `${BASE_URL}/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/credentials`,
      payload
    );
    return data;
  },

  async removeAgentInstanceCredentials(agentKey: string, instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.delete(
      `${BASE_URL}/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/credentials`
    );
    return data;
  },

  async reauthenticateAgentInstance(agentKey: string, instanceId: string): Promise<McpSuccessResponse> {
    const { data } = await apiClient.post(
      `${BASE_URL}/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/reauthenticate`
    );
    return data;
  },

  async getAgentOAuthAuthorizationUrl(
    agentKey: string,
    instanceId: string,
    baseUrl?: string
  ): Promise<McpOAuthAuthorizationUrlResponse> {
    const { data } = await apiClient.get(
      `${BASE_URL}/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/oauth/authorize`,
      { params: { ...(baseUrl ? { baseUrl } : {}), ...desktopAuthorizeParams() } }
    );
    return data;
  },

  /** Pages are not needed here — agent MCP server lists are org-instance-bounded (small); find by id. */
  async findAgentMcpServerByInstanceId(agentKey: string, instanceId: string): Promise<McpMyServerEntry | undefined> {
    const { instances } = await this.getAgentMcpServers(agentKey, false);
    return instances.find((i) => i._id === instanceId);
  },
};
