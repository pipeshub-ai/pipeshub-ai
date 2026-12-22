'use client';

import type { TFunction } from 'i18next';
import { ErrorType, getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { storedSettingsErrorMessageKey } from '@/lib/api/stored-settings-error';
import { apiErrorBody } from '@/lib/api/caught-api-error';
import { aiModeCodeOf } from './ai-mode-types';

export function extractErrorCode(value: unknown, depth = 0): string | undefined {
  if (depth > 6 || value == null || typeof value !== 'object') return undefined;
  const rec = value as Record<string, unknown>;
  if (typeof rec.error_code === 'string' && rec.error_code.trim()) {
    return rec.error_code.trim();
  }
  for (const key of ['details', 'error']) {
    const nested = extractErrorCode(rec[key], depth + 1);
    if (nested) return nested;
  }
  return undefined;
}

export function resolveModelConfigSaveError(err: unknown, t: TFunction): string {
  const stored = storedSettingsErrorMessageKey(err);
  if (stored) return t(stored);
  if (isProcessedError(err)) {
    const fromDetails = extractErrorCode(err.details);
    const fromAxiosBody = extractErrorCode(
      (err.originalError as { response?: { data?: unknown } } | undefined)?.response?.data
    );
    const code = fromDetails ?? fromAxiosBody;
    if (code === 'outbound_connectivity') {
      return t('workspace.aiModels.configSaveOutboundError');
    }
    if (code === 'credential_reentry_required') {
      return t('workspace.aiModels.configSaveCredentialReentry');
    }
    if (code === 'health_check_timeout' || err.type === ErrorType.TIMEOUT_ERROR) {
      return t('workspace.aiModels.configSaveTimeoutError');
    }

    // The server's words only when written for a reader: never technical text or a credential a provider echoed.
    return getUserFacingErrorMessage(err, t('workspace.aiModels.configSaveErrorFallback'));
  }

  return t('workspace.aiModels.configSaveErrorFallback');
}

/** A connection-wide key or forwarding save; names the models that block it when the connection spans endpoints. */
export function resolveConnectionSecretError(err: unknown, t: TFunction, fallbackKey: string): string {
  if (!isProcessedError(err)) return t(fallbackKey);
  const body = (err.originalError as { response?: { data?: unknown } } | undefined)?.response?.data;
  if (extractErrorCode(body) === 'credential_reentry_required') {
    const { models = [], reference } = body as { models?: { name?: unknown }[]; reference?: { name?: unknown } };
    return t('workspace.aiModels.connectionEndpointsDiffer', {
      models: models.map((model) => String(model.name ?? '')).filter(Boolean).join(', '),
      reference: String(reference?.name ?? ''),
    });
  }
  return getUserFacingErrorMessage(err, t(fallbackKey));
}

/** The save declared the model local, but its endpoint is a public address. */
export function isLocalityRefusal(err: unknown): boolean {
  const code = isProcessedError(err) ? err.code : undefined;
  return code === 'LOCALITY_NOT_PRIVATE' || aiModeCodeOf(apiErrorBody(err)) === 'LOCALITY_NOT_PRIVATE';
}
