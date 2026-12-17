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
    return { ok: true, message: 'healthy' };
  }
  const unavailable = unavailableBeforeCheck(response, 'check the AI model');
  if (unavailable) {
    return { ok: false, message: unavailable.message, unavailable };
  }
  const data = (response?.data ?? {}) as {
    message?: string;
    error?: { message?: string };
  };
  return {
    ok: false,
    message: data.message || data.error?.message || 'Health check failed',
    status: response?.statusCode,
  };
}
