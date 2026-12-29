import { describe, expect, it } from 'vitest';
import {
  CHAT_RETENTION_DEFAULT_DAYS,
  deletesMore,
  needsConfirmation,
  parseChatRetentionDays,
  turnsOn,
  readChatRetention,
  withChatRetention,
} from '../chat-retention';

describe('chat retention helpers', () => {
  it('reads what is saved: off until turned on, and 365 days when none is saved', () => {
    expect(readChatRetention({})).toEqual({ enabled: false, dryRun: false, days: CHAT_RETENTION_DEFAULT_DAYS });
    expect(
      readChatRetention({ chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: true } } }),
    ).toEqual({ enabled: true, dryRun: true, days: 90 });
  });

  it('takes whole numbers from 7 to 3650 only', () => {
    for (const ok of ['7', '90', ' 365 ', '3650']) expect(parseChatRetentionDays(ok), ok).not.toBeNull();
    for (const bad of ['', '6', '3651', '1.5', '-7', '9e2', 'abc', '07a', '100000']) {
      expect(parseChatRetentionDays(bad), bad).toBeNull();
    }
  });

  it('saves everything it read with only the chat retention fields changed, and every other task kept', () => {
    const read = {
      softDeleteGraceDays: 60,
      chatRetentionDays: 365,
      anEditionKey: 'kept',
      tasks: { conversationPurge: { enabled: true, dryRun: false }, mailLog: { dryRun: true } },
    };
    expect(withChatRetention(read, { enabled: true, dryRun: true, days: 30 })).toEqual({
      softDeleteGraceDays: 60,
      chatRetentionDays: 30,
      anEditionKey: 'kept',
      tasks: {
        conversationPurge: { enabled: true, dryRun: false },
        mailLog: { dryRun: true },
        chatRetention: { enabled: true, dryRun: true },
      },
    });
    // The object it read is left as it was.
    expect(read.chatRetentionDays).toBe(365);
  });

  it('asks first only when a save makes chats go that did not before', () => {
    const off = { enabled: false, dryRun: false, days: 365 };
    const preview = { enabled: true, dryRun: true, days: 90 };
    const live = { enabled: true, dryRun: false, days: 90 };
    expect(deletesMore(off, live)).toBe(true);
    expect(deletesMore(preview, live)).toBe(true);
    expect(deletesMore(live, { ...live, days: 30 })).toBe(true);
    expect(deletesMore(live, { ...live, days: 180 })).toBe(false);
    expect(deletesMore(live, { ...live, enabled: false })).toBe(false);
    expect(deletesMore(off, preview)).toBe(false);
    expect(deletesMore(live, live)).toBe(false);
  });

  it('asks whenever the task is turned on, as a preview too, and never when it is already on or turned off', () => {
    const off = { enabled: false, dryRun: false, days: 365 };
    const preview = { enabled: true, dryRun: true, days: 90 };
    const live = { enabled: true, dryRun: false, days: 90 };
    expect(turnsOn(off, preview)).toBe(true);
    expect(turnsOn(off, live)).toBe(true);
    expect(turnsOn(preview, preview)).toBe(false);
    expect(turnsOn(live, off)).toBe(false);
    expect(needsConfirmation(off, preview)).toBe(true);
    expect(needsConfirmation(preview, live)).toBe(true);
    expect(needsConfirmation(live, { ...live, days: 30 })).toBe(true);
    expect(needsConfirmation(live, off)).toBe(false);
    expect(needsConfirmation(preview, { ...preview, days: 30 })).toBe(false);
  });
});
