import { fireEvent, screen } from '@testing-library/react';

/** ⋯ on the answer's row, by its name in the app's words. */
const MORE = 'More options';

/**
 * Whether the answer offers an action, by its name: on the row, or behind ⋯ (Read aloud, Regenerate, and a Like or
 * Dislike not yet set). Opens ⋯ to look, and leaves it open.
 */
export function answerOffers(name: string): boolean {
  // An open menu hides the rest of the page from the accessibility tree.
  if (screen.queryByRole('button', { name, hidden: true })) return true;
  if (!screen.queryByRole('menu')) {
    const more = screen.queryByRole('button', { name: MORE });
    if (!more) return false;
    fireEvent.keyDown(more, { key: 'Enter' });
  }
  return screen.queryByRole('menuitem', { name }) !== null;
}

/** Runs one of the answer's actions, from the row or from ⋯. */
export function pickAnswerAction(name: string): void {
  const onRow = screen.queryByRole('button', { name, hidden: true });
  if (onRow) {
    fireEvent.click(onRow);
    return;
  }
  if (!screen.queryByRole('menu')) fireEvent.keyDown(screen.getByRole('button', { name: MORE }), { key: 'Enter' });
  fireEvent.click(screen.getByRole('menuitem', { name }));
}
