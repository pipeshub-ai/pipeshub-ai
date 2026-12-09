/** What kafkajs hands `eachMessage`: one message of one partition. */
export interface PartitionDelivery {
  topic: string;
  partition: number;
  message: { key: Buffer; value: Buffer; offset: string };
}

/**
 * Runs `values` (each message's bytes, at offsets from `firstOffset` on) through `eachMessage` as kafkajs runs one
 * partition: each delivery is the first message not yet passed, and a message is passed only once `eachMessage`
 * returns. One whose `eachMessage` throws is delivered again, so nothing behind it is. Stops after `rounds`
 * deliveries and returns the offset of each delivery.
 */
export async function runPartition(
  eachMessage: (delivery: PartitionDelivery) => Promise<void>,
  values: string[],
  { topic = 'notification', partition = 2, firstOffset = 41, rounds = 4 } = {},
): Promise<string[]> {
  const delivered: string[] = [];
  let at = 0;
  while (at < values.length && delivered.length < rounds) {
    const offset = String(firstOffset + at);
    delivered.push(offset);
    try {
      await eachMessage({
        topic,
        partition,
        message: { key: Buffer.from('k'), value: Buffer.from(values[at]!), offset },
      });
      at += 1;
    } catch {
      // not passed: kafkajs delivers the same message again
    }
  }
  return delivered;
}
