import { expect } from 'chai';
import type mongoose from 'mongoose';

/**
 * The most rows or index keys any one statement on `collection` examined while `fn` ran, as MongoDB's profiler counted
 * them: what shows that a statement stays inside an index range whatever else the collection holds.
 */
export async function mostExamined(
  connection: mongoose.Connection,
  collection: string,
  fn: () => Promise<unknown>,
): Promise<number> {
  const db = connection.db!;
  const profile = db.collection('system.profile');
  await profile.drop().catch(() => undefined);
  await db.command({ profile: 2 });
  try {
    await fn();
  } finally {
    await db.command({ profile: 0 });
  }
  const seen = await profile.find({ ns: `${db.databaseName}.${collection}` }).toArray();
  await profile.drop().catch(() => undefined);
  expect(seen.length, `statements profiled on ${collection}`).to.be.greaterThan(0);
  return Math.max(...seen.map((o) => Math.max(Number(o.docsExamined ?? 0), Number(o.keysExamined ?? 0))));
}
