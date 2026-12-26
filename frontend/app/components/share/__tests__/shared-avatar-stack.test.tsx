import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: ({ name }: { name: string }) => <i>{name}</i> }));

import { SharedAvatarStack } from '../shared-avatar-stack';

afterEach(cleanup);

describe('SharedAvatarStack', () => {
  it('builds a face from the words of a name that start with a letter: "Darshan Godase (B)" is DG, not "D(" (NB-10)', async () => {
    const { container } = render(
      <Theme>
        <SharedAvatarStack members={[{ id: 'b', name: 'Darshan Godase (B)' }, { id: 's', name: 'sofia.chen' }, { id: 'v', name: 'Vansh' }]} />
      </Theme>,
    );
    await waitFor(() => expect(container.textContent).toBe('DGSCVA'));
  });

  it('shows a person, not "?", for a member with no name (still loading, or deleted)', async () => {
    const { container } = render(
      <Theme>
        <SharedAvatarStack members={[{ id: 'gone', name: '', type: 'user' }]} />
      </Theme>,
    );
    await waitFor(() => expect(container.textContent).toBe('person'));
  });
});
