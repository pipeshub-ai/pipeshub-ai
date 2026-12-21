import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import {
  NOTIFICATION_EMITTER,
  bindNotificationEmitter,
} from '../../../../src/modules/notification/container/notification-emitter.bindings';
import {
  notificationExtensions,
  resetNotificationExtensions,
  useNotificationExtensions,
} from '../../../../src/modules/notification/registry/extensions';
import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import {
  SHARED_NOTIFICATION_EVENTS,
  buildNotificationRegistry,
} from '../../../../src/modules/notification/registry/shared-events';
import { NotificationProducer } from '../../../../src/modules/notification/service/notification.producer';
import { NOTIFICATION_EMAIL_DISPATCHER } from '../../../../src/modules/notification/service/notification-email.port';
import {
  notify,
  resetNotifier,
} from '../../../../src/modules/notification/registry/notifier';

const extra = {
  type: 'x.happened',
  severity: 'info' as const,
  title: () => 't',
  message: () => 'm',
};

describe('notification extensions', () => {
  afterEach(() => {
    resetNotificationExtensions();
    resetNotifier();
  });

  it('has the shared kinds and no duplicate type', () => {
    const types = SHARED_NOTIFICATION_EVENTS.map((e) => e.type);
    expect(new Set(types).size).to.equal(types.length);
    expect(
      buildNotificationRegistry().get('auth.passwordChanged'),
    ).to.not.equal(undefined);
  });

  it('adds the kinds a host registers', () => {
    useNotificationExtensions({ events: [extra] });
    expect(buildNotificationRegistry().get('x.happened')).to.equal(extra);
  });

  it('replaces the gate and the cache, and keeps adding events', () => {
    const gate = () => false;
    useNotificationExtensions({ events: [extra], mailGate: gate });
    useNotificationExtensions({ events: [] });
    expect(notificationExtensions().mailGate).to.equal(gate);
    expect(notificationExtensions().events).to.have.length(1);
  });

  it('binds one emitter once and `notify` reaches it', async () => {
    const publishEvent = sinon.stub().resolves();
    useNotificationExtensions({ events: [extra] });
    const container = new Container();
    container
      .bind(NotificationProducer)
      .toConstantValue({ start: async () => undefined, publishEvent } as any);
    const logger = {
      warn: () => undefined,
      error: () => undefined,
      info: () => undefined,
      debug: () => undefined,
    } as any;
    bindNotificationEmitter(container, logger);
    bindNotificationEmitter(container, logger);
    expect(container.get(NOTIFICATION_EMITTER)).to.be.instanceOf(
      NotificationEmitter,
    );
    expect(container.get(NOTIFICATION_EMITTER)).to.equal(
      container.get(NOTIFICATION_EMITTER),
    );
    expect(
      await notify('x.happened', { orgId: 'o', recipientUserIds: ['u'] }),
    ).to.equal(true);
    expect(publishEvent.calledOnce).to.equal(true);
  });

  it('counts mail-only sends on a cache set after the emitter was built', async () => {
    const mailed = {
      ...extra,
      type: 'x.mailed',
      inbox: false,
      mail: { template: 't' },
      dedupeKey: () => 'k',
    };
    useNotificationExtensions({ events: [mailed] });
    const dispatch = sinon.stub().resolves();
    const container = new Container();
    container.bind(NotificationProducer).toConstantValue({
      start: async () => undefined,
      publishEvent: sinon.stub(),
    } as any);
    container.bind(NOTIFICATION_EMAIL_DISPATCHER).toConstantValue({ dispatch });
    const logger = {
      warn: () => undefined,
      error: () => undefined,
      info: () => undefined,
      debug: () => undefined,
    } as any;
    bindNotificationEmitter(container, logger);
    container.get(NOTIFICATION_EMITTER);

    const increment = sinon.stub().resolves(2);
    useNotificationExtensions({ cache: () => ({ increment }) as any });
    await notify('x.mailed', {
      orgId: 'o',
      recipientUserIds: ['64b000000000000000000001'],
    });

    expect(increment.calledOnce).to.equal(true);
    expect(dispatch.called).to.equal(false);
  });

  it('does nothing and never throws where no notifier is wired', async () => {
    expect(await notify('group.deleted', { orgId: 'o' })).to.equal(false);
  });
});
