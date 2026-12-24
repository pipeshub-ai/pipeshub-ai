import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';

import { ToastContainer } from '../toast-container';
import { toast, useToastStore } from '@/lib/store/toast-store';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

beforeEach(() => {
  window.matchMedia = vi.fn().mockReturnValue({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() });
});
afterEach(() => {
  cleanup();
  act(() => useToastStore.getState().clearAll());
});

describe('toast onClose through the host: what the reader pressed is the reason', () => {
  it('the close button says `close`', async () => {
    const onClose = vi.fn();
    render(<ToastContainer />);
    act(() => { toast.success('Removed', { onClose, action: { label: 'Undo', onClick: () => undefined } }); });
    await screen.findByText('Removed');
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(onClose.mock.calls).toEqual([['close']]);
  });

  it('the action button runs the action first, then says `action`; the handler hears it once', async () => {
    const order: string[] = [];
    const onClose = vi.fn((reason: string) => order.push(`close:${reason}`));
    render(<ToastContainer />);
    act(() => { toast.success('Removed', { onClose, action: { label: 'Undo', onClick: () => order.push('undo') } }); });
    await screen.findByText('Removed');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(order).toEqual(['undo', 'close:action']);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('a link action ends the toast too, so focus left on the link cannot hold it up', async () => {
    const onClose = vi.fn();
    render(<ToastContainer />);
    act(() => { toast.info('Asha shared a chat with you', { onClose, action: { label: 'Open chat', href: '#chat' } }); });
    const link = await screen.findByRole('link', { name: 'Open chat' });
    act(() => link.focus());
    fireEvent.click(link);
    expect(onClose.mock.calls).toEqual([['action']]);
  });

  it('an action that dismisses its own toast still ends it as `action`, once, after the action', async () => {
    const order: string[] = [];
    const onClose = vi.fn((reason: string) => order.push(`close:${reason}`));
    render(<ToastContainer />);
    let id = '';
    act(() => {
      id = toast.success('Removed', { onClose, action: { label: 'Undo', onClick: () => { order.push('undo'); toast.dismiss(id); } } });
    });
    await screen.findByText('Removed');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(order).toEqual(['undo', 'close:action']);
  });

  it('an action that replaces its loading toast and publishes the outcome under the old id leaves that outcome open', async () => {
    const outcomeClosed = vi.fn();
    render(<ToastContainer />);
    let id = '';
    act(() => {
      id = toast.loading('Working', {
        action: {
          label: 'Cancel',
          onClick: () => {
            toast.info('Other');
            toast.update(id, { variant: 'success', title: 'Done', onClose: outcomeClosed });
          },
        },
      });
    });
    await screen.findByText('Working');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(outcomeClosed).not.toHaveBeenCalled();
    expect(useToastStore.getState().toasts.some((t) => t.title === 'Done' && !t.isExiting)).toBe(true);
  });

  it('a press on the card text closes it as `close`', async () => {
    const onClose = vi.fn();
    render(<ToastContainer />);
    act(() => { toast.success('Removed', { onClose }); });
    fireEvent.click(await screen.findByText('Removed'));
    expect(onClose.mock.calls).toEqual([['close']]);
  });

  it('a card that is leaving takes no clicks, and its action does nothing if one still reaches it', async () => {
    const onClose = vi.fn();
    const action = vi.fn();
    render(<ToastContainer />);
    act(() => { toast.success('Removed', { onClose, action: { label: 'Undo', onClick: action } }); });
    await screen.findByText('Removed');
    const card = screen.getByText('Removed').closest('[role="status"]')!.firstElementChild as HTMLElement;
    expect(card.style.pointerEvents).toBe('auto');
    const id = useToastStore.getState().toasts[0].id;
    act(() => { useToastStore.getState().removeToast(id, 'timeout'); });
    expect((screen.getByText('Removed').closest('[role="status"]')!.firstElementChild as HTMLElement).style.pointerEvents).toBe('none');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(action).not.toHaveBeenCalled();
    expect(onClose.mock.calls).toEqual([['timeout']]);
  });
});
