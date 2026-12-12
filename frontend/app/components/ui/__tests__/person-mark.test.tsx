import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { PersonMark, initialsOf } from '../person-mark';

afterEach(() => cleanup());

const box = (size?: 16 | 20 | 24) => {
  const { container } = render(
    <Theme>
      <PersonMark name="Arjun Rao" size={size} />
    </Theme>,
  );
  return container.querySelector('[aria-hidden]') as HTMLElement;
};

describe('PersonMark', () => {
  it('sizes on tokens: 16 is --space-4, 20 is --space-4 + --space-1, 24 is --space-5 (tables)', () => {
    expect(box().style.width).toBe('var(--space-4)');
    expect(box(20).style.width).toBe('calc(var(--space-4) + var(--space-1))');
    const table = box(24);
    expect(table.style.width).toBe('var(--space-5)');
    expect(table.style.height).toBe('var(--space-5)');
    expect(table.textContent).toBe('AR');
  });

  it('takes initials from the name only', () => {
    expect(initialsOf('arjun rao')).toBe('AR');
    expect(initialsOf('Priya')).toBe('P');
    expect(initialsOf('  ')).toBe('');
  });

  it('skips words that do not start with a letter, such as a stored "(Unlicensed)" suffix', () => {
    expect(initialsOf('Nishchay Sharma (Unlicensed)')).toBe('NS');
    expect(initialsOf('Kushagra (Unlicensed)')).toBe('K');
    expect(initialsOf('Ana - Ops')).toBe('AO');
    expect(initialsOf('(bot)')).toBe('(');
  });
});
