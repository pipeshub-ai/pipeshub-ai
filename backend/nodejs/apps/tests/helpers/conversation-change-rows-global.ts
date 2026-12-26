/**
 * Loaded by `.mocharc.yaml`. Every conversation write appends its change row to the outbox in the same transaction
 * (`libs/repositories/conversation/change-rows/mongo.ts`, `OutboxEvent.insertMany`). A unit test fakes the conversation
 * models it reads and writes and has no database: without this, that append would wait for a connection that never
 * comes. With no connection, the rows go to `unitChangeRows` instead; with one (an itest), they go to the store.
 * A test that stubs `insertMany` itself still wins, and `sinon.restore()` puts this back.
 *
 * In the same way a read of message rows asks whether their chats were handed over (`handedOverChats`), and whose a
 * failed run or card is that names no one (`turnWriters`): with no connection none was handed over and each is its
 * owner's, unless the test stubs those reads.
 */
import mongoose from 'mongoose';
import * as handOvers from '../../src/libs/repositories/conversation/hand-overs/mongo';
import { OutboxEvent } from '../../src/libs/repositories/outbox/schema/outbox.schema';

/** The change rows unit tests appended since the last `clearUnitChangeRows`, as their envelopes' payloads. */
export const unitChangeRows: Array<Record<string, unknown>> = [];
export const clearUnitChangeRows = (): void => {
  unitChangeRows.length = 0;
};

const insertMany = OutboxEvent.insertMany.bind(OutboxEvent);
// Some unit tests fake `readyState` on the connection itself, and one a test opened and closed keeps its database handle.
const connected = (): boolean =>
  !Object.prototype.hasOwnProperty.call(mongoose.connection, 'readyState') &&
  mongoose.connection.readyState === mongoose.ConnectionStates.connected &&
  mongoose.connection.db !== undefined;

OutboxEvent.insertMany = ((docs: unknown, ...rest: unknown[]) => {
  if (connected()) return (insertMany as (...a: unknown[]) => unknown)(docs, ...rest);
  for (const doc of Array.isArray(docs) ? docs : [docs]) {
    const value = (doc as { value?: unknown }).value;
    unitChangeRows.push(typeof value === 'string' ? (JSON.parse(value) as { payload: Record<string, unknown> }).payload : {});
  }
  return Promise.resolve(docs);
}) as typeof OutboxEvent.insertMany;

const handedOverChats = handOvers.handedOverChats;
(handOvers as { handedOverChats: typeof handedOverChats }).handedOverChats = (...args) =>
  connected() ? handedOverChats(...args) : Promise.resolve(new Map());

const turnWriters = handOvers.turnWriters;
(handOvers as { turnWriters: typeof turnWriters }).turnWriters = (...args) =>
  connected() ? turnWriters(...args) : Promise.resolve(new Map());
