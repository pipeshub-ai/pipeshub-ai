import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../api', () => ({
  PatApi: {
    getScopes: vi.fn().mockResolvedValue({
      scopes: [{ name: 'kb:read', description: 'Read', category: 'Knowledge Base' }],
    }),
    createToken: vi.fn(),
  },
}));

import { PatApi } from '../api';
import { CreatePatPanel } from '../components/create-pat-panel';

afterEach(() => cleanup());

function renderPanel() {
  return render(
    <Theme>
      <CreatePatPanel open onOpenChange={() => {}} />
    </Theme>,
  );
}

const createButton = () => screen.getByRole('button', { name: 'Create token' }) as HTMLButtonElement;

describe('CreatePatPanel validation (one pattern for create forms)', () => {
  it('marks the name required and keeps Create disabled until it has text', async () => {
    renderPanel();
    const name = (await screen.findByLabelText(/^Token name/)) as HTMLInputElement;
    await waitFor(() => expect(screen.getByText('kb:read')).toBeTruthy());
    expect(name.getAttribute('aria-required')).toBe('true');
    expect(createButton().disabled).toBe(true);
    fireEvent.change(name, { target: { value: 'CI token' } });
    expect(createButton().disabled).toBe(false);
  });

  it('says why under the field once it is left empty, and marks it invalid', async () => {
    renderPanel();
    const name = await screen.findByLabelText(/^Token name/);
    fireEvent.focus(name);
    fireEvent.blur(name);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBeTruthy();
    expect(name.getAttribute('aria-invalid')).toBe('true');
    expect(name.getAttribute('aria-describedby')).toContain(alert.id);
  });
});

describe('CreatePatPanel permissions and result', () => {
  it("ticks a permission by its name, which is also the tick's label", async () => {
    renderPanel();
    const tick = await screen.findByRole('checkbox', { name: /kb:read/ });
    const before = tick.getAttribute('aria-checked');
    fireEvent.click(screen.getByText('kb:read'));
    expect(tick.getAttribute('aria-checked')).not.toBe(before);
    expect(screen.getByRole('checkbox', { name: 'Knowledge Base' })).toBeTruthy();
  });

  it('leaves only Done once the token exists: there is nothing to cancel', async () => {
    vi.mocked(PatApi.createToken).mockResolvedValue({ token: { accessToken: 'made-up' } } as never);
    renderPanel();
    fireEvent.change(await screen.findByLabelText(/^Token name/), { target: { value: 'CI token' } });
    await screen.findByText('kb:read');
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
    fireEvent.click(createButton());
    expect(await screen.findByRole('button', { name: 'Done' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull();
  });
});
