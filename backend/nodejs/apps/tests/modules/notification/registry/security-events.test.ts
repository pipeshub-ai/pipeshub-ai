/// <reference types="mocha" />
import { expect } from 'chai';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';
import {
  AUTH_ACCOUNT_UNLOCKED,
  AUTH_PASSWORD_CHANGED,
  AUTH_PASSWORD_RESET,
  AUTH_PASSWORD_SET,
  SECURITY_EVENTS,
} from '../../../../src/modules/notification/registry/security-events';

describe('notification/security-events', () => {
  it('registers every security event, mail only and live by default', () => {
    const registry = buildNotificationRegistry();
    for (const type of [
      AUTH_PASSWORD_CHANGED,
      AUTH_PASSWORD_RESET,
      AUTH_PASSWORD_SET,
      AUTH_ACCOUNT_UNLOCKED,
    ]) {
      const def = registry.get(type);
      expect(def, type).to.not.equal(undefined);
      expect(def!.inbox).to.equal(false);
      expect(def!.shadow).to.not.equal(true);
      expect(def!.mail?.template).to.equal(type);
    }
  });

  it('keys a repeat of the same change in the same minute to one mail', () => {
    for (const def of SECURITY_EVENTS) {
      const a = def.dedupeKey!({ userId: 'u1', bucket: 5 });
      expect(a).to.equal(def.dedupeKey!({ userId: 'u1', bucket: 5 }));
      expect(a).to.not.equal(def.dedupeKey!({ userId: 'u2', bucket: 5 }));
      expect(a).to.not.equal(def.dedupeKey!({ userId: 'u1', bucket: 6 }));
    }
  });
});
