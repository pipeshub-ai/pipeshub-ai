import { beforeEach, describe, expect, it } from 'vitest';
import { useSetupChatStore } from '../setup-chat-store';

beforeEach(() => {
  window.localStorage.clear();
  useSetupChatStore.setState({ skipped: {} });
});

describe('useSetupChatStore', () => {
  it('keeps steps put off per organization', () => {
    const { skip } = useSetupChatStore.getState();
    skip('org1', 'app');
    skip('org1', 'app');
    skip('org2', 'mail');
    expect(useSetupChatStore.getState().skipped).toEqual({ org1: ['app'], org2: ['mail'] });
  });

});
