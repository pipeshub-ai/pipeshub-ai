// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
  keyTakesOver,
  syncEndingFor,
  upgradeGraceNotice,
  type UpgradeGraceNotice,
} from './license-notice';
import {
  licenseNow,
  licenseStatus,
  type LicenseStore,
} from './license.service';

/** Days before the upgrade grace ends at which the install's admins are mailed, once each. */
export const GRACE_REMINDER_DAYS = [14, 7, 3, 1] as const;

/** One key per reminder, `<prefix>/<days>`, holding `{ endsAt, sentAt }`; created once, by whichever replica gets there first. */
export const GRACE_REMINDERS_KEY = '/services/licence/graceReminders';

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * How a reminder send ended: `retry` may give the claim back, so a later check sends it; `indeterminate` may
 * already have been delivered.
 */
export type ReminderOutcome = 'sent' | 'retry' | 'failed' | 'indeterminate';

/**
 * What a mail send's result means for the reminder's claim. Only a failure that may pass (`transient`,
 * `unavailable`) can give the claim back for the next check. `indeterminate` (the SMTP deadline fired) may have
 * gone out, so it keeps the claim. `permanent` (refused login, rejected address, bad template) fails the same way
 * every time: retrying it every check could lock the SMTP account.
 */
export const reminderOutcome = (status: string): ReminderOutcome =>
  status === 'sent' || status === 'indeterminate'
    ? status
    : status === 'transient' || status === 'unavailable'
      ? 'retry'
      : 'failed';

export interface GraceReminderDeps {
  store: LicenseStore;
  /** Creates `key` with `value` only if it does not exist yet; false when it does. Atomic across replicas. */
  claim(key: string, value: unknown): Promise<boolean>;
  /** Removes a claim whose send failed in a way worth retrying. */
  release(key: string): Promise<void>;
  /** The install's organization and its admins' addresses; null when there is no organization yet. */
  admins(): Promise<{ orgId: string; emails: string[] } | null>;
  /** False when mail is not set up on this install. */
  mailConfigured(): Promise<boolean>;
  send(mail: {
    orgId: string;
    to: string[];
    daysLeft: number;
    endsAt: string;
    /** Which key there is: none, one dated ahead (`keyDate` its start) or one that ended (`keyDate` its end). */
    key: UpgradeGraceNotice['key'];
    keyDate: string | null;
    /** Whether the key dated ahead turns permission sync on; false with no such key. */
    keyIncludesSync: boolean;
    /** Set when the key in force runs out, not the upgrade grace: its type, and whether its end (`keyDate`) passed. */
    keyEnd?: { keyType: string; keyEnded: boolean };
  }): Promise<ReminderOutcome>;
  log: {
    info(message: string, meta?: Record<string, unknown>): void;
    warn(message: string, meta?: Record<string, unknown>): void;
  };
}

/**
 * The reminder's subject. A key dated ahead that turns permission sync on and is mailed about starts after the
 * grace (one starting in time takes over and is never mailed); one without it never lifts the limit.
 */
export function graceReminderSubject(
  key: UpgradeGraceNotice['key'],
  keyIncludesSync: boolean,
  daysLeft: number,
): string {
  const days = `${String(daysLeft)} ${daysLeft === 1 ? 'day' : 'days'}`;
  if (key === 'missing')
    return `The upgrade grace ends in ${days}: install a license key`;
  if (key === 'ended')
    return `The upgrade grace ends in ${days}: your license key has ended`;
  return keyIncludesSync
    ? `The upgrade grace ends in ${days}, before your license key starts`
    : `The upgrade grace ends in ${days}: your license key does not include copying access`;
}

/** What the mail calls the key: trial, development key or license key. */
export const keyEndKeyName = (keyType: string): string =>
  keyType === 'trial'
    ? 'trial'
    : keyType === 'development'
      ? 'development key'
      : 'license key';

/** The subject when the key in force runs out and permission sync stops with it. */
export function keyEndReminderSubject(
  keyType: string,
  keyEnded: boolean,
  daysLeft: number,
): string {
  const days = `${String(daysLeft)} ${daysLeft === 1 ? 'day' : 'days'}`;
  return `Permission sync stops in ${days}: your ${keyEndKeyName(keyType)} ${keyEnded ? 'has ended' : 'is ending'}`;
}

/** Whole days, rounded up, until the grace ends. */
export const graceDaysLeft = (endsAt: string, now: Date): number =>
  Math.ceil((Date.parse(endsAt) - now.getTime()) / DAY_MS);

/**
 * The reminder due now: the nearest threshold reached. A threshold passed while
 * the install was down is not sent late once a nearer one is due.
 */
export function dueReminder(daysLeft: number): number | null {
  const reached = GRACE_REMINDER_DAYS.filter((days) => daysLeft <= days);
  return reached.length > 0 ? Math.min(...reached) : null;
}

// Per process: says once per reminder that mail is not set up, not at every check.
const toldNoMail = new Set<string>();

/**
 * Mails the install's admins the reminder due now, while the upgrade grace runs
 * with no licence key in force, unless a key dated ahead takes over before it
 * ends (as the banner decides, `keyTakesOver`); or, outside that grace, while
 * the key in force runs out and permission sync stops with it (`syncEndingFor`). Each reminder is claimed in the
 * store before it is sent, so restarts and other replicas never send it again.
 * Each admin is mailed separately; the reminder counts as sent when one admin
 * got it, and when nobody did, a send that can be retried gives the claim back.
 * Returns the reminder sent, or null.
 */
export async function sendGraceReminder(
  deps: GraceReminderDeps,
  clock: Date = new Date(),
): Promise<number | null> {
  const now = await licenseNow(deps.store, clock);
  const view = await licenseStatus(deps.store, now);
  const grace = upgradeGraceNotice(view, now);
  if (grace !== null && keyTakesOver(view, grace)) return null;
  // Without the upgrade grace: the key in force running out, which stops permission sync the same way.
  const ending =
    grace === null ? await syncEndingFor(deps.store, view, now) : null;
  const target = grace
    ? {
        endsAt: grace.endsAt,
        claim: '',
        mail: {
          key: grace.key,
          keyDate: grace.keyDate,
          keyIncludesSync: grace.keyIncludesSync,
        },
      }
    : ending && {
        endsAt: ending.endsAt,
        // Per stop date: a later key can run out too, and needs its own reminders.
        claim: `keyEnd/${String(Date.parse(ending.endsAt))}/`,
        mail: {
          key: 'ended' as const,
          keyDate: ending.keyDate,
          keyIncludesSync: false,
          keyEnd: { keyType: ending.keyType, keyEnded: ending.keyEnded },
        },
      };
  if (!target) return null;
  const { endsAt } = target;
  const daysLeft = graceDaysLeft(endsAt, now);
  const days = dueReminder(daysLeft);
  if (days === null) return null;
  const key = `${GRACE_REMINDERS_KEY}/${target.claim}${String(days)}`;
  if ((await deps.store.read(key)) !== null) return null;

  if (!(await deps.mailConfigured())) {
    if (!toldNoMail.has(key)) {
      toldNoMail.add(key);
      deps.log.info(
        'Mail is not set up, so admins are not mailed the upgrade grace reminder',
        { days, endsAt },
      );
    }
    return null;
  }
  const admins = await deps.admins();
  if (admins === null || admins.emails.length === 0) return null;

  if (!(await deps.claim(key, { endsAt, sentAt: now.toISOString() }))) {
    return null;
  }
  // One mail per admin: an address the server refuses, or one the transport cannot take, does not stop the others.
  const outcomes: ReminderOutcome[] = [];
  let thrown: Error | undefined;
  for (const email of admins.emails) {
    try {
      outcomes.push(
        await deps.send({
          orgId: admins.orgId,
          to: [email],
          daysLeft,
          endsAt,
          ...target.mail,
        }),
      );
    } catch (error) {
      // Nothing went to this admin (e.g. the stored mail settings could not be read).
      outcomes.push('retry');
      thrown ??= error instanceof Error ? error : new Error(String(error));
    }
  }
  const failed = outcomes.filter((outcome) => outcome !== 'sent');
  // shortcut: one claim per reminder, so an admin whose send can be retried is not retried once another admin got it; claim per admin if that matters.
  if (failed.length < outcomes.length) {
    if (failed.length > 0) {
      deps.log.warn(
        'Could not mail the upgrade grace reminder to every admin',
        {
          days,
          sent: outcomes.length - failed.length,
          failed: failed.length,
        },
      );
    }
    return days;
  }
  // Nobody is known to have it: give the claim back when a send may pass next time, unless one may have gone out.
  const outcome = failed.includes('indeterminate')
    ? 'indeterminate'
    : failed.includes('retry')
      ? 'retry'
      : 'failed';
  if (outcome === 'retry') await deps.release(key);
  if (thrown !== undefined) throw thrown;
  deps.log.warn('Could not mail the upgrade grace reminder', {
    days,
    outcome,
  });
  return null;
}

/** Tests: forget which missing-mail notes this process has logged. */
export const resetGraceReminderLog = (): void => {
  toldNoMail.clear();
};
