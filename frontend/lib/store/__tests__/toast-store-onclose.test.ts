import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runToastAction, toast, useToastStore, type ToastCloseReason } from '../toast-store';

const find = (id: string) => useToastStore.getState().toasts.find((t) => t.id === id);
const undoable = (title: string, onClose: (reason: ToastCloseReason) => void) =>
  toast.success(title, { action: { label: 'Undo', onClick: () => undefined }, onClose });

describe('toast onClose: once, with its reason, on every way a toast can end', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useToastStore.getState().clearAll();
  });
  afterEach(() => {
    vi.useRealTimers();
    useToastStore.getState().clearAll();
  });

  it('timeout: the clock ending it says `timeout`, once, and the later exit cleanup does not say it again', () => {
    const onClose = vi.fn();
    const id = toast.success('Saved', { onClose });
    vi.advanceTimersByTime(4000 + 1);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledWith('timeout');
    vi.advanceTimersByTime(60_000);
    expect(find(id)).toBeUndefined();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it.each<[ToastCloseReason]>([['close'], ['action']])('a caller that says %s gets exactly that reason', (reason) => {
    const onClose = vi.fn();
    const id = toast.success('Saved', { onClose });
    useToastStore.getState().removeToast(id, reason);
    useToastStore.getState().removeToast(id, reason); // a second press while it fades
    expect(onClose.mock.calls).toEqual([[reason]]);
  });

  it('toast.dismiss(id) is `dismissed`', () => {
    const onClose = vi.fn();
    const id = toast.info('Working', { onClose });
    toast.dismiss(id);
    expect(onClose.mock.calls).toEqual([['dismissed']]);
  });

  it('an action that dismisses its own toast ends it as `action`, once, and the action still runs first', () => {
    const order: string[] = [];
    const onClose = vi.fn((reason: ToastCloseReason) => order.push(`close:${reason}`));
    const id: string = toast.success('Removed', {
      onClose,
      action: { label: 'Undo', onClick: () => { order.push('undo'); toast.dismiss(id); } },
    });
    runToastAction(id, () => useToastStore.getState().toasts[0].action?.onClick?.());
    useToastStore.getState().removeToast(id, 'action');
    expect(order).toEqual(['undo', 'close:action']);
  });

  it('a dismissal made outside an action is still `dismissed`', () => {
    const onClose = vi.fn();
    const id = toast.success('Removed', { onClose });
    runToastAction('another-toast', () => undefined);
    toast.dismiss(id);
    expect(onClose.mock.calls).toEqual([['dismissed']]);
  });

  it('replacement is complete before the replaced toast hears of it: a toast its handler raises is the one that shows, and B is not left beside it', () => {
    const closed: string[] = [];
    toast.info('A', {
      onClose: (reason) => {
        closed.push(`A:${reason}`);
        toast.success('C', { action: { label: 'Undo', onClick: () => undefined }, onClose: (r) => closed.push(`C:${r}`) });
      },
    });
    toast.info('B', { onClose: (r) => closed.push(`B:${r}`) });
    const showing = useToastStore.getState().toasts.filter((t) => !t.isExiting && !t.isWaiting);
    expect(showing.map((t) => t.title)).toEqual(['C']);
    expect(closed).toEqual(['A:replaced', 'B:replaced']);
  });

  it('a handler that clears everything closes the toast that replaced it, with that toast\'s own handler', () => {
    const onB = vi.fn();
    toast.info('A', { onClose: () => useToastStore.getState().clearAll() });
    toast.info('B', { onClose: onB });
    expect(onB.mock.calls).toEqual([['cleared']]);
    expect(useToastStore.getState().toasts.filter((t) => !t.isExiting)).toEqual([]);
  });

  it('a handler given to a loading toast after it was replaced is kept for its outcome, and the one that already fired is not called again', () => {
    const first = vi.fn();
    const later = vi.fn();
    const id = toast.loading('Working', { onClose: first });
    toast.info('Other');
    expect(first.mock.calls).toEqual([['replaced']]);
    toast.update(id, { onClose: later });
    toast.update(id, { variant: 'success', title: 'Done' });
    expect(later).not.toHaveBeenCalled();
    toast.dismiss(id);
    expect(later.mock.calls).toEqual([['dismissed']]);
    expect(first).toHaveBeenCalledTimes(1);
  });

  it('an action that dismisses its own toast and then carries on is finished before onClose hears of it', () => {
    const order: string[] = [];
    const id: string = toast.success('Removed', {
      onClose: (reason) => order.push(`close:${reason}`),
      action: { label: 'Undo', onClick: () => { toast.dismiss(id); order.push('rest of the action'); } },
    });
    runToastAction(id, () => useToastStore.getState().toasts[0].action?.onClick?.());
    useToastStore.getState().removeToast(id, 'action');
    expect(order).toEqual(['rest of the action', 'close:action']);
  });

  it('an action that dismisses its toast and then clears all is finished before onClose hears of it, and keeps its reason', () => {
    const order: string[] = [];
    const other = vi.fn();
    toast.info('Other', { onClose: other });
    const id: string = toast.success('Removed', {
      onClose: (reason) => order.push(`close:${reason}`),
      action: { label: 'Undo', onClick: () => { toast.dismiss(id); useToastStore.getState().clearAll(); order.push('rest of the action'); } },
    });
    runToastAction(id, () => useToastStore.getState().toasts.find((t) => t.id === id)?.action?.onClick?.());
    expect(order).toEqual(['rest of the action', 'close:action']);
  });

  it('a toast with a longer life than the others is not ended early, and its handler is not called while it shows', () => {
    const onClose = vi.fn();
    toast.success('Saved', { onClose, duration: 10_000 });
    vi.advanceTimersByTime(9_000);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('replaced: a newer toast taking the place of a plain one says `replaced`', () => {
    const onClose = vi.fn();
    toast.info('First', { onClose });
    toast.info('Second');
    expect(onClose.mock.calls).toEqual([['replaced']]);
  });

  it('a waiting toast that is dropped says `dropped` once, and never shows', () => {
    const first = vi.fn();
    const second = vi.fn();
    undoable('First', first);
    const waiting = undoable('Second', second);
    expect(find(waiting)?.isWaiting).toBe(true);
    toast.dismiss(waiting);
    expect(second.mock.calls).toEqual([['dropped']]);
    expect(first).not.toHaveBeenCalled();
    vi.advanceTimersByTime(60_000);
    expect(second).toHaveBeenCalledTimes(1);
  });

  it('a toast waiting behind an Undo toast does not hear anything while it waits, and has its full life once it shows', () => {
    const first = vi.fn();
    const second = vi.fn();
    undoable('First', first);
    const secondId = undoable('Second', second);
    vi.advanceTimersByTime(4000 + 1); // the first one's clock
    expect(first.mock.calls).toEqual([['timeout']]);
    expect(second).not.toHaveBeenCalled();
    expect(find(secondId)?.isWaiting).toBe(false);
    vi.advanceTimersByTime(3_000);
    expect(second).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1_100);
    expect(second.mock.calls).toEqual([['timeout']]);
  });

  it('clearAll: every toast that still has a handler, showing or waiting, hears `cleared` once, with the list already empty', () => {
    const seen: number[] = [];
    const one = vi.fn(() => seen.push(useToastStore.getState().toasts.length));
    const two = vi.fn(() => seen.push(useToastStore.getState().toasts.length));
    undoable('First', one);
    undoable('Second', two);
    useToastStore.getState().clearAll();
    expect(one.mock.calls).toEqual([['cleared']]);
    expect(two.mock.calls).toEqual([['cleared']]);
    expect(seen).toEqual([0, 0]);
    vi.advanceTimersByTime(60_000);
    useToastStore.getState().clearAll();
    expect(one).toHaveBeenCalledTimes(1);
    expect(two).toHaveBeenCalledTimes(1);
  });

  it('a handler that throws does not stop the store or the next handler', () => {
    const quiet = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const next = vi.fn();
    undoable('First', () => { throw new Error('boom'); });
    undoable('Second', next);
    expect(() => useToastStore.getState().clearAll()).not.toThrow();
    expect(next.mock.calls).toEqual([['cleared']]);
    quiet.mockRestore();
  });

  it('an error toast that has a handler is not folded into the API error toast, so its handler stays its own', () => {
    const onClose = vi.fn();
    const id = toast.error('Could not save', { onClose });
    toast.dismiss(id);
    expect(onClose.mock.calls).toEqual([['dismissed']]);
  });

  it('a toast without a handler behaves as before', () => {
    const id = toast.success('Saved');
    expect(find(id)).toBeDefined();
    vi.advanceTimersByTime(5_000);
    expect(find(id)).toBeUndefined();
  });

  it('exactly once: a toast removed, then everything cleared inside its exit window, hears one reason', () => {
    const onClose = vi.fn();
    const id = toast.success('Saved', { onClose });
    useToastStore.getState().removeToast(id, 'close');
    useToastStore.getState().clearAll();
    vi.advanceTimersByTime(60_000);
    useToastStore.getState().removeToast(id, 'timeout');
    expect(onClose.mock.calls).toEqual([['close']]);
  });

  it('a handler given by update to a loading toast that a newer toast replaced is called once, when the outcome ends', () => {
    const onClose = vi.fn();
    const loading = toast.loading('Working');
    toast.info('Something else');
    toast.update(loading, { variant: 'success', title: 'Done', onClose });
    const shown = useToastStore.getState().toasts.find((t) => t.title === 'Done');
    expect(shown).toBeDefined();
    expect(onClose).not.toHaveBeenCalled();
    useToastStore.getState().removeToast(shown!.id, 'close');
    useToastStore.getState().clearAll();
    expect(onClose.mock.calls).toEqual([['close']]);
  });

  it('a handler given by update to a toast that is showing is called once', () => {
    const onClose = vi.fn();
    const id = toast.loading('Working');
    toast.update(id, { variant: 'success', title: 'Done', onClose });
    vi.advanceTimersByTime(4_100);
    expect(onClose.mock.calls).toEqual([['timeout']]);
  });
});
