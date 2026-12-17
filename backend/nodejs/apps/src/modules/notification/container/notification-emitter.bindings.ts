import { Container } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { NotificationEmitter } from '../registry/notification-emitter';
import { notificationExtensions } from '../registry/extensions';
import { createMailOnlySender } from '../registry/mail-only-sender';
import { setNotifier } from '../registry/notifier';
import { buildNotificationRegistry } from '../registry/shared-events';
import {
  INotificationEmailDispatcher,
  NOTIFICATION_EMAIL_DISPATCHER,
} from '../service/notification-email.port';
import { NotificationProducer } from '../service/notification.producer';

export const NOTIFICATION_EMITTER = Symbol.for('NotificationEmitter');

/**
 * The emitter features call to notify. It is built on first use, so a host that adds kinds or a mail rule with
 * `useNotificationExtensions` only has to do it before the first notification.
 */
export function bindNotificationEmitter(
  container: Container,
  logger: Logger,
): void {
  if (container.isBound(NOTIFICATION_EMITTER)) return;
  container
    .bind<NotificationEmitter>(NOTIFICATION_EMITTER)
    .toDynamicValue(() => {
      const extensions = notificationExtensions();
      return new NotificationEmitter(
        buildNotificationRegistry(),
        container.get(NotificationProducer),
        logger,
        extensions.mailGate,
        process.env,
        createMailOnlySender({
          // Read per mail, so a cache set at boot after the emitter was built is still used.
          cache: () => notificationExtensions().cache?.(),
          // Looked up when a mail goes out, so the emitter can be built before the dispatcher is rebound.
          dispatcher: {
            dispatch: (input) =>
              container
                .get<INotificationEmailDispatcher>(
                  NOTIFICATION_EMAIL_DISPATCHER,
                )
                .dispatch(input),
          },
        }),
      );
    })
    .inSingletonScope();
  setNotifier(() => container.get<NotificationEmitter>(NOTIFICATION_EMITTER));
}
