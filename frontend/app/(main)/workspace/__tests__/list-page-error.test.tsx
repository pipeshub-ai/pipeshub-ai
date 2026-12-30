import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import UsersError from '../users/error';
import TeamsError from '../teams/error';
import GroupsError from '../groups/error';
import { useUsersStore } from '../users/store';
import { useTeamsStore } from '../teams/store';
import { useGroupsStore } from '../groups/store';

afterEach(cleanup);

describe('Try again on a crashed list page', () => {
  it.each([
    ['users', UsersError, () => useUsersStore.setState({ users: [null] as never }), () => useUsersStore.getState().users],
    ['teams', TeamsError, () => useTeamsStore.setState({ teams: [null] as never }), () => useTeamsStore.getState().teams],
    ['groups', GroupsError, () => useGroupsStore.setState({ groups: [null] as never }), () => useGroupsStore.getState().groups],
  ])('drops the stored %s it crashed on before the page is drawn again', (_name, ErrorPage, break_, rows) => {
    break_();
    let atReset: unknown;
    const reset = vi.fn(() => { atReset = rows(); });
    render(<Theme><ErrorPage error={new Error('bad row')} reset={reset} /></Theme>);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(reset).toHaveBeenCalledOnce();
    expect(atReset).toEqual([]);
  });
});
