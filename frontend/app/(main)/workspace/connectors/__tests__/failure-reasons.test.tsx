/**
 * Connectors: a refused request says why. The backend is faked at the axios
 * adapter, so every failure is the `ProcessedError` the real `apiClient`
 * rejects with, and the API client's own toast runs as it does in the app.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, renderHook, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return {
    useAuthStore: auth.useAuthStore,
    logoutAndRedirect: vi.fn(),
    PermissionLockIcon: () => null,
    useUserPermission: () => true,
  };
});
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { useToastStore } = await import('@/lib/store/toast-store');
const { toastApiFailure } = await import('@/lib/api/error-toast');
const { useConnectorsStore } = await import('../store');
const { SyncButton } = await import('../components/instance-card/primitives');
const { InlineEditableName } = await import('../components/inline-editable-name');
const { instanceNameOf, refreshAllConnectorInstances, refreshConnectorInstanceDetails } = await import(
  '../utils/refresh-instance-details'
);
const { CONNECTOR_LISTS_ITEM, ItemFailuresError, refreshListsThenInstances, toastItemFailures } = await import(
  '../utils/failure-messages'
);
const { apiClient } = await import('@/lib/api/axios-instance');
const { removeDemoData } = await import('../demo-data/remove-demo-data');
const { useDemoSwitch } = await import('../demo-data/use-demo-switch');
const { installDomShims, makeInstance, renderInTheme } = await import('./fixtures');

const refusal = (status: number, message: string, requestId: string) => ({
  status,
  data: { error: { code: status === 409 ? 'HTTP_CONFLICT' : 'HTTP_FORBIDDEN', message, requestId } },
});

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

beforeEach(() => {
  installDomShims();
  clearSessionCache();
  useToastStore.getState().clearAll();
  useConnectorsStore.getState().reset();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});
afterEach(() => cleanup());

describe('Sync, refused by the server', () => {
  it("shows one toast: the button's title over the server's reason and reference", async () => {
    fakeApi({
      'POST /api/v1/connectors/c1/resync': refusal(409, 'A sync is already queued for this connector', 'req-s1'),
    });
    renderInTheme(<SyncButton connectorId="c1" connectorType="Google Drive" status="IDLE" />);

    fireEvent.click(screen.getByRole('button', { name: /sync/i }));

    await waitFor(
      () =>
        expect(shown()).toEqual([
          {
            variant: 'error',
            title: 'Failed to start sync',
            description: 'A sync is already queued for this connector. Reference: req-s1',
          },
        ]),
      { timeout: 4000 }
    );
  });
});

describe('Inline rename, refused by the server', () => {
  const NAME_TAKEN = 'A connector named Sales Drive already exists';

  it('keeps the field open with the typed name and says why beside it', async () => {
    const api = fakeApi({ 'PUT /api/v1/connectors/c1/name': refusal(409, NAME_TAKEN, 'req-r1') });
    renderInTheme(<InlineEditableName connectorId="c1" name="Drive" />);
    fireEvent.click(screen.getByText('Drive'));
    const field = screen.getByRole('textbox', { name: 'Instance name' }) as HTMLInputElement;
    fireEvent.change(field, { target: { value: 'Sales Drive' } });

    fireEvent.keyDown(field, { key: 'Enter' });

    expect((await screen.findByRole('alert')).textContent).toBe(`${NAME_TAKEN}. Reference: req-r1`);
    const still = screen.getByRole('textbox', { name: 'Instance name' }) as HTMLInputElement;
    expect(still.value).toBe('Sales Drive');
    expect(still.getAttribute('aria-invalid')).toBe('true');
    // The field words it; no toast says it a second time.
    expect(shown()).toEqual([]);

    // Leaving the field with the refused name does not send it again; Enter does.
    fireEvent.blur(still);
    await act(async () => {});
    expect(api.count('PUT /api/v1/connectors/c1/name')).toBe(1);
    fireEvent.keyDown(still, { key: 'Enter' });
    await waitFor(() => expect(api.count('PUT /api/v1/connectors/c1/name')).toBe(2));
  });

  it('after Enter is refused, gives the field its focus back', async () => {
    fakeApi({ 'PUT /api/v1/connectors/c1/name': refusal(409, NAME_TAKEN, 'req-r2') });
    renderInTheme(<InlineEditableName connectorId="c1" name="Drive" />);
    fireEvent.click(screen.getByText('Drive'));
    const field = screen.getByRole('textbox', { name: 'Instance name' }) as HTMLInputElement;
    fireEvent.change(field, { target: { value: 'Sales Drive' } });
    // Disabling the field while it saves drops its focus.
    field.blur();

    fireEvent.keyDown(field, { key: 'Enter' });

    await screen.findByRole('alert');
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Instance name' })));
  });

  it('a refused save started by moving to another control leaves the focus there', async () => {
    fakeApi({ 'PUT /api/v1/connectors/c1/name': refusal(409, NAME_TAKEN, 'req-r3') });
    renderInTheme(
      <>
        <InlineEditableName connectorId="c1" name="Drive" />
        <button type="button">Elsewhere</button>
      </>
    );
    fireEvent.click(screen.getByText('Drive'));
    const field = screen.getByRole('textbox', { name: 'Instance name' }) as HTMLInputElement;
    fireEvent.change(field, { target: { value: 'Sales Drive' } });
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' });

    act(() => elsewhere.focus());

    await screen.findByRole('alert');
    await act(async () => {});
    expect(document.activeElement).toBe(elsewhere);
  });

  it('closes the field once the name is saved', async () => {
    fakeApi({ 'PUT /api/v1/connectors/c1/name': { status: 200, data: { success: true } } });
    renderInTheme(<InlineEditableName connectorId="c1" name="Drive" />);
    fireEvent.click(screen.getByText('Drive'));
    const field = screen.getByRole('textbox', { name: 'Instance name' });
    fireEvent.change(field, { target: { value: 'Sales Drive' } });

    fireEvent.keyDown(field, { key: 'Enter' });

    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Instance name' })).toBeNull());
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('Refresh all instances, some refused', () => {
  it('names each instance that failed with its own reason', async () => {
    useConnectorsStore.setState({
      activeConnectors: [makeInstance({ _key: 'a', name: 'Sales Drive' }), makeInstance({ _key: 'b', name: 'HR Drive' })],
    });
    fakeApi({
      'GET /api/v1/connectors/a': refusal(403, 'You no longer have access to this connector', 'req-a'),
      'GET /api/v1/connectors/b': { status: 404, data: { error: { code: 'HTTP_NOT_FOUND', message: 'This connector was deleted', requestId: 'req-b' } } },
    });

    let caught: unknown;
    try {
      await refreshAllConnectorInstances(['a', 'b'], refreshConnectorInstanceDetails);
    } catch (error) {
      caught = error;
    }
    toastItemFailures(caught, 'Failed to refresh connector instances', instanceNameOf);

    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to refresh connector instances',
        description: 'Sales Drive: You no longer have access to this connector.\nHR Drive: This connector was deleted.',
      },
    ]);
  });

  it('words each reason once, naming every instance that failed for it', async () => {
    useConnectorsStore.setState({
      activeConnectors: [
        makeInstance({ _key: 'a', name: 'Sales Drive' }),
        makeInstance({ _key: 'b', name: 'HR Drive' }),
        makeInstance({ _key: 'c', name: 'Ops Drive' }),
      ],
    });
    fakeApi({
      'GET /api/v1/connectors/a': refusal(403, 'You no longer have access to this connector', 'req-a'),
      'GET /api/v1/connectors/b': { status: 404, data: { error: { code: 'HTTP_NOT_FOUND', message: 'This connector was deleted', requestId: 'req-b' } } },
      'GET /api/v1/connectors/c': refusal(403, 'You no longer have access to this connector', 'req-c'),
    });

    let caught: unknown;
    try {
      await refreshAllConnectorInstances(['a', 'b', 'c'], refreshConnectorInstanceDetails);
    } catch (error) {
      caught = error;
    }
    toastItemFailures(caught, 'Failed to refresh connector instances', instanceNameOf);

    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to refresh connector instances',
        description: 'Sales Drive, Ops Drive: You no longer have access to this connector.\nHR Drive: This connector was deleted.',
      },
    ]);
  });

  it('with one reason for every failure, keeps the API toast and its reference under the title', async () => {
    useConnectorsStore.setState({ activeConnectors: [makeInstance({ _key: 'a', name: 'Sales Drive' })] });
    fakeApi({ 'GET /api/v1/connectors/a': refusal(403, 'You no longer have access to this connector', 'req-a') });

    let caught: unknown;
    try {
      await refreshAllConnectorInstances(['a'], refreshConnectorInstanceDetails);
    } catch (error) {
      caught = error;
    }
    toastItemFailures(caught, 'Failed to refresh connector instances', instanceNameOf);

    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to refresh connector instances',
        description: 'You no longer have access to this connector. Reference: req-a',
      },
    ]);
  });
});

describe('Refresh all: the lists and some instances refused', () => {
  const nameOf = (id: string) => (id === CONNECTOR_LISTS_ITEM ? 'Connector list' : instanceNameOf(id));

  it("names the lists' failure beside the instances' failures, each with its reason", async () => {
    useConnectorsStore.setState({ activeConnectors: [makeInstance({ _key: 'a', name: 'Sales Drive' })] });
    fakeApi({
      'GET /api/v1/connectors/registry': refusal(403, 'Connectors are turned off for your role', 'req-l'),
      'GET /api/v1/connectors/a': { status: 404, data: { error: { code: 'HTTP_NOT_FOUND', message: 'This connector was deleted', requestId: 'req-a' } } },
    });
    const refreshInstances = vi.fn(() => refreshAllConnectorInstances(['a'], refreshConnectorInstanceDetails));

    let caught: unknown;
    try {
      await refreshListsThenInstances(async () => {
        await apiClient.get('/api/v1/connectors/registry');
      }, refreshInstances);
    } catch (error) {
      caught = error;
    }
    toastItemFailures(caught, 'Failed to refresh connector instances', nameOf);

    expect(refreshInstances).toHaveBeenCalledTimes(1);
    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to refresh connector instances',
        description: 'Connector list: Connectors are turned off for your role.\nSales Drive: This connector was deleted.',
      },
    ]);
  });

  it("a grouped toast gives an error the app raised the fallback, not that error's own wording", async () => {
    useConnectorsStore.setState({
      activeConnectors: [makeInstance({ _key: 'a', name: 'Sales Drive' }), makeInstance({ _key: 'b', name: 'HR Drive' })],
    });
    fakeApi({ 'GET /api/v1/connectors/a': refusal(403, 'You no longer have access to this connector', 'req-a') });
    let refused: unknown;
    try {
      await refreshConnectorInstanceDetails('a');
    } catch (error) {
      refused = error;
    }

    toastItemFailures(
      new ItemFailuresError('Some instances failed', [
        { id: 'a', error: refused },
        { id: 'b', error: new Error('Local cache is unavailable') },
      ]),
      'Failed to refresh connector instances',
      instanceNameOf,
      'Try again.'
    );

    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to refresh connector instances',
        description: 'Sales Drive: You no longer have access to this connector.\nHR Drive: Try again.',
      },
    ]);
  });
});

describe('Remove demo data, a sample account refused', () => {
  it("keeps the server's reason for each account it could not delete", async () => {
    fakeApi({
      'DELETE /api/v1/connectors/demo': { status: 200, data: {} },
      'DELETE /api/v1/users/m1': refusal(403, 'Alice owns an agent that others use. Hand it over first', 'req-u1'),
      'DELETE /api/v1/users/m2': { status: 200, data: {} },
    });
    const alice = { userId: 'm1', email: 'alice@acme.demo' };
    const bob = { userId: 'm2', email: 'bob@acme.demo' };

    const { failedAccounts } = await removeDemoData(['demo'], [alice, bob]);

    expect(failedAccounts).toEqual([{ ...alice, reason: 'Alice owns an agent that others use. Hand it over first' }]);
  });
});

describe('Demo data switch, refused by the server', () => {
  it("shows the switch's title over the server's reason, not a fixed sentence", async () => {
    fakeApi({
      'PUT /api/v1/knowledgeBase/demo-data/preference': refusal(403, 'Your admin turned the demo off for everyone', 'req-d1'),
    });
    const { result } = renderHook(() => useDemoSwitch());

    let ok: boolean | undefined;
    await act(async () => {
      ok = await result.current.setInclude(true);
    });

    expect(ok).toBe(false);
    expect(shown()).toEqual([
      {
        variant: 'error',
        title: "Couldn't change the demo data setting",
        description: 'Your admin turned the demo off for everyone. Reference: req-d1',
      },
    ]);
  });
});

describe('Refresh all: the grouped notice takes over only what it groups', () => {
  const broken = { status: 500, data: {} };
  const denied = { status: 403, data: { error: { message: 'Not yours to refresh' } } };

  const post = (url: string) => apiClient.post(url).then(
    () => undefined,
    (error: unknown) => error,
  );
  const group = async () => {
    const results = await Promise.allSettled([apiClient.post('/items/a'), apiClient.post('/items/b')]);
    const failures = results.flatMap((r, i) =>
      r.status === 'rejected' ? [{ id: ['a', 'b'][i], error: r.reason as unknown }] : []
    );
    toastItemFailures(new ItemFailuresError('Refresh failed', failures), 'Refresh failed', (id) => id);
  };
  const failed = (errors: unknown[]) =>
    toastItemFailures(
      new ItemFailuresError('Refresh failed', errors.map((error, i) => ({ id: ['a', 'b'][i], error }))),
      'Refresh failed',
      (id) => id,
    );
  const titles = () => shown().map((t) => t.title);

  it('keeps an unrelated failure that has the same words as one of them', async () => {
    fakeApi({ 'POST /settings': [broken, { status: 200 }], 'POST /items/a': broken, 'POST /items/b': denied });
    toastApiFailure(await post('/settings'), "Couldn't save settings");

    await group();

    expect(titles().sort()).toEqual(["Couldn't save settings", 'Refresh failed']);
    await apiClient.post('/settings');
    expect(titles()).toEqual(['Refresh failed']);
  });

  it('is about the newest failure of an item: a success sent before that one does not end it', async () => {
    let answer = () => {};
    const underWay = new Promise<void>((resolve) => {
      answer = resolve;
    });
    const { adapter } = apiClient.defaults;
    fakeApi({ 'POST /items/a': [broken, broken, { status: 200 }], 'POST /items/b': [denied, { status: 200 }] });
    const faked = apiClient.defaults.adapter as (config: unknown) => Promise<unknown>;
    const a = await post('/items/a');
    // Sent now, answered (with a success) only after the next failure of the same request.
    apiClient.defaults.adapter = async (config) => {
      await underWay;
      return { data: {}, status: 200, statusText: '', headers: {}, config };
    };
    const early = apiClient.post('/items/a');
    await new Promise((resolve) => setTimeout(resolve, 0));
    apiClient.defaults.adapter = faked as typeof adapter;
    await post('/items/a');
    failed([a, await post('/items/b')]);

    answer();
    await early;
    await apiClient.post('/items/b');
    expect(titles()).toEqual(['Refresh failed']);
    await apiClient.post('/items/a');
    expect(titles()).toEqual([]);
  });

  it('leaves out an item that has succeeded while the others were still under way', async () => {
    fakeApi({ 'POST /items/a': [broken, { status: 200 }], 'POST /items/b': [denied, { status: 200 }] });
    const a = await post('/items/a');
    await apiClient.post('/items/a');
    failed([a, await post('/items/b')]);
    expect(shown().map((t) => t.description)).toEqual(['Not yours to refresh.']);
    await apiClient.post('/items/b');
    expect(titles()).toEqual([]);
  });

  it('says nothing when every item has succeeded since', async () => {
    fakeApi({ 'POST /items/a': [broken, { status: 200 }] });
    const a = await post('/items/a');
    await apiClient.post('/items/a');
    failed([a]);
    expect(titles()).toEqual([]);
  });

  it('for one shared reason, stays until every item has succeeded, a quiet request included', async () => {
    fakeApi({ 'POST /items/a': [denied, { status: 200 }], 'POST /items/b': [denied, { status: 200 }] });
    const a = await post('/items/a');
    const b = await apiClient.post('/items/b', undefined, { suppressErrorToast: true }).catch((error: unknown) => error);
    failed([a, b]);
    expect(titles()).toEqual(['Refresh failed']);
    await apiClient.post('/items/a');
    expect(titles()).toEqual(['Refresh failed']);
    await apiClient.post('/items/b');
    expect(titles()).toEqual([]);
  });

  it('for one shared reason of two kinds, is one notice', async () => {
    const conflict = { status: 409, data: { error: { message: 'Not yours to refresh' } } };
    fakeApi({ 'POST /items/a': denied, 'POST /items/b': conflict });
    failed([await post('/items/a'), await post('/items/b')]);
    expect(titles()).toEqual(['Refresh failed']);
  });

  it('leaves no notice of its own items beside it', async () => {
    fakeApi({ 'POST /items/a': broken, 'POST /items/b': denied });
    await group();
    expect(titles()).toEqual(['Refresh failed']);
  });

  it('is ended once every request it groups has succeeded', async () => {
    fakeApi({ 'POST /items/a': [broken, { status: 200 }], 'POST /items/b': [denied, { status: 200 }] });
    await group();
    await apiClient.post('/items/a');
    expect(titles()).toEqual(['Refresh failed']);
    await apiClient.post('/items/b');
    expect(titles()).toEqual([]);
  });
});
