import React, { useState } from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, screen, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { ConfirmationDialog, type ConfirmationDialogProps } from '../confirmation-dialog';

// jsdom lays nothing out; treat connected elements as rendered.
beforeEach(() => {
  vi.spyOn(Element.prototype, 'getClientRects').mockImplementation(function (this: Element) {
    return (this.isConnected ? [{}] : []) as unknown as DOMRectList;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

const base: ConfirmationDialogProps = {
  open: true,
  onOpenChange: () => {},
  title: 'Remove Priya?',
  message: 'She loses access to this workspace.',
  confirmLabel: 'Remove',
  onConfirm: () => {},
};

function renderDialog(props: Partial<ConfirmationDialogProps> = {}) {
  return render(
    <Theme>
      <ConfirmationDialog {...base} {...props} />
    </Theme>,
  );
}

const dialog = () => screen.getByRole('alertdialog');

describe('ConfirmationDialog', () => {
  it('is named by its title and takes the width of a question', () => {
    renderDialog();
    expect(screen.getByRole('alertdialog', { name: 'Remove Priya?' }).style.getPropertyValue('--max-width')).toBe('var(--dialog-sm)');
  });

  it.each([
    ['a string', 'She loses access to this workspace.', 'P'],
    ['markup', <span key="m">She loses access to this workspace.</span>, 'DIV'],
  ])('describes the dialog with %s message', (_kind, message, tag) => {
    renderDialog({ message });
    const description = document.getElementById(dialog().getAttribute('aria-describedby') ?? '')!;
    expect(description.tagName).toBe(tag);
    expect(description.textContent).toBe('She loses access to this workspace.');
  });

  it('puts the outline gray Cancel first and focuses it on open', () => {
    renderDialog();
    const buttons = screen.getAllByRole('button');
    expect(buttons[0].textContent).toBe('Cancel');
    expect(buttons[0].className).toContain('rt-variant-outline');
    expect(buttons[0].getAttribute('data-accent-color')).toBe('gray');
    expect(document.activeElement).toBe(buttons[0]);
  });
});

/** An opener that removes itself while the dialog is open, as a deleted row does. */
function Harness({ returnFocus }: { returnFocus?: boolean }) {
  const [open, setOpen] = useState(false);
  const [rowGone, setRowGone] = useState(false);
  return (
    <Theme>
      <button type="button" id="fallback">
        Add user
      </button>
      {!rowGone && (
        <button type="button" onClick={() => setOpen(true)}>
          Remove row
        </button>
      )}
      <button type="button" data-testid="remove-row" onClick={() => setRowGone(true)} hidden />
      <button type="button" data-testid="close" onClick={() => setOpen(false)} hidden />
      <ConfirmationDialog
        {...base}
        open={open}
        onOpenChange={setOpen}
        returnFocus={returnFocus}
        returnFocusFallback={() => document.getElementById('fallback')}
      />
    </Theme>
  );
}

async function openRemoveAndClose() {
  const opener = screen.getByRole('button', { name: 'Remove row' });
  act(() => opener.focus());
  act(() => opener.click());
  expect(screen.getByRole('alertdialog')).toBeTruthy();
  act(() => (screen.getByTestId('remove-row') as HTMLButtonElement).click());
  act(() => (screen.getByTestId('close') as HTMLButtonElement).click());
  // Radix moves focus on close in a zero-delay timeout.
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

describe('ConfirmationDialog focus return', () => {
  it('sends focus to the fallback when the opener is gone and returnFocus is set', async () => {
    render(<Harness returnFocus />);
    await openRemoveAndClose();
    expect(document.activeElement?.id).toBe('fallback');
  });

  it('leaves Radix focus handling alone without returnFocus', async () => {
    render(<Harness />);
    await openRemoveAndClose();
    expect(document.activeElement).toBe(document.body);
  });
});
