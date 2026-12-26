import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/chat/project-api', () => ({ ProjectApi: { create: vi.fn() } }));

import { CreateProjectDialog } from '../create-project-dialog';
import { ProjectApi } from '@/chat/project-api';
import { nodeError, serverRefusal } from '@/lib/api/__tests__/server-refusal';

afterEach(cleanup);

describe('CreateProjectDialog', () => {
  it('labels every field and counts characters against the limits', () => {
    render(
      <Theme>
        <CreateProjectDialog open onOpenChange={vi.fn()} onCreated={vi.fn()} />
      </Theme>,
    );
    expect(screen.getByLabelText('Name')).toBeTruthy();
    const description = screen.getByLabelText('Description');
    expect(screen.getByLabelText('Instructions')).toBeTruthy();
    expect(screen.getByText('0 / 1000')).toBeTruthy();
    expect(screen.getByText('0 / 8000')).toBeTruthy();

    fireEvent.change(description, { target: { value: 'hello' } });
    expect(screen.getByText('5 / 1000')).toBeTruthy();
  });

  it('shows the name error under the field only when there is one', () => {
    render(
      <Theme>
        <CreateProjectDialog open onOpenChange={vi.fn()} onCreated={vi.fn()} />
      </Theme>,
    );
    const name = screen.getByLabelText('Name');
    const [errorId, countId] = (name.getAttribute('aria-describedby') ?? '').split(' ');
    expect(document.getElementById(errorId)).toBeNull();
    expect(document.getElementById(countId)?.textContent).toContain('100');

    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    expect(screen.getByRole('alert').textContent).toBe('Name is required');
    expect(screen.getByRole('alert').id).toBe(errorId);
    expect(name.getAttribute('aria-invalid')).toBe('true');
  });

  it.each([
    ["the server's reason", serverRefusal(409, nodeError('HTTP_CONFLICT', 'A project named Ops already exists')), 'A project named Ops already exists'],
    ['a plain line, not the dialog title, when the reason is not for a reader', serverRefusal(400, { message: 'TypeError: x is undefined' }), "Couldn't create the project. Try again."],
  ])('a refused create shows %s and keeps the dialog open', async (_case, refusal, shown) => {
    vi.mocked(ProjectApi.create).mockRejectedValue(refusal);
    const onOpenChange = vi.fn();
    render(
      <Theme>
        <CreateProjectDialog open onOpenChange={onOpenChange} onCreated={vi.fn()} />
      </Theme>,
    );
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Ops' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    await waitFor(() => expect(screen.getByText(shown)).toBeTruthy());
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });
});
