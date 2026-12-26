import { apiClient } from '@/lib/api';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { streamSSEGet, streamSSERequest, type SSEEvent, type SSEStreamingOptions } from '@/lib/api/streaming';
import { REVEAL_PARAMS } from '@/lib/hooks/use-secret-reveal-available';
import { apiErrorBody, apiErrorStatus } from '@/lib/api/caught-api-error';
import { StreamError, readableServerMessage } from '@/lib/api/stream-errors';
import type {
  AllModelsResponse,
  DiscoveryResponse,
  DownloadProgressPayload,
  ModelRoleAssignment,
  ModelRolesResponse,
  ModelsByTypeResponse,
  IdentityForwardingSettings,
  IdentityPolicy,
  IdentityPreview,
  RegistryResponse,
} from './types';
import {
  readAiModePreview,
  readAiModeRefusal,
  readAiModeStatus,
  readStep,
  type AiModeApplyOutcome,
  type AiModePreview,
  type AiModeProgress,
  type AiModeRefusal,
  type AiModeRequest,
  type AiModeStatus,
} from './ai-mode-types';

const BASE = '/api/v1/configurationManager';

/** SWR keys of the AI-model reads. The registry is the server's provider catalog: no write changes it. */
export const AI_MODEL_KEYS = {
  registry: (capability?: string) => [SWR_NS.aiModelRegistry, capability ?? 'all'] as const,
  all: [SWR_NS.aiModelConfig, 'all'] as const,
  roles: [SWR_NS.aiModelConfig, 'roles'] as const,
};

/** Refreshes every cached view of the configured models (settings, chat model lists, speech). */
const invalidateModelConfig = () => revalidateSwrNamespace(SWR_NS.aiModelConfig);

export const AIModelsApi = {
  // Registry endpoints (proxied to Python backend)
  getRegistry: async (params?: { search?: string; capability?: string }) => {
    const { data } = await apiClient.get<RegistryResponse>(`${BASE}/ai-models/registry`, {
      params,
    });
    return data;
  },

  discoverModels: async (body: {
    provider: string;
    capability?: string;
    configuration?: Record<string, unknown>;
    modelKey?: string;
    query?: string;
  }, signal?: AbortSignal) => {
    const { data } = await apiClient.post<DiscoveryResponse>(`${BASE}/ai-models/discover`, body, {
      signal,
    });
    return data;
  },

  batchAddModels: (
    body: {
      modelType: string;
      provider: string;
      configuration: Record<string, unknown>;
      models: Array<{
        model: string;
        modelFriendlyName?: string;
        isMultimodal: boolean;
        isReasoning: boolean;
        contextLength?: number | null;
        configuration?: Record<string, unknown>;
      }>;
      defaultModel?: string;
      connectionId?: string;
      /** Explicit recovery of unreadable stored models: admin sessions only, every secret field fresh. */
      replaceUnreadable?: boolean;
      /** One declaration for the endpoint every model in the batch shares. */
      locality?: 'local';
      /** Fields an edition adds to the add request. */
      [field: string]: unknown;
    },
    options: SSEStreamingOptions,
    // Rows fail one by one through onError while others are saved, so refresh however it ends.
  ) => streamSSERequest(`${BASE}/ai-models/providers/batch`, body, options).finally(invalidateModelConfig),

  rotateConnectionCredentials: async (connectionId: string, configuration: Record<string, unknown>) => {
    const { data } = await apiClient.put(
      `${BASE}/ai-models/connections/${encodeURIComponent(connectionId)}/credentials`,
      { configuration },
    );
    invalidateModelConfig();
    return data;
  },

  setConnectionIdentityForwarding: async (
    connectionId: string,
    settings: IdentityForwardingSettings,
  ) => {
    const { data } = await apiClient.put(
      `${BASE}/ai-models/connections/${encodeURIComponent(connectionId)}/identity-forwarding`,
      settings,
    );
    invalidateModelConfig();
    return data;
  },

  getIdentityPolicy: async () => {
    const { data } = await apiClient.get<{ policy: IdentityPolicy; damaged?: boolean }>(
      `${BASE}/ai-models/identity-policy`,
    );
    return { policy: data.policy, damaged: data.damaged === true };
  },

  putIdentityPolicy: async (policy: IdentityPolicy) => {
    const { data } = await apiClient.put<{ policy: IdentityPolicy }>(
      `${BASE}/ai-models/identity-policy`,
      policy,
    );
    return data.policy;
  },

  previewIdentity: async (body: {
    connectionId?: string;
    workload?: string;
    configuration?: Record<string, unknown>;
  }) => {
    const { data } = await apiClient.post<IdentityPreview>(`${BASE}/ai-models/identity/preview`, body);
    return data;
  },

  // CRUD endpoints (existing Node.js backend)
  getAllModels: async () => {
    const { data } = await apiClient.get<AllModelsResponse>(`${BASE}/ai-models`);
    return data;
  },

  getModelsByType: async (modelType: string) => {
    const { data } = await apiClient.get<ModelsByTypeResponse>(
      `${BASE}/ai-models/${modelType}`
    );
    return data;
  },

  /** Stored configuration of one model, credentials included. Only where the deployment allows it. */
  revealModelConfiguration: async (modelType: string, modelKey: string) => {
    const { data } = await apiClient.get<ModelsByTypeResponse>(
      `${BASE}/ai-models/${modelType}`,
      { params: REVEAL_PARAMS }
    );
    const model = data?.models?.find((m) => m.modelKey === modelKey);
    return (model?.configuration ?? {}) as Record<string, unknown>;
  },

  addProvider: async (payload: {
    modelType: string;
    provider: string;
    modelName?: string;
    configuration: Record<string, unknown>;
    isMultimodal?: boolean;
    isReasoning?: boolean;
    isDefault?: boolean;
    contextLength?: number | null;
    /** Explicit recovery of unreadable stored models: admin sessions only, every secret field fresh. */
    replaceUnreadable?: boolean;
    locality?: 'local';
    /** Fields an edition adds to the add request. */
    [field: string]: unknown;
  }) => {
    const { modelName, ...rest } = payload;
    const body =
      payload.provider === 'default' && modelName
        ? { ...rest, configuration: { model: modelName } }
        : rest;
    // The model dialog shows the check failure itself; the global toast would
    // repeat it under a generic "Invalid Request" title.
    const { data } = await apiClient.post(`${BASE}/ai-models/providers`, body, {
      suppressErrorToast: true,
    });
    invalidateModelConfig();
    return data;
  },

  updateProvider: async (
    modelType: string,
    modelKey: string,
    payload: {
      provider: string;
      configuration: Record<string, unknown>;
      isMultimodal?: boolean;
      isReasoning?: boolean;
      isDefault?: boolean;
      contextLength?: number | null;
      /** Omitted keeps the stored mark; null removes it. */
      locality?: 'local' | null;
    }
  ) => {
    const { data } = await apiClient.put(
      `${BASE}/ai-models/providers/${modelType}/${modelKey}`,
      payload,
      { suppressErrorToast: true }
    );
    invalidateModelConfig();
    return data;
  },

  deleteProvider: async (modelType: string, modelKey: string) => {
    const { data } = await apiClient.delete(
      `${BASE}/ai-models/providers/${modelType}/${modelKey}`,
      { suppressErrorToast: true }
    );
    invalidateModelConfig();
    return data;
  },

  setDefault: async (modelType: string, modelKey: string) => {
    const { data } = await apiClient.put(
      `${BASE}/ai-models/default/${modelType}/${modelKey}`
    );
    invalidateModelConfig();
    return data;
  },

  // Local embedding model download progress
  prepareModel: async (model: string, trustRemoteCode = false) => {
    const { data } = await apiClient.post<DownloadProgressPayload>(
      `${BASE}/ai-models/prepare-model`,
      { model, trustRemoteCode }
    );
    return data;
  },

  streamDownloadProgress: (
    model: string,
    options: {
      onEvent: (event: SSEEvent<DownloadProgressPayload>) => void;
      onError: (error: Error) => void;
      signal?: AbortSignal;
    }
  ) =>
    streamSSEGet<DownloadProgressPayload>(
      `${BASE}/ai-models/download-progress?model=${encodeURIComponent(model)}`,
      options
    ),

  // Model roles endpoints
  getRoles: async () => {
    const { data } = await apiClient.get<ModelRolesResponse>(`${BASE}/ai-models/roles`);
    return data;
  },

  updateRoles: async (roles: Record<string, ModelRoleAssignment>) => {
    const { data } = await apiClient.put(`${BASE}/ai-models/roles`, { roles });
    return data;
  },
};

/** A refused AI-mode call, already read into a code this build knows or `unavailable`. */
export class AiModeRefusalError extends Error {
  constructor(readonly refusal: AiModeRefusal) {
    super(refusal.message ?? refusal.rawCode ?? refusal.code);
    this.name = 'AiModeRefusalError';
  }
}

function refusalFromApiError(err: unknown): AiModeRefusal {
  const body = apiErrorBody(err);
  return readAiModeRefusal(body, readableServerMessage(body), apiErrorStatus(err));
}

function refusalFromStreamError(error: Error): AiModeRefusal | null {
  if (!(error instanceof StreamError) || error.status === undefined) return null;
  const body = error.body ?? (error.code ? { error: { code: error.code, details: error.details } } : null);
  return readAiModeRefusal(body, error.serverText ? error.message : readableServerMessage(body), error.status);
}

export interface AiModeApplyHandlers {
  onProgress?: (progress: AiModeProgress) => void;
  signal?: AbortSignal;
}

/**
 * How long `PUT /ai-mode` may stay silent before the client gives up on it. The server writes
 * `: keep-alive` well inside this while a health check runs, so silence means a lost connection.
 */
export const AI_MODE_IDLE_TIMEOUT_MS = 45_000;

export const AiModeApi = {
  /** The page shows its own load failure, so the global toast stays quiet. */
  getStatus: async (): Promise<AiModeStatus> => {
    const { data } = await apiClient.get(`${BASE}/ai-mode`, { suppressErrorToast: true });
    return readAiModeStatus(data);
  },

  /** Throws `AiModeRefusalError` for a refusal, and for an answer without a hash to confirm. */
  preview: async (request: AiModeRequest, signal?: AbortSignal): Promise<AiModePreview> => {
    let data: unknown;
    try {
      ({ data } = await apiClient.post(`${BASE}/ai-mode/preview`, request, { suppressErrorToast: true, signal }));
    } catch (err: unknown) {
      throw new AiModeRefusalError(refusalFromApiError(err));
    }
    const preview = readAiModePreview(data);
    if (!preview) throw new AiModeRefusalError({ code: 'unavailable', message: null, reasons: [] });
    return preview;
  },

  /**
   * `PUT /ai-mode`: a 4xx JSON refusal before the stream, else an event stream of `progress`
   * then `done` or `error` (with `: keep-alive` comments between). Resolves with how it ended;
   * a stream that stops without `done` or `error` is `interrupted`, since the save may or may
   * not have happened.
   */
  apply: async (
    request: AiModeRequest & { confirmDiffHash: string },
    handlers: AiModeApplyHandlers = {},
  ): Promise<AiModeApplyOutcome> => {
    let outcome: AiModeApplyOutcome | null = null;
    let failure: Error | null = null;
    let idle = false;
    let sent = false;
    const controller = new AbortController();
    const abortFromCaller = () => controller.abort();
    if (handlers.signal?.aborted) controller.abort();
    handlers.signal?.addEventListener('abort', abortFromCaller, { once: true });
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stillAlive = () => {
      if (timer !== undefined) clearTimeout(timer);
      timer = setTimeout(() => {
        idle = true;
        controller.abort();
      }, AI_MODE_IDLE_TIMEOUT_MS);
    };
    stillAlive();
    await streamSSERequest(`${BASE}/ai-mode`, { ...request }, {
      method: 'PUT',
      signal: controller.signal,
      // A request whose signal is already aborted is never sent.
      onRequest: () => {
        sent = !controller.signal.aborted;
      },
      onResponse: stillAlive,
      onChunk: stillAlive,
      onError: (error) => {
        failure = error;
      },
      onEvent: (event) => {
        if (outcome) return;
        const data = (event.data ?? {}) as Record<string, unknown>;
        if (event.event === 'progress') {
          const step = readStep(data.step);
          handlers.onProgress?.({
            step,
            ...(step === 'unavailable' && typeof data.step === 'string' ? { rawStep: data.step } : {}),
            message: readableServerMessage(data),
          });
        } else if (event.event === 'done') {
          outcome = {
            kind: 'done',
            changed: data.changed === true,
            mode: typeof data.mode === 'string' ? data.mode : null,
            reconciled: data.reconciled === true,
          };
        } else if (event.event === 'error') {
          outcome = { kind: 'refused', refusal: readAiModeRefusal(data, readableServerMessage(data)) };
        }
      },
    }).finally(() => {
      if (timer !== undefined) clearTimeout(timer);
      handlers.signal?.removeEventListener('abort', abortFromCaller);
      invalidateModelConfig();
    });
    if (outcome) return outcome;
    // Failed before the PUT went out (the session could not be refreshed, say): nothing can have been saved.
    if (!sent) {
      return { kind: 'refused', refusal: { code: 'unavailable', message: failure ? (failure as Error).message : null, reasons: [] } };
    }
    if (idle) return { kind: 'interrupted', cause: 'idle', message: null };
    const refused = failure ? refusalFromStreamError(failure) : null;
    if (refused) return { kind: 'refused', refusal: refused };
    return { kind: 'interrupted', cause: 'dropped', message: failure ? (failure as Error).message : null };
  },
};
