/**
 * A failed call is toasted by the API client with the
 * server's reason; the component's own "Failed to …" toast must not replace it
 * with a bare title. The backend is faked at the axios adapter, so every error
 * here is the `ProcessedError` the real `apiClient` rejects with.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from './sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('./fake-api');
const { apiClient } = await import('../axios-instance');
const { toastApiFailure } = await import('../error-toast');
const { errorOfNotice } = await import('../error-description');
const { withToast } = await import('../with-toast');
const { toast, useToastStore, getToastRenderDescription } = await import('@/lib/store/toast-store');

const REASON = 'A project named Ops already exists';
const CONFLICT = {
  status: 409,
  data: { error: { code: 'HTTP_CONFLICT', message: REASON, requestId: 'req-42' } },
};

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

async function failedCall(config: Record<string, unknown> = {}): Promise<unknown> {
  try {
    await apiClient.put('/api/v1/projects/p1', { name: 'Ops' }, config);
  } catch (err) {
    return err;
  }
  throw new Error('the call was expected to fail');
}

beforeEach(() => {
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
  fakeApi({ 'PUT /api/v1/projects/p1': CONFLICT });
});

afterEach(() => {
  vi.useRealTimers();
});

describe('toastApiFailure', () => {
  it("after the API client's toast: one toast, the caller's title over the server's reason and reference", async () => {
    const err = await failedCall();
    toastApiFailure(err, "Couldn't rename the project");

    expect(shown()).toEqual([
      { variant: 'error', title: "Couldn't rename the project", description: `${REASON}. Reference: req-42` },
    ]);
  });

  it('for a quiet call: the caller title with the reason the server gave', async () => {
    const err = await failedCall({ suppressErrorToast: true });
    expect(shown()).toEqual([]);

    toastApiFailure(err, "Couldn't rename the project");

    expect(shown()).toEqual([
      { variant: 'error', title: "Couldn't rename the project", description: `${REASON}. Reference: req-42` },
    ]);
  });

  it("uses the caller's fallback when the server's words are not for a reader", async () => {
    fakeApi({ 'PUT /api/v1/projects/p1': { status: 400, data: { message: 'TypeError: x is undefined' } } });
    const err = await failedCall({ suppressErrorToast: true });

    toastApiFailure(err, "Couldn't rename the project", 'Check the name and try again.');

    expect(shown()[0]).toMatchObject({ title: "Couldn't rename the project", description: 'Check the name and try again.' });
  });

  it("once the API toast has gone: the caller's title with the server's reason again", async () => {
    const err = await failedCall();
    toast.dismissAll();

    expect(toastApiFailure(err, "Couldn't rename the project")).toEqual(expect.any(String));
    expect(shown()).toEqual([
      { variant: 'error', title: "Couldn't rename the project", description: `${REASON}. Reference: req-42` },
    ]);
  });

  it('a repeat of the same failure, while its toast shows, retitles that toast', async () => {
    const first = await failedCall();
    const apiId = toastApiFailure(first, "Couldn't rename the project");
    const again = await failedCall();

    expect(toastApiFailure(again, "Couldn't rename the project again")).toBe(apiId);
    expect(useToastStore.getState().toasts.map((t) => t.id)).toEqual([apiId]);
    expect(shown()).toEqual([
      { variant: 'error', title: "Couldn't rename the project again", description: `${REASON}. Reference: req-42` },
    ]);
  });

  it("for an error the app raised itself: the caller's fallback, not that error's own wording", () => {
    toastApiFailure(new Error('Local cache is unavailable'), "Couldn't rename the project", 'Try again.');

    expect(shown()).toEqual([{ variant: 'error', title: "Couldn't rename the project", description: 'Try again.' }]);
  });

  it('says nothing for a request the app cancelled', () => {
    toastApiFailure({ type: 'REQUEST_CANCELLED', message: 'Request was cancelled.' }, 'Failed');
    expect(shown()).toEqual([]);
  });
});

describe('a component that still calls toast.error(title) in its catch', () => {
  it("keeps the server's reason under its title instead of replacing it", async () => {
    try {
      await apiClient.put('/api/v1/projects/p1', { name: 'Ops' });
    } catch {
      toast.error('Failed to rename project');
    }

    expect(shown()).toEqual([
      { variant: 'error', title: 'Failed to rename project', description: `${REASON}. Reference: req-42` },
    ]);
  });

  it('a bare error toast raised later, by something else, does not take that reason', async () => {
    // A request in the background failed and was toasted; the reader then does
    // something that fails on its own (no request), well inside 2 s.
    await failedCall();
    await new Promise((resolve) => setTimeout(resolve, 20));

    toast.error('Choose a file first');

    expect(shown()).toHaveLength(2);
    expect(shown()).toEqual(expect.arrayContaining([{ variant: 'error', title: 'Choose a file first', description: undefined }, { variant: 'error', title: expect.any(String), description: `${REASON}. Reference: req-42` }]));
  });

  it("a long task's failure does not take the reason of a call that failed while it ran", async () => {
    let fail: (e: unknown) => void = () => {};
    const upload = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Uploading…',
      success: 'Uploaded',
      error: "Couldn't upload the file",
    });
    // Another request fails while the upload runs; its toast replaces the loading one.
    await failedCall();
    await new Promise((resolve) => setTimeout(resolve, 20));

    fail(new Error('The file is too large'));
    await expect(upload).rejects.toThrow();

    expect(shown()).toHaveLength(2);
    expect(shown()).toEqual(expect.arrayContaining([{ variant: 'error', title: "Couldn't upload the file", description: undefined }, { variant: 'error', title: expect.any(String), description: `${REASON}. Reference: req-42` }]));
  });

  it("a long task's failure in the same task as another call's failure does not take that call's reason", async () => {
    let fail: (e: unknown) => void = () => {};
    const upload = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Uploading…',
      success: 'Uploaded',
      error: "Couldn't upload the file",
    });
    // Another request fails while the upload runs, and the upload fails before that task ends.
    await failedCall();
    fail(new Error('The file is too large'));
    await expect(upload).rejects.toThrow();

    expect(shown()).toHaveLength(2);
    expect(shown()).toEqual(expect.arrayContaining([{ variant: 'error', title: "Couldn't upload the file", description: undefined }, { variant: 'error', title: expect.any(String), description: `${REASON}. Reference: req-42` }]));
  });

  it('with its own description, is shown as the caller said it, beside the earlier one', async () => {
    await failedCall();
    toast.error('2 of 5 projects were not renamed', { description: 'The others were renamed.' });

    expect(shown()).toHaveLength(2);
    expect(shown()).toEqual(expect.arrayContaining([
      { variant: 'error', title: '2 of 5 projects were not renamed', description: 'The others were renamed.' },
      { variant: 'error', title: expect.any(String), description: `${REASON}. Reference: req-42` },
    ]));
  });
});

describe('toast.promise with progress content while loading', () => {
  it("a quiet call's failure shows the reason and reference, not the loading progress", async () => {
    const work = toast.promise(failedCall({ suppressErrorToast: true }).then((err) => Promise.reject(err)), {
      loading: 'Renaming…',
      loadingOptions: { renderDescription: () => '1 of 3 renamed' },
      success: 'Renamed',
      error: "Couldn't rename the project",
    });
    await expect(work).rejects.toMatchObject({ statusCode: 409 });

    const [only] = useToastStore.getState().toasts.filter((t) => !t.isExiting);
    expect(only).toMatchObject({
      variant: 'error',
      title: "Couldn't rename the project",
      description: `${REASON}. Reference: req-42`,
    });
    expect(getToastRenderDescription(only.id)).toBeUndefined();
  });
});

describe('withToast with a string error', () => {
  it("over a call the API client toasted: one toast, the caller's title, the server's reason", async () => {
    await withToast(() => apiClient.put('/api/v1/projects/p1', { name: 'Ops' }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });

    expect(shown()).toEqual([
      { variant: 'error', title: 'Failed to rename project', description: `${REASON}. Reference: req-42` },
    ]);
  });

  it('while an Undo toast shows: after it, the one error toast, and no spinner left behind', async () => {
    toast.success('Chat deleted', { action: { label: 'Undo', onClick: () => {} } });

    await withToast(() => apiClient.put('/api/v1/projects/p1', { name: 'Ops' }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });
    toast.dismiss(useToastStore.getState().toasts.find((t) => t.action)!.id);

    expect(useToastStore.getState().toasts.filter((t) => !t.isExiting).map((t) => [t.variant, t.title])).toEqual([
      ['error', 'Failed to rename project'],
    ]);
  });

  it("once the API toast has gone: the title with the server's reason, as toastApiFailure", async () => {
    const err = await failedCall();
    toast.dismissAll();

    await withToast(() => Promise.reject(err), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });

    expect(shown()).toEqual([
      { variant: 'error', title: 'Failed to rename project', description: `${REASON}. Reference: req-42` },
    ]);
  });

  it('over a quiet call whose message is technical: the generic sentence and the reference', async () => {
    fakeApi({
      'PUT /api/v1/projects/p1': {
        status: 409,
        data: { error: { code: 'HTTP_CONFLICT', message: 'TypeError: x is undefined', requestId: 'req-42' } },
      },
    });
    const { i18n } = await import('@/lib/i18n');
    await withToast(() => apiClient.put('/api/v1/projects/p1', { name: 'Ops' }, { suppressErrorToast: true }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });

    const generic = i18n.t('errorToast.somethingWentWrongDescription');
    expect(generic).not.toBe('errorToast.somethingWentWrongDescription');
    expect(shown()).toEqual([
      { variant: 'error', title: 'Failed to rename project', description: `${generic} Reference: req-42` },
    ]);
  });

  it('over a quiet call: the server reason is the description', async () => {
    await withToast(() => apiClient.put('/api/v1/projects/p1', { name: 'Ops' }, { suppressErrorToast: true }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });

    expect(shown()).toEqual([
      { variant: 'error', title: 'Failed to rename project', description: `${REASON}. Reference: req-42` },
    ]);
  });
});

describe('a setup refusal', () => {
  it('gets no toast of the component\'s own: the setup card says it', () => {
    const error = { code: 'SETUP_REQUIRED', details: { missing: ['embedding'] } };
    expect(toastApiFailure(error, 'Failed to replace file')).toBeUndefined();
  });
});

describe('errorOfNotice', () => {
  it('knows which failed call a toast is about, for as long as it shows', async () => {
    const err = await failedCall({ suppressErrorToast: true });
    const id = toastApiFailure(err, "Couldn't rename the project")!;
    expect(errorOfNotice(id)).toBe(err);

    toast.dismiss(id);
    expect(errorOfNotice(id)).toBeUndefined();
    expect(errorOfNotice(toast.error('Something else'))).toBeUndefined();
  });
});
