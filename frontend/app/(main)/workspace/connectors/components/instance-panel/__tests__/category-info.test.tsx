import React from 'react';
import { describe, it, expect, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, waitFor, act } from '@testing-library/react';
import { CategoryInfo } from '../category-info';
import { installDomShims, renderInTheme } from '../../../__tests__/fixtures';

// jsdom has no PointerEvent, so fireEvent cannot set pointerType; React reads pointerover/out for enter/leave.
function pointer(el: Element, type: 'pointerover' | 'pointerout' | 'pointerdown', pointerType: string) {
  const e = new MouseEvent(type, { bubbles: true, cancelable: true });
  Object.defineProperty(e, 'pointerType', { value: pointerType });
  act(() => { el.dispatchEvent(e); });
}

beforeEach(installDomShims);
afterEach(cleanup);

const renderInfo = () => {
  renderInTheme(<CategoryInfo label="What Not indexed includes" categories={['Not started', 'Paused']} />);
  return screen.getByRole('button', { name: 'What Not indexed includes' });
};

describe('CategoryInfo', () => {
  it('opens on a mouse hover and stays open when that mouse then clicks', async () => {
    const button = renderInfo();
    pointer(button, 'pointerover', 'mouse');
    expect(await screen.findByText('Paused')).toBeTruthy();
    pointer(button, 'pointerdown', 'mouse');
    fireEvent.click(button);
    expect(screen.getByText('Not started')).toBeTruthy();
    pointer(button, 'pointerout', 'mouse');
    await waitFor(() => expect(screen.queryByText('Paused')).toBeNull());
  });

  it('ignores a finger entering, and opens and closes on its taps', async () => {
    const button = renderInfo();
    pointer(button, 'pointerover', 'touch');
    expect(screen.queryByText('Paused')).toBeNull();
    pointer(button, 'pointerdown', 'touch');
    fireEvent.click(button);
    expect(await screen.findByText('Paused')).toBeTruthy();
    pointer(button, 'pointerout', 'touch');
    expect(screen.getByText('Paused')).toBeTruthy();
    pointer(button, 'pointerdown', 'touch');
    fireEvent.click(button);
    await waitFor(() => expect(screen.queryByText('Paused')).toBeNull());
  });

  it('opens from the keyboard and closes on Escape, handing focus back to the button', async () => {
    const button = renderInfo();
    fireEvent.click(button);
    const bubble = await screen.findByRole('dialog');
    fireEvent.keyDown(bubble, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(button);
  });

  it('opens on a mouse click after Escape closed what a hover opened', async () => {
    const button = renderInfo();
    pointer(button, 'pointerover', 'mouse');
    fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    pointer(button, 'pointerdown', 'mouse');
    fireEvent.click(button);
    expect(await screen.findByRole('dialog')).toBeTruthy();
  });

  it('leaves focus where the reader is when a hover opens and closes it', async () => {
    renderInTheme(
      <>
        <input aria-label="Search" />
        <CategoryInfo label="What Not indexed includes" categories={['Not started', 'Paused']} />
      </>,
    );
    const input = screen.getByRole('textbox', { name: 'Search' });
    input.focus();
    const button = screen.getByRole('button', { name: 'What Not indexed includes' });
    pointer(button, 'pointerover', 'mouse');
    expect(await screen.findByText('Paused')).toBeTruthy();
    expect(document.activeElement).toBe(input);
    pointer(button, 'pointerout', 'mouse');
    await waitFor(() => expect(screen.queryByText('Paused')).toBeNull());
    expect(document.activeElement).toBe(input);
  });
});
