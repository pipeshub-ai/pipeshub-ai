/// <reference types="mocha" />
import { expect } from 'chai';
import {
  DISABLED_EVENTS_ENV,
  eventIsLive,
} from '../../../../src/modules/notification/registry/notification-emitter';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';
import { sendEveryKind, USER } from './send-every-kind';

describe('notification/live by default', () => {
  it('sends every shared kind when no switch is set', async () => {
    const registry = buildNotificationRegistry();
    const { sent, payloads } = await sendEveryKind(registry, {});
    const kinds = registry.list().map((d) => d.type);
    expect(kinds.length).to.be.greaterThan(15);
    expect(sent.sort()).to.deep.equal([...kinds].sort());
    for (const def of registry.list()) {
      expect(def.shadow, def.type).to.not.equal(true);
      // A kind with a template always carries its mail, and one with none carries none.
      const intent = payloads[def.type].emailIntent;
      if (def.mail)
        expect(intent?.template, def.type).to.equal(def.mail.template);
      else expect(intent, def.type).to.equal(undefined);
    }
  });

  it('sends each kind to the recipient it was given, once', async () => {
    const { sent, payloads } = await sendEveryKind(
      buildNotificationRegistry(),
      {},
    );
    expect(new Set(sent).size).to.equal(sent.length);
    for (const type of sent) {
      const to = payloads[type].recipientUserIds;
      expect(to, type).to.deep.equal([USER]);
    }
  });

  it('stops exactly the kinds the disabled list names', async () => {
    const registry = buildNotificationRegistry();
    const kinds = registry.list().map((d) => d.type);
    const off = [kinds[0], kinds[1]];
    const { sent } = await sendEveryKind(registry, {
      [DISABLED_EVENTS_ENV]: off.join(', '),
    });
    expect(sent.sort()).to.deep.equal(
      kinds.filter((t) => !off.includes(t)).sort(),
    );
  });

  it('treats a send outside the emitter the same way', () => {
    expect(eventIsLive('any.kind', {})).to.equal(true);
    expect(
      eventIsLive('any.kind', { [DISABLED_EVENTS_ENV]: 'a, any.kind' }),
    ).to.equal(false);
    expect(
      eventIsLive('other.kind', { [DISABLED_EVENTS_ENV]: 'any.kind' }),
    ).to.equal(true);
  });
});
