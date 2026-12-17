/// <reference types="mocha" />
import { expect } from 'chai';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';
import { GROUP_EVENTS } from '../../../../src/modules/notification/registry/group-events';

describe('notification/group-events', () => {
  it('registers every group event, live by default, with an inbox notification', () => {
    const registry = buildNotificationRegistry();
    for (const def of GROUP_EVENTS) {
      const found = registry.get(def.type);
      expect(found, def.type).to.not.equal(undefined);
      expect(found!.shadow).to.not.equal(true);
      expect(found!.inbox).to.equal(undefined);
    }
  });

  it('names the group and keys a repeat in the same minute to one notice', () => {
    for (const def of GROUP_EVENTS) {
      const d = { groupId: 'g1', groupName: 'Sales', bucket: 7 };
      expect(def.title(d) + def.message(d)).to.contain('Sales');
      expect(def.dedupeKey!(d)).to.equal(def.dedupeKey!({ ...d }));
      expect(def.dedupeKey!(d)).to.not.equal(
        def.dedupeKey!({ ...d, groupId: 'g2' }),
      );
    }
  });
});
