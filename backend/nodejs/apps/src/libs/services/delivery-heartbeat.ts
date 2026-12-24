import { AsyncLocalStorage } from 'node:async_hooks';

/**
 * The broker's keep-alive for the delivery being handled: a handler that waits a long time (an outage) calls it so its
 * claim is not taken (a Redis entry idle past `claimMinIdleMs`) and its member is not fenced (Kafka's session timeout).
 */
export type DeliveryHeartbeat = () => Promise<void>;

const current = new AsyncLocalStorage<DeliveryHeartbeat>();

export const withDeliveryHeartbeat = <T>(
  beat: DeliveryHeartbeat,
  fn: () => Promise<T>,
): Promise<T> => current.run(beat, fn);

/** The heartbeat of the delivery this code handles; none outside a broker handler, and on a broker whose claims keep themselves alive. */
export const deliveryHeartbeat = (): DeliveryHeartbeat | undefined =>
  current.getStore();
