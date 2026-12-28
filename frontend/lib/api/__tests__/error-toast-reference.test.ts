import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { i18n } from '@/lib/i18n';
import deDE from '@/lib/i18n/locales/de-DE.json';
import { ErrorType, type ProcessedError } from '../api-error';

const errorToast = vi.fn(() => 'toast-1');
const renewToast = vi.fn();
const openToasts: Array<{ id: string; isExiting: boolean }> = [];

vi.mock('@/lib/store/toast-store', () => ({
  toast: { error: (...args: unknown[]) => errorToast(...args), renew: (...args: unknown[]) => renewToast(...args) },
  useToastStore: { getState: () => ({ toasts: openToasts }) },
  isToastActive: (id: string) => openToasts.some((t) => t.id === id && !t.isExiting),
}));

import { asSentence, showErrorToast } from '../error-toast';
import { claimStoredSettingsError, registerStoredSettingsSurface } from '../stored-settings-error';

beforeEach(() => {
  errorToast.mockClear();
  openToasts.length = 0;
});

function serverError(overrides: Partial<ProcessedError> = {}): ProcessedError {
  return {
    type: ErrorType.SERVER_ERROR,
    message:
      "Something went wrong on PipesHub's side. Please try again; if it keeps happening, ask your admin for help.",
    statusCode: 500,
    ...overrides,
  };
}

describe('the reference an admin can quote', () => {
  it('is shown beside the message, not buried in it', () => {
    showErrorToast(serverError({ requestId: '65f1c2ab9e4d7a3b1c0d8e2f-AbC123' }));

    const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(options.description).toContain("went wrong on PipesHub's side");
    expect(options.description).toContain('Reference: 65f1c2ab9e4d7a3b1c0d8e2f-AbC123');
  });

  it('is left out when the server sent none', () => {
    showErrorToast(serverError());

    const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(options.description).not.toContain('Reference:');
  });
});

describe('a server message without a full stop', () => {
  it('becomes a sentence before the reference', () => {
    showErrorToast(serverError({ message: 'admin access required', statusCode: 403, requestId: 'ref-1' }));

    const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(options.description).toBe('Admin access required. Reference: ref-1');
  });

  it.each(['Still loading…', 'Saved (partly)', 'Name taken: "Ops"', 'Name taken: “Ops”', "Name taken: 'Ops'"])(
    'adds no full stop after an ending the server already closed: %s',
    (message) => {
      showErrorToast(serverError({ message, statusCode: 403, requestId: 'ref-3' }));

      const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
      expect(options.description).toBe(`${message} Reference: ref-3`);
    },
  );

  it('keeps punctuation the server already wrote', () => {
    showErrorToast(serverError({ message: 'Try again later!', statusCode: 403, requestId: 'ref-2' }));

    const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(options.description).toBe('Try again later! Reference: ref-2');
  });
});

describe('the toast title', () => {
  it('is a translated sentence-case title', () => {
    showErrorToast(serverError());

    expect(errorToast.mock.calls[0][0]).toBe('Server error');
  });

  it.each([
    'unreachable', 'timeout', 'refused', 'error', 'auth_expired', 'dcr_failed', 'sign_in_address_invalid', 'pkce_unsupported',
  ])('names the connected service for a 400 whose reason is %s', (reasonCode) => {
    showErrorToast(serverError({ type: ErrorType.VALIDATION_ERROR, statusCode: 400, requestId: 'ref-5', reasonCode }));

    expect(errorToast.mock.calls[0][0]).toBe('Problem with a connected service');
  });

  it.each([undefined, 'NAME_TAKEN'])('calls any other 400 an invalid request (reason %s)', (reasonCode) => {
    showErrorToast(serverError({ type: ErrorType.VALIDATION_ERROR, statusCode: 400, reasonCode }));

    expect(errorToast.mock.calls[0][0]).toBe('Invalid request');
  });

  it('asks for a retry when the server is busy', () => {
    showErrorToast(serverError({ statusCode: 503 }));

    expect(errorToast.mock.calls[0][0]).toBe('The server is busy');
  });

  it('does not ask for a retry when stored settings cannot be read (it never helps)', () => {
    vi.useFakeTimers();
    showErrorToast(serverError({ statusCode: 503, details: { error: { code: 'CONFIG_UNREADABLE' } } }));
    vi.runAllTimers();
    vi.useRealTimers();

    expect(errorToast.mock.calls[0][0]).toBe("Stored settings can't be read");
  });

  it('says nothing when the screen claimed the error to show it in place, so the error is not said twice', async () => {
    const error = serverError({ statusCode: 503, details: { error: { code: 'CONFIG_UNREADABLE' } } });
    showErrorToast(error);
    // The caller's catch runs before the deferred toast does.
    await Promise.resolve();
    expect(claimStoredSettingsError(error)).toBe('unreadable');
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(errorToast).not.toHaveBeenCalled();
  });

  it('says nothing while a screen that shows every such error in place is mounted, and toasts again after', async () => {
    const unregister = registerStoredSettingsSurface();
    showErrorToast(serverError({ statusCode: 409, details: { error: { code: 'CONFIG_CONFLICT' } } }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(errorToast).not.toHaveBeenCalled();

    unregister();
    showErrorToast(serverError({ statusCode: 503, details: { error: { code: 'CONFIG_UNREADABLE' } } }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(errorToast).toHaveBeenCalledTimes(1);
  });
});

describe('the toast title', () => {
  const titleOf = () => (errorToast.mock.calls[0] as [string])[0];

  it('blames a connected service, not PipesHub, for a 502 our API answered', () => {
    showErrorToast(serverError({ statusCode: 502, requestId: 'ref-502', message: 'The email wasn\'t sent.' }));
    expect(titleOf()).toBe('Problem with a connected service');
  });

  it('stays "Server error" for a bare proxy 502', () => {
    showErrorToast(serverError({ statusCode: 502 }));
    expect(titleOf()).toBe('Server error');
  });
});

describe('an error toast that is already open', () => {
  const smtpFailure = (requestId: string) =>
    serverError({
      statusCode: 502,
      requestId,
      message: "The email wasn't sent because the mail (SMTP) server rejected the username or password.",
    });

  it('does not hide a different failure behind it', () => {
    errorToast.mockReturnValueOnce('generic').mockReturnValueOnce('smtp');
    showErrorToast(serverError({ requestId: 'ref-a' }));
    openToasts.push({ id: 'generic', isExiting: false });

    showErrorToast(smtpFailure('ref-b'));

    expect(errorToast).toHaveBeenCalledTimes(2);
    expect((errorToast.mock.calls[1] as [string])[0]).toBe('Problem with a connected service');
  });

  it('absorbs a repeat of the same failure, whatever its reference', () => {
    errorToast.mockReturnValueOnce('smtp-1');
    showErrorToast(smtpFailure('ref-c'));
    openToasts.push({ id: 'smtp-1', isExiting: false });

    showErrorToast(smtpFailure('ref-d'));

    expect(errorToast).toHaveBeenCalledTimes(1);
    expect(renewToast).toHaveBeenCalledWith('smtp-1', { description: expect.stringContaining('ref-d') });
  });
});

describe('the toast lifetime and fallback sentence', () => {
  it('closes on the error default instead of staying until dismissed', () => {
    showErrorToast(serverError());

    const [, options] = errorToast.mock.calls[0] as [string, { duration?: number | null }];
    expect(options).not.toHaveProperty('duration');
  });

  it('says what to do next, from the locale, when the server sent nothing readable', () => {
    showErrorToast(serverError({ message: '' }));

    const [, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(options.description).toBe(
      "The server couldn't finish this. Try again in a moment. If it keeps happening, contact your workspace admin.",
    );
    expect(options.description).not.toMatch(/please/i);
  });

  it('a busy server with nothing readable gets its own sentence, not the title again', () => {
    showErrorToast(serverError({ statusCode: 503, message: '' }));

    const [title, options] = errorToast.mock.calls[0] as [string, { description: string }];
    expect(title).toBe('The server is busy');
    expect(options.description).toBe('Wait a moment, then try again.');
  });
});

describe('the title for a status that had no case of its own', () => {
  it.each([
    [402, ErrorType.CONFLICT, 'errorToast.actionRequired'],
    [410, ErrorType.NOT_FOUND, 'errorToast.notFound'],
    [412, ErrorType.CONFLICT, 'errorToast.actionRequired'],
    [415, ErrorType.VALIDATION_ERROR, 'errorToast.invalidRequest'],
    [501, ErrorType.SERVER_ERROR, 'errorToast.serverError'],
  ])('%i is titled by its kind', async (status, type, titleKey) => {
    const { processError } = await import('../api-error');
    const { AxiosError } = await import('axios');
    const error = new AxiosError('Request failed');
    error.response = { status, data: {}, headers: {}, statusText: '', config: {} } as never;
    const processed = processError(error);
    expect(processed.type).toBe(type);
    showErrorToast(processed);
    const { i18n } = await import('@/lib/i18n');
    const [title] = errorToast.mock.calls[0] as [string];
    expect(title).toBe(i18n.t(titleKey));
  });
});

describe("the reference in the reader's language", () => {
  afterEach(() => i18n.changeLanguage('en-US'));
  const descriptionOf = (index = 0) => (errorToast.mock.calls[index] as [string, { description: string }])[1].description;

  it('uses the language’s own label and word order', async () => {
    await i18n.changeLanguage('de-DE');
    showErrorToast(serverError({ message: 'Indexing is paused', requestId: 'ref-1' }));
    expect(descriptionOf()).toBe(
      deDE.errorToast.withReference.replace('{{message}}', 'Indexing is paused.').replace('{{requestId}}', 'ref-1'),
    );

    await i18n.changeLanguage('zh-CN');
    showErrorToast(serverError({ type: ErrorType.CONFLICT, message: '索引已暂停。', statusCode: 409, requestId: 'ref-2' }));
    expect(descriptionOf(1)).toBe('索引已暂停。 参考编号：ref-2');
  });

  // The server's words are an interpolation value here, so i18next must not read them as a template.
  it.each(['Use {{requestId}} as the ID.', 'Say $t(apiError.busy) to retry.', 'Quota: 5 files.'])(
    "keeps the server's words verbatim: %s",
    (message) => {
      showErrorToast(serverError({ message, requestId: 'ref-9' }));
      expect(descriptionOf()).toBe(`${message} Reference: ref-9`);
    },
  );
});

describe('a sentence that already ends in its own script', () => {
  it.each(['请稍后重试。', '稍后再试！', '确定吗？', 'पुनः प्रयास करें।'])('gets no extra full stop: %s', (text) => {
    expect(asSentence(text)).toBe(text);
  });
});
