import { beforeEach, describe, expect, it } from 'vitest';
import { StreamError } from '@/lib/api/stream-errors';
import { ChatStreamError } from '../../stream-error';
import { DurableAdmissionError } from '../../harness-errors';
import { dateRefusalOf, noteDateRefusal } from '../date-refusal';
import { NEW_CHAT_KEY, useComposerFiltersStore } from '../../stores/composer-filters-store';

const FUTURE = "A date can't start in the future. Pick today or an earlier day, then send again.";
const GENERIC = "That date filter can't be used. Change or clear it, then send again.";
const refused = (message: string, status = 400) => new StreamError(message, status, undefined, { serverText: true });

beforeEach(() => useComposerFiltersStore.getState().reset());

describe('dateRefusalOf', () => {
  it('reads the 400 for an After bound in the future as its own sentence', () => {
    expect(dateRefusalOf(refused('createdAfter cannot be in the future.'))).toBe(FUTURE);
    expect(dateRefusalOf(refused('modifiedAfter cannot be in the future.'))).toBe(FUTURE);
  });

  it('reads any other field-named 400 for the dates as the generic sentence', () => {
    expect(dateRefusalOf(refused('createdAfter must be on or before createdBefore'))).toBe(GENERIC);
    expect(dateRefusalOf(refused('modifiedBefore must be a date'))).toBe(GENERIC);
  });

  it('reads the durable run refusal code, however it reaches the UI', () => {
    expect(dateRefusalOf(new ChatStreamError('The run failed', 'turn_dates_invalid'))).toBe(GENERIC);
    expect(dateRefusalOf(new DurableAdmissionError('HTTP_AGENT_HARNESS_TURN_DATES_INVALID', 'turn_dates_invalid', 400))).toBe(GENERIC);
    expect(dateRefusalOf(new StreamError('x', 400, 'turn_dates_invalid'))).toBe(GENERIC);
  });

  it('leaves every other failure alone', () => {
    expect(dateRefusalOf(refused('Model key is required'))).toBeNull();
    expect(dateRefusalOf(refused('createdAfter cannot be in the future.', 500))).toBeNull();
    expect(dateRefusalOf(new StreamError('offline'))).toBeNull();
    expect(dateRefusalOf(new Error('boom'))).toBeNull();
    expect(dateRefusalOf(null)).toBeNull();
    expect(dateRefusalOf('createdAfter cannot be in the future.')).toBeNull();
  });

  it('never repeats the server text', () => {
    expect(dateRefusalOf(refused('createdAfter 2099-01-01 cannot be in the future.'))).not.toContain('2099');
  });
});

describe('noteDateRefusal', () => {
  const s = () => useComposerFiltersStore.getState();
  const SENT = { createdAfter: '2026-12-01' };

  it('marks the conversation that sent the date, and no other', () => {
    s().setDate('slot-1', { field: 'created', after: '2026-12-01' });
    // A new chat opened meanwhile, with a date of its own.
    s().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-01' });
    s().setPeople('slot-2', [{ id: 'u', name: 'U' }]);
    expect(noteDateRefusal('slot-1', refused('createdAfter cannot be in the future.'), SENT)).toBe(FUTURE);
    expect(s().dateRefused).toEqual({ 'slot-1': FUTURE });
    s().setDate('slot-1', { field: 'created', after: '2026-12-02' });
    expect(s().dateRefused['slot-1']).toBeUndefined();
  });

  it('does not mark a date the person changed while the request was out', () => {
    s().setDate('slot-1', { field: 'created', after: '2026-12-02' });
    expect(noteDateRefusal('slot-1', refused('createdAfter cannot be in the future.'), SENT)).toBe(FUTURE);
    expect(s().dateRefused).toEqual({});
  });

  it('does not mark a date that was cleared', () => {
    noteDateRefusal('slot-1', refused('createdAfter cannot be in the future.'), SENT);
    expect(s().dateRefused).toEqual({});
  });

  it('marks nothing for another failure', () => {
    s().setDate('slot-1', { field: 'created', after: '2026-12-01' });
    expect(noteDateRefusal('slot-1', new Error('boom'), SENT)).toBeNull();
    expect(s().dateRefused).toEqual({});
  });
});
