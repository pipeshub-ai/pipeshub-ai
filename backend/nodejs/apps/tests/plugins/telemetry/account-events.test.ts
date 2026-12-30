import { expect } from 'chai';
import { emitPlatformEvent } from '../../../src/libs/platform-events';
import { loadPlugins, resetPlugins } from '../../../src/libs/plugins';
import {
  setUserRepository,
  type UserRepository,
} from '../../../src/libs/repositories/user';
import telemetryPlugin from '../../../src/plugins/telemetry';
import {
  eventBuffer,
  type BufferedEvent,
} from '../../../src/plugins/telemetry/event-buffer';

const ORG = '6b26eb5c75409ea0588cc0a6';
const CREATOR = '6b26eb5c75409ea0588cc0a7';
const MEMBER = '6b26eb5c75409ea0588cc0a8';

/** A user store whose only answer is the org's longest-standing account. */
const oldest = (id: string | null | Error): UserRepository =>
  ({
    getOldestId: async () => {
      if (id instanceof Error) throw id;
      return id;
    },
  }) as unknown as UserRepository;

const settle = (): Promise<void> => new Promise((r) => setImmediate(r));

/** Nothing that names a person or a credential: ids only. */
function expectNoPersonalData(events: BufferedEvent[]): void {
  const text = JSON.stringify(events);
  expect(text).not.to.match(/@|email|fullName|token=|phpat_|Bearer|reset-password/i);
}

describe('telemetry plug-in: account and access events', () => {
  beforeEach(async () => {
    resetPlugins();
    await loadPlugins([telemetryPlugin]);
    eventBuffer.drain();
  });

  afterEach(() => {
    resetPlugins();
    setUserRepository();
    eventBuffer.drain();
  });

  it('records invite_sent, password_reset, user_deactivated, user_removed and pat_revoked with raw ids only', () => {
    emitPlatformEvent('user.invited', { orgId: ORG, userId: MEMBER });
    emitPlatformEvent('user.password_reset.completed', { orgId: ORG, userId: MEMBER });
    emitPlatformEvent('user.deactivated', { orgId: ORG, userId: MEMBER });
    emitPlatformEvent('user.removed', { orgId: ORG, userId: MEMBER });
    emitPlatformEvent('personal_access_token.revoked', { orgId: ORG, userId: CREATOR, byAdmin: true });
    const events = eventBuffer.drain();
    expect(events.map((e) => [e.event, e.props])).to.deep.equal([
      ['invite_sent', { orgId: ORG, userId: MEMBER }],
      ['password_reset', { orgId: ORG, userId: MEMBER }],
      ['user_deactivated', { orgId: ORG, userId: MEMBER }],
      ['user_removed', { orgId: ORG, userId: MEMBER }],
      ['pat_revoked', { orgId: ORG, userId: CREATOR, by_admin: true }],
    ]);
    expectNoPersonalData(events);
  });

  it("a first sign-in is a signup; an invited member's is also invite_accepted", async () => {
    setUserRepository(oldest(CREATOR));
    emitPlatformEvent('user.account_setup.completed', { orgId: ORG, userId: MEMBER });
    await settle();
    const events = eventBuffer.drain();
    expect(events.map((e) => [e.event, e.props])).to.deep.equal([
      ['signup', { orgId: ORG, userId: MEMBER, email: undefined, domain: 'unknown' }],
      ['invite_accepted', { orgId: ORG, userId: MEMBER }],
    ]);
    expectNoPersonalData(events);
  });

  it("the org creator's first sign-in is a signup only", async () => {
    setUserRepository(oldest(CREATOR));
    emitPlatformEvent('user.account_setup.completed', { orgId: ORG, userId: CREATOR });
    await settle();
    expect(eventBuffer.drain().map((e) => e.event)).to.deep.equal(['signup']);
  });

  it('records no invite_accepted when the org cannot be read', async () => {
    setUserRepository(oldest(new Error('store down')));
    emitPlatformEvent('user.account_setup.completed', { orgId: ORG, userId: MEMBER });
    await settle();
    expect(eventBuffer.drain().map((e) => e.event)).to.deep.equal(['signup']);
  });
});
