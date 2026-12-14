import { describe, it, expect } from 'vitest';
import type { TFunction } from 'i18next';
import { AxiosError, AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { ErrorType, processError, type ProcessedError } from '@/lib/api/api-error';
import {
  extractErrorCode,
  resolveConnectionSecretError,
  resolveModelConfigSaveError,
} from '../resolve-model-config-save-error';

const t = ((key: string) => key) as TFunction;

function processed(partial: Partial<ProcessedError> & Pick<ProcessedError, 'type' | 'message'>): ProcessedError {
  return partial;
}

describe('extractErrorCode', () => {
  it('reads a top-level error_code', () => {
    expect(extractErrorCode({ error_code: 'outbound_connectivity' })).toBe(
      'outbound_connectivity'
    );
  });

  it('walks the Node proxy wrap { error: { details: pythonBody } }', () => {
    const nodeBody = {
      error: {
        message: 'Cannot reach cloud LLM providers from PipesHub.',
        details: {
          status: 'error',
          message: 'Cannot reach cloud LLM providers from PipesHub.',
          details: { error_code: 'outbound_connectivity', provider: 'gemini' },
        },
      },
    };
    expect(extractErrorCode(nodeBody)).toBe('outbound_connectivity');
  });
});

describe('resolveModelConfigSaveError', () => {
  it("shows the model check's out-of-credit reason as the server wrote it", () => {
    // What the Node API answers when the provider account has no credit left: a 400 with the AI service's sentence.
    const reason =
      'The OpenAI account for GPT is out of credit, so the test call was turned down. The API key is fine: ' +
      "add credit or raise the usage limit in the provider's billing settings, then try again. " +
      'OpenAI said: "You exceeded your current quota, please check your plan and billing details."';
    const error = new AxiosError('Request failed with status code 400');
    error.response = {
      status: 400,
      statusText: '',
      data: { error: { status: 'error', message: reason } },
      headers: new AxiosHeaders(),
      config: { headers: new AxiosHeaders() },
    } as never;
    expect(resolveModelConfigSaveError(processError(error as never), t)).toBe(reason);
  });

  it('uses the outbound i18n key when outbound_connectivity is nested on the axios body', () => {
    const pythonMessage = 'Cannot reach cloud LLM providers from PipesHub.';
    const err = processed({
      type: ErrorType.SERVER_ERROR,
      message: pythonMessage,
      originalError: {
        name: 'AxiosError',
        message: 'Request failed',
        response: {
          data: {
            error: {
              message: pythonMessage,
              details: {
                details: { error_code: 'outbound_connectivity' },
              },
            },
          },
        },
      } as ProcessedError['originalError'],
    });
    expect(resolveModelConfigSaveError(err, t)).toBe(
      'workspace.aiModels.configSaveOutboundError'
    );
  });

  it('uses the outbound i18n key when error_code is on processed details', () => {
    const err = processed({
      type: ErrorType.SERVER_ERROR,
      message: '   ',
      details: { error_code: 'outbound_connectivity' },
    });
    expect(resolveModelConfigSaveError(err, t)).toBe(
      'workspace.aiModels.configSaveOutboundError'
    );
  });

  it('maps timeout errors to the timeout i18n key', () => {
    const err = processed({
      type: ErrorType.TIMEOUT_ERROR,
      message: 'Request timed out. Please try again.',
    });
    expect(resolveModelConfigSaveError(err, t)).toBe(
      'workspace.aiModels.configSaveTimeoutError'
    );
  });

  it('maps health_check_timeout to the timeout i18n key', () => {
    const err = processed({
      type: ErrorType.SERVER_ERROR,
      message: 'LLM health check timed out. For cloud providers, verify your API key',
      details: { error_code: 'health_check_timeout' },
    });
    expect(resolveModelConfigSaveError(err, t)).toBe(
      'workspace.aiModels.configSaveTimeoutError'
    );
  });

  it('uses the processed message for other API errors', () => {
    const err = processed({
      type: ErrorType.SERVER_ERROR,
      message: 'Incorrect API key provided',
    });
    expect(resolveModelConfigSaveError(err, t)).toBe('Incorrect API key provided');
  });

  it('uses the fallback key for unknown errors', () => {
    expect(resolveModelConfigSaveError(new Error('boom'), t)).toBe(
      'workspace.aiModels.configSaveErrorFallback'
    );
  });

  it('maps credential_reentry_required to the re-entry i18n key', () => {
    const err = processed({
      type: ErrorType.VALIDATION_ERROR,
      message: 'Enter the credentials again to use this new endpoint.',
      details: { error_code: 'credential_reentry_required' },
    });
    expect(resolveModelConfigSaveError(err, t)).toBe(
      'workspace.aiModels.configSaveCredentialReentry'
    );
  });

  it('maps credential_reentry_required from a real HTTP 400 body after processError', () => {
    const body = {
      status: 'error',
      error_code: 'credential_reentry_required',
      message: 'Enter the credentials again to use this new endpoint.',
    };
    const axiosErr = new AxiosError(
      'Request failed with status code 400',
      'ERR_BAD_REQUEST',
      { headers: {} } as InternalAxiosRequestConfig,
      {},
      { status: 400, data: body, statusText: 'Bad Request', headers: {}, config: {} } as AxiosResponse
    );
    expect(resolveModelConfigSaveError(processError(axiosErr), t)).toBe(
      'workspace.aiModels.configSaveCredentialReentry'
    );
  });
});

describe('resolveModelConfigSaveError: the reason the model check gave, for every status the API answers', () => {
  function failed(status: number, message: string) {
    const error = new AxiosError(`Request failed with status code ${status}`);
    error.response = {
      status,
      statusText: '',
      data: { error: { code: `HTTP_${status}`, message } },
      headers: new AxiosHeaders(),
      config: { headers: new AxiosHeaders() },
    } as never;
    return processError(error as never);
  }

  const reasons: [string, number, string][] = [
    [
      'a spent gateway budget',
      400,
      'The gateway refused the test call because its usage limit has been reached. The key, model and endpoint are fine: raise the limit or try again later. Gateway said: "budget exceeded: 100.0048 >= 100.0000 dollars"',
    ],
    ['an invalid key', 400, 'The API key was rejected. OpenAI said: "Incorrect API key provided."'],
    ['an unknown model', 400, 'The model was not found. OpenAI said: "The model `gpt-6-luna` does not exist."'],
    ['a provider fault', 502, 'OpenAI had a problem answering the test call. This is usually temporary.'],
    ['a timeout', 504, 'OpenAI did not answer the test call in time. Try again.'],
  ];

  it.each(reasons)('shows the server reason for %s (HTTP %#) as written', (_name, status, message) => {
    expect(resolveModelConfigSaveError(failed(status, message), t)).toBe(message);
  });

  it('shows the reason for an invalid key without the key fragment the provider echoed', () => {
    const message = 'The API key was rejected. OpenAI said: "Incorrect API key provided: sk-****6789."';
    expect(resolveModelConfigSaveError(failed(400, message), t)).toBe(
      'The API key was rejected. OpenAI said: "Incorrect API key provided."',
    );
  });

  it('keeps the fixed text only when the server sent no reason at all', () => {
    const error = new AxiosError('Request failed with status code 500');
    error.response = { status: 500, statusText: '', data: {}, headers: new AxiosHeaders(), config: { headers: new AxiosHeaders() } } as never;
    expect(resolveModelConfigSaveError(processError(error as never), t)).toBe('Server error. Please try again later.');
  });
});

describe('the model dialog never shows technical text as the reason', () => {
  const technical = processed({ type: ErrorType.VALIDATION_ERROR, message: 'Traceback (most recent call last): KeyError' });

  it('resolveModelConfigSaveError falls back to its sentence', () => {
    expect(resolveModelConfigSaveError(technical, t)).toBe('workspace.aiModels.configSaveErrorFallback');
  });

  it('resolveConnectionSecretError falls back to its sentence', () => {
    expect(resolveConnectionSecretError(technical, t, 'workspace.aiModels.someFallback')).toBe('workspace.aiModels.someFallback');
  });
});
