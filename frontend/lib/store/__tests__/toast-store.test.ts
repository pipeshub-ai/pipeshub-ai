import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { toast, useToastStore } from '../toast-store';
import { markApiErrorToast, markErrorToasted } from '@/lib/api/error-description';

const find = (id: string) => useToastStore.getState().toasts.find((t) => t.id === id);

describe('toast updates', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('a loading toast turned into an error with a duration can be closed and goes away', () => {
    const id = toast.loading('Checking…');
    expect(find(id)?.showCloseButton).toBe(false);

    toast.update(id, { variant: 'error', title: 'Check failed', duration: 6000 });
    expect(find(id)?.showCloseButton).toBe(true);
    expect(find(id)?.duration).toBe(6000);

    vi.advanceTimersByTime(6000 + 300);
    expect(find(id)).toBeUndefined();
  });

  it('a variant change without a duration uses the variant default', () => {
    const id = toast.loading('Saving…');
    toast.update(id, { variant: 'success', title: 'Saved' });
    expect(find(id)?.showCloseButton).toBe(true);
    expect(find(id)?.duration).toBeGreaterThan(0);
  });

  it('a timed toast switched back to loading is not removed by its old timer', () => {
    const id = toast.error('Check failed', { duration: 6000 });
    toast.update(id, { variant: 'loading', title: 'Retrying…' });
    vi.advanceTimersByTime(60_000);
    expect(find(id)?.title).toBe('Retrying…');
  });

  it('a title-only update keeps a loading toast open', () => {
    const id = toast.loading('Checking 1 of 3');
    toast.update(id, { title: 'Checking 2 of 3' });
    vi.advanceTimersByTime(60_000);
    expect(find(id)?.title).toBe('Checking 2 of 3');
    expect(find(id)?.showCloseButton).toBe(false);
  });
});

describe('toast lifetimes', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['success', 4000],
    ['info', 4000],
    ['warning', 4000],
    ['error', 6000],
  ] as const)('a %s toast closes after %i ms', (variant, ms) => {
    const id = toast[variant]('Done');
    expect(find(id)?.duration).toBe(ms);
    vi.advanceTimersByTime(ms - 1);
    expect(find(id)?.isExiting).toBeFalsy();
    vi.advanceTimersByTime(1 + 300);
    expect(find(id)).toBeUndefined();
  });

  it('a toast with an action closes on the same clock', () => {
    const id = toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } });
    expect(find(id)?.duration).toBe(4000);
    vi.advanceTimersByTime(4000 + 300);
    expect(find(id)).toBeUndefined();
  });

  it('a new toast replaces the one showing', () => {
    const first = toast.info('First');
    const second = toast.info('Second');
    expect(find(first)?.isExiting).toBe(true);
    vi.advanceTimersByTime(300);
    expect(find(first)).toBeUndefined();
    expect(find(second)?.isExiting).toBeFalsy();
  });

  it('pausing keeps the time left, and resuming spends only that', () => {
    const id = toast.success('Saved');
    vi.advanceTimersByTime(2000);
    useToastStore.getState().hold('pointer', id);
    vi.advanceTimersByTime(10_000);
    expect(find(id)?.isExiting).toBeFalsy();
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(1999);
    expect(find(id)?.isExiting).toBeFalsy();
    vi.advanceTimersByTime(1);
    expect(find(id)?.isExiting).toBe(true);
  });

  it('ends the pause when the last toast leaves from under the pointer', () => {
    const id = toast.success('Saved');
    useToastStore.getState().hold('pointer', id);
    toast.dismiss(id);
    vi.advanceTimersByTime(300);
    expect(useToastStore.getState().isHovered).toBe(false);
    const next = toast.success('Again');
    vi.advanceTimersByTime(4000);
    expect(find(next)?.isExiting).toBe(true);
  });
});

describe('a loading toast replaced before its outcome', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const visible = () => useToastStore.getState().toasts.filter((t) => !t.isExiting);

  it('shows the success when the promise resolves after an unrelated toast took its place', async () => {
    let resolve!: (v: string) => void;
    const work = new Promise<string>((r) => {
      resolve = r;
    });
    const done = toast.promise(work, { loading: 'Saving…', success: 'Saved', error: 'Could not save' });
    toast.info('Copied link');
    vi.advanceTimersByTime(300);
    expect(visible().map((t) => t.title)).toEqual(['Copied link']);

    resolve('ok');
    await done;

    expect(visible().map((t) => t.title)).toEqual(['Saved']);
    expect(visible()[0].variant).toBe('success');
    expect(visible()[0].showCloseButton).toBe(true);
    expect(visible()[0].duration).toBe(4000);
  });

  it('shows the error when the promise rejects after an unrelated toast took its place', async () => {
    let reject!: (e: Error) => void;
    const work = new Promise<string>((_r, j) => {
      reject = j;
    });
    const done = toast.promise(work, { loading: 'Saving…', success: 'Saved', error: 'Could not save' });
    toast.info('Copied link');
    vi.advanceTimersByTime(300);

    reject(new Error('nope'));
    await expect(done).rejects.toThrow('nope');

    expect(visible().map((t) => t.title)).toEqual(['Could not save']);
    expect(visible()[0].variant).toBe('error');
    expect(visible()[0].duration).toBe(6000);
  });

  it('keeps progress updates to a replaced loading toast for its outcome, and follows the outcome\'s new id', () => {
    const id = toast.loading('Uploading 1 of 3');
    toast.info('Copied link');
    toast.update(id, { title: 'Uploading 2 of 3' });
    expect(visible().map((t) => t.title)).toEqual(['Copied link']);
    toast.update(id, { variant: 'success', title: 'Uploaded' });
    expect(visible().map((t) => t.title)).toEqual(['Uploaded']);
    toast.dismiss(id);
    expect(visible()).toHaveLength(0);
  });

  it('does not bring back an outcome the caller dismissed', () => {
    const id = toast.loading('Saving…');
    toast.info('Copied link');
    toast.dismiss(id);
    toast.update(id, { variant: 'success', title: 'Saved' });
    expect(visible().map((t) => t.title)).toEqual(['Copied link']);
  });
});

describe('the close button', () => {
  beforeEach(() => {
    useToastStore.getState().clearAll();
  });

  it.each([
    ['success', true],
    ['info', true],
    ['warning', true],
    ['error', true],
    ['loading', false],
  ] as const)('a %s toast has one by default: %s', (variant, expected) => {
    const id = toast[variant]('Done');
    expect(find(id)?.showCloseButton).toBe(expected);
  });

  it('an action toast has one too', () => {
    const id = toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } });
    expect(find(id)?.showCloseButton).toBe(true);
  });

  it('a caller that passes false gets none, where the same toast would have had one', () => {
    expect(find(toast.success('Done'))?.showCloseButton).toBe(true);
    const id = toast.success('Done', { showCloseButton: false });
    expect(find(id)?.showCloseButton).toBe(false);
  });

  it('a loading toast that settles gains one, and loses it when it goes back to loading', () => {
    const id = toast.loading('Saving…');
    expect(find(id)?.showCloseButton).toBe(false);
    toast.update(id, { variant: 'success', title: 'Saved' });
    expect(find(id)?.showCloseButton).toBe(true);
    toast.update(id, { variant: 'loading', title: 'Saving again…' });
    expect(find(id)?.showCloseButton).toBe(false);
  });

  it('a settled toast keeps a caller\'s false, where it would have had one', () => {
    const plain = toast.loading('Saving…');
    toast.update(plain, { variant: 'info', title: 'Saved' });
    expect(find(plain)?.showCloseButton).toBe(true);
    const id = toast.loading('Saving…');
    toast.update(id, { variant: 'info', title: 'Saved', showCloseButton: false });
    expect(find(id)?.showCloseButton).toBe(false);
  });
});

describe('an Undo toast is never replaced', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const visible = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting).map((t) => t.title);
  const undo = { label: 'Undo', onClick: () => {} };

  it('toasts raised while it shows wait, then come up in order, one at a time', () => {
    toast.success('Chat archived', { action: undo });
    toast.info('Copied link');
    toast.warning('Sync is slow');
    expect(visible()).toEqual(['Chat archived']);

    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Copied link']);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Sync is slow']);
    vi.advanceTimersByTime(4000 + 300);
    expect(useToastStore.getState().toasts).toHaveLength(0);
  });

  it('an error raised meanwhile shows beside it, and the Undo still works', () => {
    const onClick = vi.fn();
    const id = toast.success('Chat archived', { action: { label: 'Undo', onClick } });
    toast.error('Could not load chats');
    expect(visible()).toEqual(['Could not load chats', 'Chat archived']);
    expect(find(id)?.isExiting).toBeFalsy();
    find(id)?.action?.onClick?.();
    expect(onClick).toHaveBeenCalled();
  });

  it('the next toast comes up as soon as the Undo toast is dismissed', () => {
    const id = toast.success('Chat archived', { action: undo });
    toast.info('Copied link');
    toast.dismiss(id);
    expect(visible()).toEqual(['Copied link']);
  });

  it('a waiting toast can be updated or dismissed before its turn', () => {
    toast.success('Chat archived', { action: undo });
    const saving = toast.loading('Saving…');
    const copied = toast.info('Copied link');
    toast.update(saving, { variant: 'success', title: 'Saved' });
    toast.dismiss(copied);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Saved']);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual([]);
  });

  it('a plain toast is still replaced by the next one', () => {
    toast.info('First');
    toast.info('Second');
    expect(visible()).toEqual(['Second']);
  });
});

describe('news of something elsewhere, which its link opens', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const visible = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting).map((t) => t.title);
  const undo = { label: 'Undo', onClick: () => {} };
  const news = (title: string) => toast.info(title, { duration: 8000, action: { label: 'Open chat', href: '/chat/?conversationId=c1' } });

  it.each([
    ['a confirmation with Undo', () => toast.success('Mine', { action: undo })],
    ['a plain confirmation', () => toast.success('Mine')],
  ])('makes way for %s at once, and comes up again after it, in its order', (_name, raise) => {
    news('Answer 1 ready');
    news('Answer 2 ready');
    vi.advanceTimersByTime(1000);
    raise();
    expect(visible()).toEqual(['Mine']);

    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Answer 1 ready']);
    vi.advanceTimersByTime(8000 - 1);
    expect(visible()).toEqual(['Answer 1 ready']);
    vi.advanceTimersByTime(1);
    expect(visible()).toEqual(['Answer 2 ready']);
  });

  it.each([
    ['an error', () => toast.error('Mine')],
    ['a notice that stays until its button is pressed', () => toast.warning('Mine', { duration: null, action: undo })],
  ])('stays beside %s, which has a card of its own', (_name, raise) => {
    news('Answer ready');
    raise();
    expect(visible()).toEqual(['Mine', 'Answer ready']);
  });

  it('lets the reader\'s next toast go before it, also while it waits behind an Undo', () => {
    toast.success('Chat archived', { action: undo });
    news('Answer ready');
    toast.info('Copied link');
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Copied link']);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Answer ready']);
  });

  it('is not used up while two of the reader\'s own toasts follow each other', () => {
    news('Answer ready');
    toast.success('Saved');
    toast.info('Copied link');
    expect(visible()).toEqual(['Copied link']);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Answer ready']);
  });

  it('stays while the reader points at it, so their press does not land on another card', () => {
    useToastStore.getState().hold('pointer', news('Answer ready'));
    toast.success('Chat archived', { action: undo });
    expect(visible()).toEqual(['Answer ready']);
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(8000);
    expect(visible()).toEqual(['Chat archived']);
  });

  it('does not replace other news, nor an Undo', () => {
    toast.success('Chat archived', { action: undo });
    news('Answer 1 ready');
    news('Answer 2 ready');
    expect(visible()).toEqual(['Chat archived']);
    vi.advanceTimersByTime(4000);
    expect(visible()).toEqual(['Answer 1 ready']);
    vi.advanceTimersByTime(8000);
    expect(visible()).toEqual(['Answer 2 ready']);
  });
});

describe('toasts on one topic', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const showing = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting);
  const archived = (name: string, onClick = () => {}, topic: string | undefined = 'archived') =>
    toast.success(`${name} archived`, { topic, action: { label: 'Undo', onClick } });

  it('the next one takes the place of the one before, so Undo takes back the last press', () => {
    const [first, second] = [vi.fn(), vi.fn()];
    archived('One', first);
    vi.advanceTimersByTime(1000);
    archived('Two', second);
    expect(showing().map((t) => t.title)).toEqual(['Two archived']);
    showing()[0].action?.onClick?.();
    expect([first.mock.calls.length, second.mock.calls.length]).toEqual([0, 1]);
    // The first does not come back.
    vi.advanceTimersByTime(4000);
    expect(showing()).toEqual([]);
  });

  it('it takes the place of one that still waits for its turn too', () => {
    toast.success('Role updated', { action: { label: 'Undo', onClick: () => {} } });
    archived('One');
    archived('Two');
    vi.advanceTimersByTime(4000);
    expect(showing().map((t) => t.title)).toEqual(['Two archived']);
    vi.advanceTimersByTime(4000);
    expect(showing()).toEqual([]);
  });

  it('what waited behind the one before waits behind the next', () => {
    archived('One');
    toast.info('Copied link');
    archived('Two');
    expect(showing().map((t) => t.title)).toEqual(['Two archived']);
    vi.advanceTimersByTime(4000);
    expect(showing().map((t) => t.title)).toEqual(['Copied link']);
  });

  it.each([
    ['another topic', 'shared'],
    ['no topic', undefined],
  ])('a toast on %s waits, as behind any Undo', (_name, topic) => {
    archived('One');
    toast.success('Shared', { topic, action: { label: 'Undo', onClick: () => {} } });
    expect(showing().map((t) => t.title)).toEqual(['One archived']);
    vi.advanceTimersByTime(4000);
    expect(showing().map((t) => t.title)).toEqual(['Shared']);
  });
});

describe('Undo toast timing with a toast waiting behind it', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const showing = () => useToastStore.getState().toasts.find((t) => !t.isExiting && !t.isWaiting);

  it.each([
    ['success', 4000],
    ['warning', 4000],
  ] as const)('Undo stays for its full 4000ms, then the %s shows for its own %ims', (variant, ms) => {
    const onClick = vi.fn();
    toast.success('Chat archived', { action: { label: 'Undo', onClick } });
    vi.advanceTimersByTime(900);
    toast[variant]('Next');
    vi.advanceTimersByTime(4000 - 900 - 1);
    expect(showing()?.title).toBe('Chat archived');
    showing()?.action?.onClick?.();
    expect(onClick).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(showing()?.title).toBe('Next');
    vi.advanceTimersByTime(ms - 1);
    expect(showing()?.title).toBe('Next');
    vi.advanceTimersByTime(1);
    expect(showing()).toBeUndefined();
  });

  it('pausing the Undo toast holds the queue too', () => {
    const archived = toast.success('Chat archived', { action: { label: 'Undo', onClick: () => {} } });
    toast.info('Next');
    useToastStore.getState().hold('pointer', archived);
    vi.advanceTimersByTime(10_000);
    expect(showing()?.title).toBe('Chat archived');
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(4000);
    expect(showing()?.title).toBe('Next');
  });
});

describe('exit timing', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
    document.documentElement.style.removeProperty('--motion-surface');
  });

  it('removes a dismissed toast after the surface motion role', () => {
    document.documentElement.style.setProperty('--motion-surface', '240ms');
    const id = toast.info('Saved');
    toast.dismiss(id);
    vi.advanceTimersByTime(239);
    expect(find(id)).toBeDefined();
    vi.advanceTimersByTime(1);
    expect(find(id)).toBeUndefined();
  });

  it('removes it at once when the role is zero (reduced motion)', () => {
    document.documentElement.style.setProperty('--motion-surface', '0ms');
    const id = toast.info('Saved');
    toast.dismiss(id);
    vi.advanceTimersByTime(0);
    expect(find(id)).toBeUndefined();
  });
});

describe("a bare error toast right after the API client's error toast", () => {
  // What the API client shows for a failed call: a title for the kind of failure, the server's reason under it.
  const apiToast = () => {
    const id = toast.error('Action required', { description: 'A project named Ops already exists. Reference: r1' });
    markApiErrorToast(id);
    return id;
  };
  const showing = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting);

  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("takes the API toast's place as its title, keeping the server's reason", () => {
    const id = apiToast();
    expect(toast.error('Failed to rename project')).toBe(id);
    expect(showing()).toHaveLength(1);
    expect(showing()[0]).toMatchObject({
      id,
      variant: 'error',
      title: 'Failed to rename project',
      description: 'A project named Ops already exists. Reference: r1',
    });
  });

  it("keeps the caller's icon and duration: null keeps it up", () => {
    const id = apiToast();
    expect(toast.error('Failed to rename project', { duration: null, icon: 'folder' })).toBe(id);
    vi.advanceTimersByTime(60_000);
    expect(showing()).toHaveLength(1);
    expect(showing()[0]).toMatchObject({ id, title: 'Failed to rename project', icon: 'folder', duration: null });
  });

  it("keeps the caller's own duration for a fold", () => {
    const id = apiToast();
    toast.error('Failed to rename project', { duration: 10_000 });
    vi.advanceTimersByTime(9_000);
    expect(showing().map((t) => t.id)).toEqual([id]);
    vi.advanceTimersByTime(1_001);
    expect(showing()).toEqual([]);
  });

  it("toast.promise over the API toast for its error keeps errorOptions' icon and duration", async () => {
    let fail: (e: unknown) => void = () => {};
    const work = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
      errorOptions: { duration: null, icon: 'folder' },
    });
    const err = new Error('conflict');
    const apiId = apiToast();
    markErrorToasted(err, apiId);
    fail(err);
    await expect(work).rejects.toThrow('conflict');
    vi.advanceTimersByTime(60_000);
    expect(showing()).toHaveLength(1);
    expect(showing()[0]).toMatchObject({ id: apiId, title: 'Failed to rename project', icon: 'folder', duration: null });
  });

  it.each([
    ['an error with its own description', () => toast.error('2 of 5 failed', { description: 'The others were saved.' })],
    ['a success', () => toast.success('Saved')],
    ['an info', () => toast.info('Heads up')],
    ['a loading toast', () => toast.loading('Retrying…')],
  ])('%s shows beside it and leaves it', (_name, raise) => {
    const apiId = apiToast();
    const id = raise();
    expect(id).not.toBe(apiId);
    expect(showing().map((t) => t.id)).toEqual([id, apiId]);
  });

  it.each([
    ['once the failure is no longer being handled (a later task, even within 2 s)', 1],
    ['once the moment has passed (an unrelated failure later on)', 2001],
  ])('a bare error %s is its own notice, without the reason', (_name, later) => {
    apiToast();
    vi.advanceTimersByTime(later);
    toast.error('Name is required');
    expect(showing().map((t) => t.title)).toEqual(['Name is required', 'Action required']);
    expect(showing()[0].description).toBeUndefined();
  });

  it('two API failures in the same task: a bare toast takes neither reason', () => {
    apiToast();
    const second = toast.error('Access denied', { description: 'Admin access required. Reference: r2' });
    markApiErrorToast(second);

    const id = toast.error('Failed to rename project');

    expect(id).not.toBe(second);
    expect(showing()).toHaveLength(3);
    expect(showing()[0]).toMatchObject({ id, title: 'Failed to rename project' });
    expect(showing()[0].description).toBeUndefined();
  });

  it('the same API toast raised again in the task still takes the bare title', () => {
    const id = apiToast();
    markApiErrorToast(id);
    expect(toast.error('Failed to rename project')).toBe(id);
  });

  it('shows on its own when the API toast was closed', () => {
    const id = apiToast();
    toast.dismiss(id);
    toast.error('Failed to rename project');
    expect(showing().map((t) => t.title)).toEqual(['Failed to rename project']);
  });

  it("toast.promise's error that the API client did not show, over a loading toast an API toast replaced, does not take that toast's reason", async () => {
    let fail: (e: unknown) => void = () => {};
    const work = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
    });
    // Another call fails, in the same task as the rejection below: its API toast replaces the loading one.
    const apiId = apiToast();
    fail(new Error('boom'));
    await expect(work).rejects.toThrow('boom');
    expect(showing()).toHaveLength(2);
    expect(showing()[0].id).not.toBe(apiId);
    expect(showing()[0]).toMatchObject({ variant: 'error', title: 'Failed to rename project' });
    expect(showing()[0].description).toBeUndefined();
  });

  it("toast.promise over the API toast for its error keeps the API description and still calls errorOptions' onClose when that toast closes", async () => {
    const onClose = vi.fn();
    let fail: (e: unknown) => void = () => {};
    const work = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
      errorOptions: { onClose },
    });
    const err = new Error('conflict');
    const apiId = apiToast();
    markErrorToasted(err, apiId);
    fail(err);
    await expect(work).rejects.toThrow('conflict');
    expect(showing()[0]).toMatchObject({ id: apiId, title: 'Failed to rename project', description: 'A project named Ops already exists. Reference: r1' });
    expect(onClose).not.toHaveBeenCalled();
    toast.dismiss(apiId);
    expect(onClose.mock.calls).toEqual([['dismissed']]);
  });

  it("a bare caller's toast keeps its close button and screen edge when folded", () => {
    const id = apiToast();
    expect(toast.error('Failed to rename project', { showCloseButton: false, placement: 'top' })).toBe(id);
    expect(showing()[0]).toMatchObject({
      id,
      title: 'Failed to rename project',
      showCloseButton: false,
      placement: 'top',
      description: 'A project named Ops already exists. Reference: r1',
    });
  });

  it('a second fold that sets only a duration keeps the close button an earlier fold turned off', () => {
    const id = apiToast();
    expect(toast.error('Failed to rename project', { showCloseButton: false })).toBe(id);
    expect(toast.error('Failed to save project', { duration: 10_000 })).toBe(id);
    expect(showing()[0]).toMatchObject({
      id,
      title: 'Failed to save project',
      duration: 10_000,
      showCloseButton: false,
      description: 'A project named Ops already exists. Reference: r1',
    });
  });

  it("toast.promise folding a duration over an earlier fold keeps that fold's close button", async () => {
    let fail: (e: unknown) => void = () => {};
    const work = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
      errorOptions: { duration: 10_000 },
    });
    const err = new Error('conflict');
    const apiId = apiToast();
    expect(toast.error('Failed to save project', { showCloseButton: false })).toBe(apiId);
    markErrorToasted(err, apiId);
    fail(err);
    await expect(work).rejects.toThrow('conflict');
    expect(showing()[0]).toMatchObject({ id: apiId, title: 'Failed to rename project', duration: 10_000, showCloseButton: false });
  });

  it("toast.promise over the API toast for its error keeps errorOptions' close button and screen edge", async () => {
    let fail: (e: unknown) => void = () => {};
    const work = toast.promise(new Promise((_, reject) => { fail = reject; }), {
      loading: 'Renaming…',
      success: 'Renamed',
      error: 'Failed to rename project',
      errorOptions: { duration: null, showCloseButton: false, placement: 'top' },
    });
    const err = new Error('conflict');
    const apiId = apiToast();
    markErrorToasted(err, apiId);
    fail(err);
    await expect(work).rejects.toThrow('conflict');
    vi.advanceTimersByTime(60_000);
    expect(showing()).toHaveLength(1);
    expect(showing()[0]).toMatchObject({
      id: apiId,
      title: 'Failed to rename project',
      duration: null,
      showCloseButton: false,
      placement: 'top',
      description: 'A project named Ops already exists. Reference: r1',
    });
  });
});
