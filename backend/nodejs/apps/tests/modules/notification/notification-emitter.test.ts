/// <reference types="mocha" />
import { expect } from 'chai';
import { ACCESS_EVENTS } from '../../../src/modules/notification/registry/access-events';
import {
  type NotificationEventDefinition,
  NotificationEventRegistry,
} from '../../../src/modules/notification/registry/notification-event.registry';
import {
  DISABLED_EVENTS_ENV,
  LIVE_EVENTS_ENV,
  NotificationEmitter,
} from '../../../src/modules/notification/registry/notification-emitter';

const orgId = '507f1f77bcf86cd799439011';
const userId = '507f1f77bcf86cd799439012';

const entry = (type: string) => ({
  type,
  severity: 'info' as const,
  title: () => 't',
  message: () => 'm',
});

function setup(
  env: NodeJS.ProcessEnv = {},
  gate?: () => boolean,
  events: readonly NotificationEventDefinition<any>[] = [],
) {
  const published: any[] = [];
  const logs: string[] = [];
  const publisher = {
    start: async () => undefined,
    publishEvent: async (e: any) => {
      published.push(e.payload);
      return true;
    },
  };
  const logger = {
    warn: (m: string) => logs.push(m),
    error: (m: string) => logs.push(m),
  } as any;
  const registry = new NotificationEventRegistry()
    .register<{ name: string }>({
      type: 'thing.created',
      severity: 'info',
      title: (d) => `Created ${d.name}`,
      message: (d) => `${d.name} was created`,
      link: (d) => `/things/${d.name}`,
      dedupeKey: (d) => `thing.created:${d.name}`,
      mail: { template: 'thingCreated' },
    })
    .register({ ...entry('thing.off'), enabled: false });
  for (const event of events) registry.register(event);
  return {
    published,
    logs,
    emitter: new NotificationEmitter(registry, publisher, logger, gate, env),
  };
}

describe('notification/notification-emitter', () => {
  it('a notice about a collection carries its id, whatever happened to it; one about a team carries none', async () => {
    const { published, emitter } = setup({}, undefined, ACCESS_EVENTS);
    const kinds = ACCESS_EVENTS.map((e) => e.type).filter((t) => t.startsWith('collection.'));
    expect(kinds).to.have.length(4);
    for (const type of [...kinds, 'team.deleted'])
      await emitter.emit(type, { orgId, recipientUserIds: [userId], data: { subjectId: 'kb-1', name: 'n', bucket: 1 } });
    expect(published.map((p) => p.payload)).to.deep.equal([...kinds.map(() => ({ connectorId: 'kb-1' })), undefined]);
  });

  it('builds the event from the registry entry', async () => {
    const { emitter, published } = setup();
    const sent = await emitter.emit('thing.created', {
      orgId,
      recipientUserIds: [userId],
      data: { name: 'a' },
      mailData: { actorName: 'Ann' },
    });
    expect(sent).to.equal(true);
    expect(published[0]).to.include({
      orgId,
      type: 'thing.created',
      title: 'Created a',
      message: 'a was created',
      redirectLink: '/things/a',
      dedupeKey: 'thing.created:a',
      severity: 'info',
      status: 'unread',
    });
    expect(published[0].recipientUserIds).to.deep.equal([userId]);
    expect(published[0].emailIntent).to.deep.equal({
      actorName: 'Ann',
      template: 'thingCreated',
      title: 'Created a',
      message: 'a was created',
    });
  });

  it('does nothing for an unknown or disabled event, and says why for the unknown one', async () => {
    const { emitter, published, logs } = setup();
    expect(await emitter.emit('nope', { orgId })).to.equal(false);
    expect(await emitter.emit('thing.off', { orgId })).to.equal(false);
    expect(published).to.have.length(0);
    expect(logs).to.have.length(1);
  });

  it('is switched off by the environment list', async () => {
    const { emitter, published } = setup({
      [DISABLED_EVENTS_ENV]: ' other , thing.created',
    });
    expect(
      await emitter.emit('thing.created', { orgId, data: { name: 'a' } }),
    ).to.equal(false);
    expect(published).to.have.length(0);
  });

  it('leaves the email out when the gate refuses, and keeps the notification', async () => {
    const { emitter, published } = setup({}, () => false);
    await emitter.emit('thing.created', { orgId, data: { name: 'a' } });
    expect(published).to.have.length(1);
    expect(published[0].emailIntent).to.equal(undefined);
  });

  it('never throws when the broker fails', async () => {
    const registry = new NotificationEventRegistry().register(entry('x'));
    const logger = { warn: () => undefined, error: () => undefined } as any;
    const emitter = new NotificationEmitter(
      registry,
      {
        start: async () => undefined,
        publishEvent: async () => {
          throw new Error('down');
        },
      },
      logger,
    );
    expect(await emitter.emit('x', { orgId })).to.equal(false);
  });

  it('refuses a duplicate registration', () => {
    const r = new NotificationEventRegistry().register(entry('x'));
    expect(() => r.register(entry('x'))).to.throw('already registered');
  });

  describe('an event without an inbox notification', () => {
    const mailOnlySetup = (gate?: () => boolean, withSender = true) => {
      const published: any[] = [];
      const sent: any[] = [];
      const registry = new NotificationEventRegistry().register({
        type: 'thing.mailed',
        severity: 'info',
        title: () => 'Mailed',
        message: () => 'Only an email',
        link: () => '/things',
        dedupeKey: () => 'k1',
        mail: { template: 'thingMailed' },
        inbox: false,
      });
      const emitter = new NotificationEmitter(
        registry,
        {
          start: async () => undefined,
          publishEvent: async (e: any) => void published.push(e.payload),
        },
        { warn: () => undefined, error: () => undefined } as any,
        gate,
        {},
        withSender ? async (m) => void sent.push(m) : undefined,
      );
      return { emitter, published, sent };
    };

    it('goes only to the mail-only sender, never to the inbox topic', async () => {
      const { emitter, published, sent } = mailOnlySetup();
      expect(
        await emitter.emit('thing.mailed', {
          orgId,
          recipientUserIds: [userId],
        }),
      ).to.equal(true);
      expect(published).to.have.length(0);
      expect(sent).to.have.length(1);
      expect(sent[0]).to.include({
        type: 'thing.mailed',
        orgId,
        dedupeKey: 'k1',
        redirectLink: '/things',
      });
      expect(sent[0].emailIntent).to.include({
        template: 'thingMailed',
        title: 'Mailed',
        message: 'Only an email',
      });
    });

    it('sends nothing when the mail gate refuses', async () => {
      const { emitter, sent } = mailOnlySetup(() => false);
      expect(await emitter.emit('thing.mailed', { orgId })).to.equal(false);
      expect(sent).to.have.length(0);
    });

    it('sends nothing, and no inbox row either, where no mail-only sender is wired', async () => {
      const { emitter, published } = mailOnlySetup(undefined, false);
      expect(await emitter.emit('thing.mailed', { orgId })).to.equal(false);
      expect(published).to.have.length(0);
    });
  });

  describe('an event in shadow mode', () => {
    const shadowSetup = (env: NodeJS.ProcessEnv = {}) => {
      const published: any[] = [];
      const logs: any[] = [];
      const registry = new NotificationEventRegistry().register({
        ...entry('thing.new'),
        shadow: true,
      });
      const emitter = new NotificationEmitter(
        registry,
        {
          start: async () => undefined,
          publishEvent: async (e: any) => void published.push(e.payload),
        },
        {
          warn: () => undefined,
          error: () => undefined,
          info: (m: string, meta: any) => logs.push([m, meta]),
        } as any,
        undefined,
        env,
      );
      return { emitter, published, logs };
    };

    it('is decided and logged, and nothing is sent', async () => {
      const { emitter, published, logs } = shadowSetup();
      expect(
        await emitter.emit('thing.new', { orgId, recipientUserIds: [userId] }),
      ).to.equal(false);
      expect(published).to.have.length(0);
      expect(logs).to.have.length(1);
      expect(logs[0][1]).to.include({
        type: 'thing.new',
        orgId,
        recipientCount: 1,
      });
    });

    it('goes live when its type is listed, with no code change', async () => {
      const { emitter, published } = shadowSetup({
        [LIVE_EVENTS_ENV]: 'other, thing.new',
      });
      expect(await emitter.emit('thing.new', { orgId })).to.equal(true);
      expect(published).to.have.length(1);
    });

    it('stays off when the disabled list names it, even if it is listed live', async () => {
      const { emitter, published } = shadowSetup({
        [LIVE_EVENTS_ENV]: 'thing.new',
        [DISABLED_EVENTS_ENV]: 'thing.new',
      });
      expect(await emitter.emit('thing.new', { orgId })).to.equal(false);
      expect(published).to.have.length(0);
    });
  });
});
