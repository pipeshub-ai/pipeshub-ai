/// <reference types="mocha" />
import { expect } from 'chai';
import { CONFIG_EVENTS } from '../../../../src/modules/notification/registry/config-events';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';

describe('notification/config-events', () => {
  it('registers every config event live by default', () => {
    const registry = buildNotificationRegistry();
    for (const def of CONFIG_EVENTS) {
      expect(registry.get(def.type)?.shadow, def.type).to.not.equal(true);
    }
  });

  it('keys a burst of edits in one org and minute to one notice', () => {
    for (const def of CONFIG_EVENTS) {
      const d = { orgId: 'o1', bucket: 3 };
      expect(def.dedupeKey!(d)).to.equal(def.dedupeKey!({ ...d }));
      expect(def.dedupeKey!(d)).to.not.equal(
        def.dedupeKey!({ ...d, orgId: 'o2' }),
      );
    }
  });
});
