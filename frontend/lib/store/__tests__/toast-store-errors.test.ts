/** An error or a refusal is shown at once: no other notice holds it back, and it takes no other notice away. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearSessionCache } from '@/lib/api/session-cache';
import { toast, useToastStore } from '../toast-store';

const shown = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting).map((t) => t.title);
const action = { label: 'View', onClick: () => {} };
const outage = () => toast.error('Services unavailable', { duration: null, action });

describe('errors beside notices that hold the others back', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('a refusal shows at once beside an outage notice, and each closes on its own', () => {
    const standing = outage();
    const refused = toast.error('Refused');
    expect(shown()).toEqual(['Refused', 'Services unavailable']);
    vi.advanceTimersByTime(6000 + 300);
    expect(shown()).toEqual(['Services unavailable']);
    toast.dismiss(standing);
    expect(shown()).toEqual([]);
    expect(refused).not.toBe(standing);
  });

  it('closing the outage notice leaves the refusal', () => {
    const standing = outage();
    toast.error('Refused');
    toast.dismiss(standing);
    expect(shown()).toEqual(['Refused']);
  });

  it('an outage notice raised over an error stays when the next notice comes', () => {
    outage();
    toast.success('Saved');
    expect(shown()).toEqual(['Saved', 'Services unavailable']);
    vi.advanceTimersByTime(4000 + 300);
    expect(shown()).toEqual(['Services unavailable']);
  });

  it('an Undo raised under an outage notice shows at once, and keeps its time', () => {
    outage();
    toast.success('Archived', { action });
    expect(shown()).toEqual(['Archived', 'Services unavailable']);
    toast.info('Copied');
    expect(shown()).toEqual(['Archived', 'Services unavailable']);
    vi.advanceTimersByTime(4000);
    expect(shown()).toEqual(['Copied', 'Services unavailable']);
  });

  it('an error beside an Undo leaves the Undo its own time, and what waits does not cut the error short', () => {
    toast.success('Archived', { action });
    toast.info('Copied');
    vi.advanceTimersByTime(3000);
    toast.error('Refused');
    expect(shown()).toEqual(['Refused', 'Archived']);
    vi.advanceTimersByTime(999);
    expect(shown()).toEqual(['Refused', 'Archived']);
    vi.advanceTimersByTime(1);
    expect(shown()).toEqual(['Refused']);
    vi.advanceTimersByTime(5000 + 300);
    expect(shown()).toEqual(['Copied']);
  });

  it('progress waiting behind an Undo shows its failure at once', () => {
    toast.success('Archived', { action });
    const saving = toast.loading('Saving');
    toast.update(saving, { variant: 'error', title: 'Could not save' });
    expect(shown()).toEqual(['Could not save', 'Archived']);
    vi.advanceTimersByTime(4000);
    expect(shown()).toEqual(['Could not save']);
    vi.advanceTimersByTime(2000 + 300);
    expect(shown()).toEqual([]);
  });

  it('a second error with a button does not take the first one away', () => {
    outage();
    toast.error('Some tools were removed', { action });
    toast.error('Refused');
    expect(shown()).toEqual(['Refused', 'Some tools were removed', 'Services unavailable']);
  });

  it('a pause on the Undo stays when an error comes beside it', () => {
    const archived = toast.success('Archived', { action });
    useToastStore.getState().hold('pointer', archived);
    toast.error('Refused');
    vi.advanceTimersByTime(6000 + 300);
    expect(shown()).toEqual(['Archived']);
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(4000);
    expect(shown()).toEqual([]);
  });

  it('pointing at a card keeps that one only', () => {
    toast.success('Archived', { action });
    const refused = toast.error('Refused');
    useToastStore.getState().hold('pointer', refused);
    vi.advanceTimersByTime(60_000);
    expect(shown()).toEqual(['Refused']);
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(6000 + 300);
    expect(shown()).toEqual([]);
  });

  it('a card kept by focus stays kept when the pointer leaves another', () => {
    const one = toast.error('One failed');
    const two = toast.error('Two failed');
    useToastStore.getState().hold('focus', one);
    useToastStore.getState().hold('pointer', two);
    useToastStore.getState().hold('pointer', null);
    vi.advanceTimersByTime(60_000);
    expect(shown()).toEqual(['One failed']);
  });

  it('errors beyond the places there are wait, and each gets its whole time and keeps its button', () => {
    for (const n of [1, 2, 3, 4, 5]) toast.error(`Failed ${n}`, { action });
    expect(shown()).toEqual(['Failed 3', 'Failed 2', 'Failed 1']);
    vi.advanceTimersByTime(6000);
    expect(shown()).toEqual(['Failed 5', 'Failed 4']);
    vi.advanceTimersByTime(5999);
    expect(useToastStore.getState().toasts.filter((t) => !t.isExiting).every((t) => !!t.action)).toBe(true);
    expect(shown()).toEqual(['Failed 5', 'Failed 4']);
    vi.advanceTimersByTime(1);
    expect(shown()).toEqual([]);
  });

  it('errors with no clock never take the last place from one with a clock', () => {
    for (const n of [1, 2, 3]) toast.error(`Standing ${n}`, { duration: null });
    expect(shown()).toEqual(['Standing 2', 'Standing 1']);
    toast.error('Refused');
    expect(shown()).toEqual(['Refused', 'Standing 2', 'Standing 1']);
  });

  it('progress that fails when every place is taken waits its turn', () => {
    const saving = toast.loading('Saving');
    for (const n of [1, 2, 3]) toast.error(`Failed ${n}`);
    const uploading = toast.loading('Uploading');
    toast.update(uploading, { variant: 'error', title: 'Could not upload' });
    expect(shown()).not.toContain('Could not upload');
    vi.advanceTimersByTime(6000);
    expect(shown()).toContain('Could not upload');
    expect(saving).not.toBe(uploading);
  });

  it('an error’s time stops while the page is in a background tab', () => {
    let state: DocumentVisibilityState = 'visible';
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => state);
    const goTo = (next: DocumentVisibilityState) => {
      state = next;
      document.dispatchEvent(new Event('visibilitychange'));
    };
    toast.error('Refused');
    vi.advanceTimersByTime(1000);
    goTo('hidden');
    toast.error('Also refused');
    vi.advanceTimersByTime(60_000);
    expect(shown()).toEqual(['Also refused', 'Refused']);
    goTo('visible');
    vi.advanceTimersByTime(4999);
    expect(shown()).toEqual(['Also refused', 'Refused']);
    vi.advanceTimersByTime(1);
    expect(shown()).toEqual(['Also refused']);
    visibility.mockRestore();
  });
});

describe('the same error raised again', () => {
  const errors = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && t.variant === 'error');

  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    useToastStore.getState().clearAll();
    vi.useRealTimers();
  });

  it('is one notice, with its time started again', () => {
    const first = toast.error('Save failed');
    vi.advanceTimersByTime(5000);
    expect(toast.error('Save failed')).toBe(first);
    vi.advanceTimersByTime(5000);
    expect(errors()).toHaveLength(1);
    vi.advanceTimersByTime(2000);
    expect(errors()).toHaveLength(0);
  });

  it('is one notice when a loading card turns into it', () => {
    const first = toast.error('Save failed');
    const loading = toast.loading('Saving');
    toast.update(loading, { variant: 'error', title: 'Save failed' });
    expect(errors().map((t) => t.id)).toEqual([first]);
    toast.dismiss(loading);
    expect(errors()).toHaveLength(0);
  });

  it('stays two when the words differ, or when each carries its own button', () => {
    toast.error('Save failed', { description: 'No space' });
    toast.error('Save failed', { description: 'No access' });
    expect(errors()).toHaveLength(2);
    useToastStore.getState().clearAll();
    toast.error('Reindex failed', { action: { label: 'Try Again', onClick: () => {} } });
    toast.error('Reindex failed', { action: { label: 'Try Again', onClick: () => {} } });
    expect(errors()).toHaveLength(2);
  });
});

describe('notices with a button and no clock', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    useToastStore.getState().clearAll();
    vi.useRealTimers();
  });
  const reload = { duration: null, action: { label: 'Reload', onClick: () => {} } };
  const up = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting).map((t) => t.title);

  it('the next one waits for the first, and neither holds up an ordinary notice or an error', () => {
    const first = toast.warning('Edited elsewhere', reload);
    toast.warning('Edited again', reload);
    expect(up()).toEqual(['Edited elsewhere']);
    toast.error('Refused');
    toast.success('Copied');
    expect(up().sort()).toEqual(['Copied', 'Edited elsewhere', 'Refused']);
    toast.dismiss(first);
    vi.advanceTimersByTime(10_000);
    expect(up()).toEqual(['Edited again']);
  });

  it('one that turns into it while another shows waits too', () => {
    const first = toast.warning('Edited elsewhere', reload);
    const saving = toast.loading('Saving');
    toast.update(saving, { variant: 'warning', title: 'Edited again', ...reload });
    expect(up()).toEqual(['Edited elsewhere']);
    toast.dismiss(first);
    expect(up()).toEqual(['Edited again']);
  });

  it('one that loses its button gives its place to the next', () => {
    const first = toast.warning('Edited elsewhere', reload);
    toast.warning('Edited again', reload);
    toast.update(first, { action: undefined });
    expect(up()).toContain('Edited again');
  });

  it('one that is given a button and no clock while another shows waits', () => {
    toast.warning('Edited elsewhere', reload);
    const plain = toast.info('Saving');
    toast.update(plain, reload);
    expect(up()).toEqual(['Edited elsewhere']);
  });

  it('one that turns into an error with no place left gives up its own to the next', () => {
    const first = toast.warning('Edited elsewhere', reload);
    toast.warning('Edited again', reload);
    toast.error('Outage one', reload);
    toast.error('Outage two', reload);
    toast.update(first, { variant: 'error', title: 'Outage three', ...reload });
    expect(up().sort()).toEqual(['Edited again', 'Outage one', 'Outage two']);
  });

  it('an error that turns into one gives its place to the next error', () => {
    toast.warning('Edited elsewhere', reload);
    const first = toast.error('Outage one', reload);
    toast.error('Outage two', reload);
    toast.error('Outage three', reload);
    toast.update(first, { variant: 'warning', title: 'Edited again', ...reload });
    expect(up().sort()).toEqual(['Edited elsewhere', 'Outage three', 'Outage two']);
  });

  it('what waited behind an Undo comes up beside it', () => {
    toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } });
    toast.warning('Edited elsewhere', reload);
    toast.success('Copied');
    vi.advanceTimersByTime(4_000);
    expect(up().sort()).toEqual(['Copied', 'Edited elsewhere']);
  });
});

describe('a notice changed while others show', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    useToastStore.getState().clearAll();
    vi.useRealTimers();
  });

  it('one that turns into an error with no place free waits behind the errors already waiting', () => {
    const first = toast.error('One', { duration: 60_000 });
    const second = toast.error('Two', { duration: 60_000 });
    toast.error('Three', { duration: 60_000 });
    const saving = toast.loading('Saving');
    toast.error('Waited first');
    toast.update(saving, { variant: 'error', title: 'Waited second' });
    toast.dismiss(first);
    expect(shown()).toContain('Waited first');
    expect(shown()).not.toContain('Waited second');
    toast.dismiss(second);
    expect(shown()).toContain('Waited second');
  });

  it('a new duration alone counts from now, and none keeps it until it is closed', () => {
    const longer = toast.error('Longer');
    const kept = toast.error('Kept');
    vi.advanceTimersByTime(3000);
    toast.update(longer, { duration: 10_000 });
    toast.update(kept, { duration: null });
    vi.advanceTimersByTime(9_999);
    expect(shown().sort()).toEqual(['Kept', 'Longer']);
    vi.advanceTimersByTime(1);
    expect(shown()).toEqual(['Kept']);
    vi.advanceTimersByTime(60_000);
    expect(shown()).toEqual(['Kept']);
  });

  it('the duration it already has does not give it more time', () => {
    const refused = toast.error('Refused', { duration: 6000 });
    vi.advanceTimersByTime(4000);
    toast.update(refused, { duration: 6000 });
    vi.advanceTimersByTime(1999);
    expect(shown()).toEqual(['Refused']);
    vi.advanceTimersByTime(1);
    expect(shown()).toEqual([]);
  });

  it('an error still waiting when the session ends is not shown in the next one', () => {
    const [first] = ['One', 'Two', 'Three'].map((title) => toast.error(title, { duration: 60_000 }));
    toast.error('Waiting', { description: 'Names something of the old session' });
    toast.error('Waiting with a Retry', { action });
    outage();
    clearSessionCache();
    expect(shown().sort()).toEqual(['One', 'Three', 'Two']);
    toast.dismiss(first);
    expect(shown().sort()).toEqual(['Services unavailable', 'Three', 'Two']);
    vi.advanceTimersByTime(120_000);
    expect(useToastStore.getState().toasts.map((t) => t.title)).toEqual(['Services unavailable']);
  });

  it('a new duration alone does not start the clock of one still waiting', () => {
    const shownOnes = ['One', 'Two', 'Three'].map((title) => toast.error(title, { duration: 60_000 }));
    const waiting = toast.error('Waiting');
    toast.update(waiting, { duration: 2000 });
    vi.advanceTimersByTime(5000);
    toast.dismiss(shownOnes[0]);
    expect(shown()).toContain('Waiting');
    vi.advanceTimersByTime(2000);
    expect(shown()).not.toContain('Waiting');
  });
});
