import { AppConfig } from '../../tokens_manager/config/config';
import {
  AICommandOptions,
  AIServiceCommand,
} from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { AIServiceResponse } from '../constants/constants';
import { unavailableBeforeCheck } from './health-check-relay';

/** What one model's health check is told about it besides its provider and configuration. */
export interface HealthCheckFlags {
  isMultimodal: boolean;
  isReasoning: boolean;
  isDefault: boolean;
  contextLength?: number | null;
  becomesActive?: boolean;
  /** The admin's mark that the model runs on this network: a Private AI mode refuses a model checked without it. */
  locality?: 'local';
  /** The caller saves the endpoint the check answers with (see `correctedEndpoint`). */
  correctEndpoint?: boolean;
  /** The save sets a custom reasoning effort: refuse it unless the provider takes it as typed. */
  checkReasoningEffort?: boolean;
}

/**
 * The endpoint the AI service found working in place of the one `configuration` sent: an
 * OpenAI-compatible base URL missing /v1, which it answers with only when asked (`correctEndpoint`).
 * Only the sent endpoint with /v1 added is taken, so a check can never move a model to another host.
 */
export function correctedEndpoint(
  data: unknown,
  configuration: unknown,
): string | undefined {
  const endpoint = (data as { endpoint?: unknown } | null | undefined)
    ?.endpoint;
  const sent = (configuration as { endpoint?: unknown } | null | undefined)
    ?.endpoint;
  if (typeof endpoint !== 'string' || typeof sent !== 'string') {
    return undefined;
  }
  // The lookbehind keeps this linear on a long run of slashes.
  return endpoint === `${sent.trim().replace(/(?<!\/)\/+$/, '')}/v1`
    ? endpoint
    : undefined;
}

/**
 * Ask the AI service whether one model answers (`POST /api/v1/health-check/{modelType}`).
 * `timeoutMs` overrides the AI service call's default, for a check that may
 * wait on a model loading on a slow host.
 */
export async function healthCheckModel(
  appConfig: AppConfig,
  headers: Record<string, string>,
  modelType: string,
  provider: string,
  configuration: Record<string, unknown>,
  flags: HealthCheckFlags,
  timeoutMs?: number,
): Promise<{
  ok: boolean;
  message: string;
  unavailable?: Error;
  status?: number;
  endpoint?: string;
  reasonCode?: string;
}> {
  const options: AICommandOptions = {
    uri: `${appConfig.aiBackend}/api/v1/health-check/${encodeURIComponent(modelType)}`,
    method: HttpMethod.POST,
    headers,
    body: {
      provider,
      configuration,
      modelType,
      ...flags,
    },
    ...(timeoutMs !== undefined ? { timeoutMs } : {}),
  };
  const response = (await new AIServiceCommand(options).execute()) as
    AIServiceResponse | undefined;
  if (response?.statusCode === 200) {
    const endpoint = flags.correctEndpoint
      ? correctedEndpoint(response.data, configuration)
      : undefined;
    return { ok: true, message: 'healthy', ...(endpoint ? { endpoint } : {}) };
  }
  const unavailable = unavailableBeforeCheck(response, 'check the AI model');
  if (unavailable) {
    return { ok: false, message: unavailable.message, unavailable };
  }
  const data = (response?.data ?? {}) as {
    message?: string;
    error?: { message?: string };
    details?: { error_code?: unknown };
  };
  const reasonCode = data.details?.error_code;
  return {
    ok: false,
    message: data.message || data.error?.message || 'Health check failed',
    status: response?.statusCode,
    ...(typeof reasonCode === 'string' ? { reasonCode } : {}),
  };
}
