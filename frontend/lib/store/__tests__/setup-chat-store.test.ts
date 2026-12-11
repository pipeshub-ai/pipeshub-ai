import { beforeEach, describe, expect, it } from 'vitest';
import { useSetupChatStore } from '../setup-chat-store';

beforeEach(() => {
  window.localStorage.clear();
  useSetupChatStore.setState({ skipped: {}, panel: null });
});

describe('useSetupChatStore', () => {
  it('keeps steps put off per organization', () => {
    const { skip } = useSetupChatStore.getState();
    skip('org1', 'app');
    skip('org1', 'app');
    skip('org2', 'mail');
    expect(useSetupChatStore.getState().skipped).toEqual({ org1: ['app'], org2: ['mail'] });
  });

  it('saves what was put off, but not an open panel', () => {
    useSetupChatStore.getState().skip('org1', 'invite');
    useSetupChatStore.getState().openPanel('mail');
    const saved = JSON.parse(window.localStorage.getItem('pipeshub-setup-chat') ?? '{}');
    expect(saved.state).toEqual({ skipped: { org1: ['invite'] } });
  });
});
