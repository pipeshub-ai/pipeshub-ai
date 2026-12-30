import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, waitFor, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const explainAccess = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: { explainAccess: (...args: unknown[]) => explainAccess(...args) },
}));
const listUsers = vi.fn();
vi.mock('@/app/(main)/workspace/users/api', () => ({
  UsersApi: { listUsers: (...args: unknown[]) => listUsers(...args) },
}));
const searchNodes = vi.fn();
const getNodeChildren = vi.fn();
vi.mock('@/knowledge-base/api', () => ({
  KnowledgeHubApi: {
    searchNodes: (...args: unknown[]) => searchNodes(...args),
    getNodeChildren: (...args: unknown[]) => getNodeChildren(...args),
  },
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const hit = (id: string, name: string, parentName?: string) => ({
  id,
  name,
  nodeType: 'record',
  ...(parentName ? { parent: { id: `p-${id}`, nodeType: 'folder', name: parentName } } : {}),
});

import { AccessCheckDialog } from '../access-check-dialog';
import { installDomShims } from '../../../__tests__/fixtures';
import type { AccessExplanation } from '../../../types';

const DANA = { userId: 'u-dana', id: 'k-dana', name: 'Dana Reyes', email: 'dana@acme.test', hasLoggedIn: true };
const answer = (over: Partial<AccessExplanation> = {}): AccessExplanation => ({
  admitted: false,
  code: 'restricted_container',
  container: { name: 'Payroll', restricted: false },
  path: [{ name: 'Finance', restricted: false }, { name: null, restricted: true }],
  reference: 'abcd1234',
  ...over,
});

const settle = () => new Promise((r) => setTimeout(r, 0));

function renderDialog(connectorId = 'conn-1') {
  return render(
    <Theme>
      <AccessCheckDialog connectorId={connectorId} />
    </Theme>
  );
}

const trigger = () => screen.getByRole('button', { name: "Check someone's access" });

async function open() {
  renderDialog();
  fireEvent.click(trigger());
  await waitFor(() => expect(listUsers).toHaveBeenCalled());
  await settle();
}

async function pickDana() {
  const person = screen.getByLabelText('Person') as HTMLInputElement;
  fireEvent.click(await screen.findByRole('button', { name: /Dana Reyes/ }));
  await waitFor(() => expect(person.value).toBe('Dana Reyes'));
}
async function check(record = 'rec-1') {
  await pickDana();
  fireEvent.change(screen.getByLabelText('Item'), { target: { value: record } });
  fireEvent.click(screen.getByRole('button', { name: 'Check' }));
}

beforeEach(() => {
  installDomShims();
  listUsers.mockReset().mockResolvedValue({ users: [DANA], totalCount: 1 });
  explainAccess.mockReset();
  searchNodes.mockReset().mockResolvedValue({ items: [] });
  // Never settles: a failed lookup would schedule a retry that outlives the test file.
  getNodeChildren.mockReset().mockReturnValue(new Promise(() => {}));
});
afterEach(() => cleanup());

describe('AccessCheckDialog', () => {
  it('shows the whole path of a match, so same-named files in different folders can be told apart', async () => {
    searchNodes.mockResolvedValue({ items: [hit('r1', 'django.mo', 'LC_MESSAGES')] });
    getNodeChildren.mockResolvedValue({
      breadcrumbs: [
        { id: 'app', name: 'GitHub Teams', nodeType: 'app' },
        { id: 'f1', name: 'locale', nodeType: 'folder' },
        { id: 'f2', name: 'de', nodeType: 'folder' },
        { id: 'f3', name: 'LC_MESSAGES', nodeType: 'folder' },
        { id: 'r1', name: 'django.mo', nodeType: 'record' },
      ],
    });
    await open();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'django' } });

    expect(await screen.findByText('locale / de / LC_MESSAGES')).toBeTruthy();
  });
  it('finds a person by typing, on the server, and shows the email beside the name', async () => {
    await open();
    expect(await screen.findByText('dana@acme.test')).toBeTruthy();

    fireEvent.change(screen.getByLabelText('Person'), { target: { value: 'dana@' } });

    await waitFor(() => expect(listUsers).toHaveBeenCalledWith({ limit: 10, search: 'dana@' }, { suppressErrorToast: true }));
  });

  it('moves focus to the item field once a person is picked', async () => {
    await open();
    await pickDana();

    expect(document.activeElement).toBe(screen.getByLabelText('Item'));
  });

  it('says when no one matches, and drops the people for an earlier search that arrive late', async () => {
    await open();
    let late: (v: unknown) => void = () => {};
    listUsers.mockImplementation(({ search }: { search?: string }) =>
      search === 'zed' ? new Promise((r) => (late = r)) : Promise.resolve({ users: [], totalCount: 0 })
    );
    const person = screen.getByLabelText('Person');

    fireEvent.change(person, { target: { value: 'zed' } });
    await waitFor(() => expect(listUsers).toHaveBeenCalledWith({ limit: 10, search: 'zed' }, { suppressErrorToast: true }));
    fireEvent.change(person, { target: { value: 'zeta' } });
    expect(await screen.findByText('No one matches that name or email.')).toBeTruthy();
    late({ users: [DANA], totalCount: 1 });
    await settle();

    expect(screen.queryByRole('button', { name: /Dana Reyes/ })).toBeNull();
    expect(screen.getByText('No one matches that name or email.')).toBeTruthy();
  });

  it('says when more people exist than are listed', async () => {
    listUsers.mockResolvedValue({ users: [DANA], totalCount: 240 });
    await open();

    expect(await screen.findByText(/Showing 1 of 240/)).toBeTruthy();
  });
  it('is a named dialog whose controls are labelled and which asks for both a person and a record before it checks', async () => {
    await open();

    expect(screen.getByRole('dialog', { name: "Check someone's access" })).toBeTruthy();
    expect(screen.getByLabelText('Person')).toBeTruthy();
    expect(screen.getByLabelText('Item').getAttribute('aria-describedby')).toBeTruthy();
    const button = screen.getByRole('button', { name: 'Check' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    await pickDana();
    expect(button.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText('Item'), { target: { value: '  rec-1 ' } });
    expect(button.disabled).toBe(false);
  });

  it('keeps focus inside the dialog and closes on Escape', async () => {
    await open();

    expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('says it is checking, then names the person, the reason, the next step and the reference', async () => {
    let finish: (a: AccessExplanation) => void = () => {};
    explainAccess.mockReturnValue(new Promise<AccessExplanation>((r) => (finish = r)));
    await open();

    await check();
    expect(screen.getByRole('status').textContent).toBe('Checking...');
    expect(explainAccess).toHaveBeenCalledWith('conn-1', 'u-dana', 'rec-1');

    finish(answer());
    const heading = await screen.findByRole('heading', { name: 'Dana Reyes cannot see this item.' });
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByText('Payroll is limited to other people.')).toBeTruthy();
    expect(screen.getByText('Ask its owner to add Dana Reyes.')).toBeTruthy();
    expect(screen.getByText('Where it sits: Finance / a restricted area')).toBeTruthy();
    expect(screen.getByText(/Reference: abcd1234/)).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(heading));
  });

  it('says "a restricted area" for a container the admin cannot read, and never a code or a technical word', async () => {
    explainAccess.mockResolvedValue(answer({ container: { name: null, restricted: true } }));
    await open();

    await check();

    expect(await screen.findByText('a restricted area is limited to other people.')).toBeTruthy();
    const text = screen.getByRole('dialog').textContent ?? '';
    expect(text).not.toMatch(/restricted_container|scope|stamp|ACL|token/i);
  });

  it('words a result with the keys it is given for this connector, and every other result as usual', async () => {
    const keys = {
      not_linked: {
        reason: 'workspace.connectors.accessCheck.reason.item_restricted',
        next: 'workspace.connectors.accessCheck.next.parent_not_readable',
      },
    };
    explainAccess.mockResolvedValue(answer({ code: 'not_linked', container: null, path: [] }));
    render(
      <Theme>
        <AccessCheckDialog connectorId="conn-1" keys={keys} />
      </Theme>
    );
    fireEvent.click(trigger());
    await waitFor(() => expect(listUsers).toHaveBeenCalled());
    await settle();

    await check();

    expect(await screen.findByText('This item has its own limit and Dana Reyes is not on it.')).toBeTruthy();
    expect(screen.getByText('Share the parent with Dana Reyes.')).toBeTruthy();
    expect(screen.queryByText(/no account linked/)).toBeNull();

    explainAccess.mockResolvedValue(answer());
    fireEvent.click(screen.getByRole('button', { name: 'Check' }));
    expect(await screen.findByText('Payroll is limited to other people.')).toBeTruthy();
  });

  it('shows what to do when the person can see the record', async () => {
    explainAccess.mockResolvedValue(answer({ admitted: true, code: 'granted', container: null, path: [] }));
    await open();

    await check();

    expect(await screen.findByRole('heading', { name: 'Dana Reyes can see this item.' })).toBeTruthy();
    expect(screen.getByText(/may not be indexed yet/)).toBeTruthy();
    expect(screen.queryByText(/Where it sits/)).toBeNull();
  });

  it.each([
    [404, 'We could not find that person or item in this connector.'],
    [429, 'Too many checks. Try again in a minute.'],
    [500, 'We could not check. Try again.'],
  ])('a %i answer reads "%s" in an alert and moves focus to the result', async (status, words) => {
    explainAccess.mockRejectedValue({ type: 'UNKNOWN_ERROR', message: 'raw server words', statusCode: status });
    await open();

    await check();

    expect((await screen.findByRole('alert')).textContent).toBe(words);
    expect(screen.queryByText(/raw server words/)).toBeNull();
    await waitFor(() => expect(document.activeElement?.textContent).toBe('Result'));
  });

  it("a refusal shows the server's reason and reference under the dialog's own sentence", async () => {
    explainAccess.mockRejectedValue({
      type: 'AUTHORIZATION_ERROR',
      message: 'Checking access needs the Connector admin role',
      statusCode: 403,
      requestId: 'req-x1',
    });
    await open();

    await check();

    expect((await screen.findByRole('alert')).textContent).toBe(
      'We could not check. Try again.Checking access needs the Connector admin role. Reference: req-x1'
    );
  });

  it('reads the people only once the dialog is open', async () => {
    renderDialog();
    await settle();
    expect(listUsers).not.toHaveBeenCalled();

    fireEvent.click(trigger());

    await waitFor(() => expect(listUsers).toHaveBeenCalledTimes(1));
  });

  it('says so when the list of people cannot be loaded, and asks again on Try again', async () => {
    listUsers.mockRejectedValueOnce(new Error('nope'));
    renderDialog();
    fireEvent.click(trigger());
    expect(await screen.findByText('We could not load the list of people.')).toBeTruthy();
    expect(listUsers).toHaveBeenCalledWith({ limit: 10 }, { suppressErrorToast: true });

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    await waitFor(() => expect(listUsers).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull());
    await pickDana();
  });

  it('shows the record the verdict is about, and drops the verdict when the record or the person changes', async () => {
    explainAccess.mockResolvedValue(answer());
    await open();
    await check('rec-1');
    await screen.findByRole('heading', { name: 'Dana Reyes cannot see this item.' });
    expect(screen.getByText('About rec-1')).toBeTruthy();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'rec-2' } });

    expect(screen.queryByRole('heading', { name: /Dana Reyes/ })).toBeNull();
    expect(screen.queryByText('About rec-1')).toBeNull();
  });

  it('ignores the answer to a check whose inputs changed while it was running', async () => {
    let finish: (a: AccessExplanation) => void = () => {};
    explainAccess.mockReturnValue(new Promise<AccessExplanation>((r) => (finish = r)));
    await open();
    await check('rec-1');
    expect(screen.getByRole('status')).toBeTruthy();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'rec-2' } });
    finish(answer());
    await settle();

    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('heading', { name: /Dana Reyes/ })).toBeNull();
    expect(screen.queryByText(/Reference:/)).toBeNull();
  });

  it('returns focus to the button that opened it', async () => {
    renderDialog();
    const opener = trigger();
    fireEvent.click(opener);
    await screen.findByRole('dialog');

    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(opener));
  });

  it('starts clean for another connector: the old result is gone and an answer still on its way is dropped', async () => {
    explainAccess.mockResolvedValueOnce(answer());
    const view = renderDialog();
    fireEvent.click(trigger());
    await waitFor(() => expect(listUsers).toHaveBeenCalled());
    await settle();
    await check('rec-1');
    await screen.findByRole('heading', { name: 'Dana Reyes cannot see this item.' });

    view.rerender(
      <Theme>
        <AccessCheckDialog connectorId="conn-2" />
      </Theme>
    );

    await waitFor(() => expect(screen.queryByRole('heading', { name: /Dana Reyes/ })).toBeNull());
    expect((screen.getByLabelText('Item') as HTMLInputElement).value).toBe('');

    let finish: (a: AccessExplanation) => void = () => {};
    explainAccess.mockReturnValueOnce(new Promise<AccessExplanation>((r) => (finish = r)));
    await check('rec-9');
    view.rerender(
      <Theme>
        <AccessCheckDialog connectorId="conn-3" />
      </Theme>
    );
    finish(answer());
    await settle();

    expect(screen.queryByRole('heading', { name: /Dana Reyes/ })).toBeNull();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it("finds a record by name in this connector, checks it by its id, and names it in the result", async () => {
    searchNodes.mockResolvedValue({
      items: [hit('rec-7', 'Q3 plan', 'Finance'), { id: 'f-1', name: 'Q3 folder', nodeType: 'folder' }],
    });
    explainAccess.mockResolvedValue(answer());
    await open();
    await pickDana();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'Q3' } });
    const matches = await screen.findByRole('group', { name: 'Matching items' });
    expect(searchNodes).toHaveBeenCalledTimes(1);
    // Every kind of node is asked for, not only records.
    const asked = searchNodes.mock.calls[0][0];
    expect(asked).toMatchObject({ q: 'Q3', parent: { nodeType: 'app', id: 'conn-1' } });
    expect(asked.nodeTypes).toBeUndefined();
    // A folder is listed too.
    expect(matches.querySelectorAll('button').length).toBe(2);
    expect(matches.textContent).toContain('Q3 folder');
    expect(matches.textContent).toContain('Finance');

    fireEvent.click(screen.getByRole('button', { name: /Q3 plan/ }));
    expect((screen.getByLabelText('Item') as HTMLInputElement).value).toBe('Q3 plan');
    expect(screen.queryByRole('group', { name: 'Matching items' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Check' }));

    await screen.findByRole('heading', { name: 'Dana Reyes cannot see this item.' });
    expect(explainAccess).toHaveBeenCalledWith('conn-1', 'u-dana', 'rec-7');
    expect(screen.getByText('About Q3 plan')).toBeTruthy();
  });

  it('checks a folder by its id, and looks up its path as a folder', async () => {
    searchNodes.mockResolvedValue({ items: [{ id: 'f-9', name: 'docs', nodeType: 'folder' }] });
    explainAccess.mockResolvedValue(answer({ admitted: true, code: 'granted', container: null }));
    await open();
    await pickDana();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'docs' } });
    fireEvent.click(await screen.findByRole('button', { name: /docs/ }));
    // A record group or folder looked up as a record is a 400.
    expect(getNodeChildren).toHaveBeenCalledWith('folder', 'f-9', expect.objectContaining({ include: 'breadcrumbs' }));
    fireEvent.click(screen.getByRole('button', { name: 'Check' }));

    expect(await screen.findByRole('heading', { name: 'Dana Reyes can see this item.' })).toBeTruthy();
    expect(explainAccess).toHaveBeenCalledWith('conn-1', 'u-dana', 'f-9');
  });

  it('checks the typed text as an id once the name is edited after a pick', async () => {
    searchNodes.mockResolvedValue({ items: [hit('rec-7', 'Q3 plan')] });
    explainAccess.mockResolvedValue(answer());
    await open();
    await pickDana();
    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'Q3' } });
    fireEvent.click(await screen.findByRole('button', { name: /Q3 plan/ }));

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'rec-pasted' } });
    fireEvent.click(screen.getByRole('button', { name: 'Check' }));

    await screen.findByRole('heading', { name: 'Dana Reyes cannot see this item.' });
    expect(explainAccess).toHaveBeenCalledWith('conn-1', 'u-dana', 'rec-pasted');
  });

  it('says when no record matches or the search fails, and still lets a pasted id be checked', async () => {
    await open();
    await pickDana();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'nothing' } });
    expect(await screen.findByText('Nothing you can open matches. You can still paste an item ID.')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Check' }) as HTMLButtonElement).disabled).toBe(false);

    searchNodes.mockRejectedValueOnce(new Error('down'));
    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'nothing2' } });
    expect(await screen.findByText('The search did not work. You can still paste an item ID.')).toBeTruthy();
  });

  it('tells an admin who can open nothing in the connector why there are no items, and how to get an id', async () => {
    searchNodes.mockRejectedValue({ type: 'NOT_FOUND', message: 'Node not found', statusCode: 404 });
    await open();
    await pickDana();

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'README' } });
    const words = await screen.findByText(/^You cannot open anything in this connector yourself/);
    expect(words.textContent).toMatch(/your own account in the source is not linked.*ask a person who can open the item for its link/);
    expect(screen.queryByText(/The search did not work/)).toBeNull();
    expect((screen.getByRole('button', { name: 'Check' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('drops the matches for an earlier query that arrive after the text changed', async () => {
    let late: (v: unknown) => void = () => {};
    searchNodes.mockImplementation(({ q }: { q: string }) =>
      q === 'Q3' ? new Promise((resolve) => (late = resolve)) : Promise.resolve({ items: [] })
    );
    await open();
    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'Q3' } });
    await waitFor(() => expect(searchNodes).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'Q4' } });
    expect(await screen.findByText('Nothing you can open matches. You can still paste an item ID.')).toBeTruthy();
    late({ items: [hit('rec-7', 'Q3 plan')] });
    await new Promise((r) => setTimeout(r, 50));

    expect(screen.queryByRole('group', { name: 'Matching items' })).toBeNull();
    expect(screen.getByText('Nothing you can open matches. You can still paste an item ID.')).toBeTruthy();
  });

  it('does not search for one letter', async () => {
    await open();
    fireEvent.change(screen.getByLabelText('Item'), { target: { value: 'Q' } });
    await new Promise((r) => setTimeout(r, 400));

    expect(searchNodes).not.toHaveBeenCalled();
  });

  it('offers no link or button that opens the record, whatever the answer', async () => {
    for (const result of [
      answer(),
      answer({ admitted: true, code: 'granted', container: null, path: [] }),
      answer({ container: { name: null, restricted: true } }),
    ]) {
      cleanup();
      explainAccess.mockResolvedValue(result);
      await open();
      await check('rec-1');
      await screen.findByRole('heading', { name: /Dana Reyes (can|cannot) see this item./ });

      const dialog = screen.getByRole('dialog');
      expect(dialog.querySelectorAll('a, [href], [role="link"]').length).toBe(0);
      const buttons = screen.getAllByRole('button').map((b) => b.textContent);
      // Only the form's own controls (the person picker shows the chosen name): nothing that opens a record.
      expect(buttons.every((n) => ['Check', 'Close', 'Dana Reyes', ''].includes(n ?? ''))).toBe(true);
    }
  });
});
