import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import type { NotificationEventRegistry } from '../../../../src/modules/notification/registry/notification-event.registry';

const ORG = '507f1f77bcf86cd799439011';
export const USER = '507f1f77bcf86cd799439012';

/** Sends every kind of `registry` with the given env and reports which ones reached the broker or the mail sender. */
export async function sendEveryKind(
  registry: NotificationEventRegistry,
  env: NodeJS.ProcessEnv,
) {
  const sent: string[] = [];
  const payloads: Record<string, any> = {};
  const emitter = new NotificationEmitter(
    registry,
    {
      start: async () => undefined,
      publishEvent: async (e: any) => {
        sent.push(e.payload.type);
        payloads[e.payload.type] = e.payload;
        return true;
      },
    },
    {
      warn: () => undefined,
      error: () => undefined,
      info: () => undefined,
    } as any,
    () => true,
    env,
    async (m) => {
      sent.push(m.type);
      payloads[m.type] = m;
      return true;
    },
  );
  for (const def of registry.list()) {
    await emitter.emit(def.type, { orgId: ORG, recipientUserIds: [USER] });
  }
  return { sent, payloads };
}
