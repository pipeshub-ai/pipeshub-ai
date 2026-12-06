/**
 * The answer-share writes of the conversation repository on PostgreSQL, the twin of `./mongo.ts`. Each locks the answer
 * row, checks on it what must still hold (the answer's version, the share it was read with and the people it keeps from
 * it, the asks the same person already made), and writes it back while it is still at that version (`label_ver`): a
 * compare-and-set, so concurrent asks never overwrite each other or the asker's own share, dismiss or stop. A write that
 * changes something takes a fresh change stamp from the chat's `rev` in the same unit, after the row's lock, in the
 * order the row writer takes them.
 */
import type { Tx as PgKernelTx } from '../../../db';
import { oidOf } from '../../pg-util';
import type {
  AnswerConsentChange,
  AnswerConsentDto,
  AnswerConsentEntryDto,
  AnswerRowRef,
  ClosedShareRequestState,
  EndedAnswerShare,
  NewAnswerShare,
  ShareRequestDto,
} from '../types';

type Obj = Record<string, unknown>;

interface Locked {
  label_ver: string | null;
  consent: unknown;
  consent_to: unknown;
  share_requests: unknown;
  label_history: unknown;
}

interface OpenAsks {
  ver: string;
  by?: readonly string[];
  notSince?: string | null;
}

const isObj = (v: unknown): v is Obj =>
  v !== null && typeof v === 'object' && !Array.isArray(v);
const listOf = (v: unknown): Obj[] =>
  Array.isArray(v) ? (v as unknown[]).filter(isObj) : [];

/**
 * Every row write of a chat locks the chat before its rows, the order an append takes (it allocates under the chat's
 * lock): two writes then never wait on each other in opposite orders. The lock is the one the stamp's update takes, so it
 * leaves the chat's key to readers (a closure's foreign key check does not wait on it). False when the chat is not there.
 */
export async function lockChatForRowWrite(
  k: PgKernelTx,
  sessionId: string,
): Promise<boolean> {
  const { rowCount } = await k.query(
    '/* pipeshub:conversation.lock_chat_rows */ SELECT 1 FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2::text FOR NO KEY UPDATE',
    [k.orgId, sessionId],
  );
  return (rowCount ?? 0) > 0;
}

/** The answer row, of its chat and org, live, and an answer or a failed answer; locked until the unit ends. */
async function lockAnswer(
  k: PgKernelTx,
  row: AnswerRowRef,
): Promise<Locked | null> {
  const sid = oidOf(row.sessionId);
  const mid = oidOf(row.messageId);
  if (!sid || !mid) return null;
  // The chat first, then the answer, as every row write of a chat takes them.
  if (!(await lockChatForRowWrite(k, sid))) return null;
  const { rows } = await k.query<Locked>(
    `/* pipeshub:conversation.answer_share_lock */ SELECT m.label_ver, m.consent, m.consent_to, m.share_requests, m.label_history
      FROM conversation.chat_messages m
      WHERE m.org_id = $1 AND m.session_id = $2::text AND m.id = $3::text AND m.message_type IN ('bot_response', 'error')
        AND m.removed_at IS NULL
      FOR UPDATE`,
    [k.orgId, sid, mid],
  );
  return rows[0] ?? null;
}

/**
 * Writes the fields given back to the locked row, still at version `labelVer`, with a fresh change stamp. Each field
 * left out keeps its value; `consent: null` ends the share. A quiet write takes no stamp and keeps the row's own, and
 * its time of change too.
 */
async function writeAnswer(
  k: PgKernelTx,
  row: AnswerRowRef,
  labelVer: string | null,
  set: {
    consent?: unknown;
    consentTo?: unknown[];
    shareRequests?: unknown[];
    labelHistory?: unknown[];
  },
  quiet = false,
): Promise<boolean> {
  const stamp = quiet
    ? null
    : await k.query<{ rev: number }>(
        '/* pipeshub:conversation.answer_share_stamp */ UPDATE conversation.chat_sessions SET rev = rev + 1 WHERE org_id = $1 AND id = $2::text RETURNING rev',
        [k.orgId, row.sessionId],
      );
  const rev = stamp ? stamp.rows[0]?.rev : null;
  if (rev === undefined) return false;
  const json = (v: unknown): string | null =>
    v === undefined ? null : JSON.stringify(v);
  const { rowCount } = await k.query(
    `/* pipeshub:conversation.answer_share_write */ UPDATE conversation.chat_messages m SET
        consent = CASE WHEN $5::boolean THEN $6::jsonb ELSE m.consent END,
        consent_to = COALESCE($7::jsonb, m.consent_to),
        share_requests = COALESCE($8::jsonb, m.share_requests),
        label_history = COALESCE($9::jsonb, m.label_history),
        change_rev = COALESCE($10, m.change_rev), updated_at = COALESCE($11, m.updated_at)
      WHERE m.org_id = $1 AND m.session_id = $2::text AND m.id = $3::text AND m.label_ver IS NOT DISTINCT FROM $4::text`,
    [
      k.orgId,
      row.sessionId,
      row.messageId,
      labelVer,
      'consent' in set,
      set.consent == null ? null : JSON.stringify(set.consent),
      json(set.consentTo),
      json(set.shareRequests),
      json(set.labelHistory),
      rev,
      quiet ? null : new Date(),
    ],
  );
  return (rowCount ?? 0) > 0;
}

const timeOf = (v: unknown): number =>
  v instanceof Date || typeof v === 'string' ? new Date(v).getTime() : NaN;

/** The share exactly as it was read: none, or the same asker, time, version and scope. */
const shareIs = (
  stored: unknown,
  expected: AnswerConsentDto | null,
): boolean =>
  expected === null
    ? stored == null
    : isObj(stored) &&
      String(stored.by) === expected.by &&
      timeOf(stored.at) === timeOf(expected.at) &&
      stored.ver === expected.ver &&
      stored.scope === expected.scope;

const atVersion = (locked: Locked, labelVer: string | undefined): boolean =>
  locked.label_ver === (labelVer ?? null);

const isOpenAsk = (r: Obj, asks: OpenAsks): boolean =>
  r.state === 'open' &&
  r.ver === asks.ver &&
  (!asks.by || asks.by.includes(String(r.by))) &&
  (asks.notSince === undefined ||
    (r.memberSince !== undefined &&
      (asks.notSince === null || r.memberSince !== asks.notSince)));

/** Closes the asks `asks` names as `state`: the requests as they then are, and whose asks they were. */
const closing = (
  stored: unknown,
  asks: OpenAsks,
  state: string,
): { requests: Obj[]; askers: string[] } => {
  const askers: string[] = [];
  const requests = listOf(stored).map((r) => {
    if (!isOpenAsk(r, asks)) return r;
    askers.push(String(r.by));
    return { ...r, state };
  });
  return { requests, askers };
};

const consentDtoOf = (c: Obj): AnswerConsentDto => ({
  by: String(c.by),
  at: new Date(c.at as string),
  ver: c.ver as string,
  scope: c.scope as AnswerConsentDto['scope'],
  ...(c.how !== undefined && { how: c.how as AnswerConsentDto['how'] }),
  ...(Array.isArray(c.agents) && { agents: [...(c.agents as string[])] }),
  ...(Array.isArray(c.on) && {
    on: listOf(c.on).map((e) => ({ row: String(e.row), ver: String(e.ver) })),
  }),
});

const entryDtoOf = (e: Obj): AnswerConsentEntryDto => ({
  userId: String(e.userId),
  memberSince: e.memberSince as string,
});

export async function addShareRequest(
  k: PgKernelTx,
  row: AnswerRowRef,
  labelVer: string | undefined,
  request: ShareRequestDto,
  share: AnswerConsentDto | null,
): Promise<boolean> {
  const locked = await lockAnswer(k, row);
  if (!locked || !atVersion(locked, labelVer)) return false;
  const requests = listOf(locked.share_requests);
  const theirs = requests.filter(
    (r) => String(r.by) === request.by && r.ver === request.ver,
  );
  // One waiting ask per person per version: no ask of theirs open, and either none at all, or the share the caller found
  // (none, or one that no longer covers them) unchanged since. A dismissed, answered or void ask leaves them free again.
  if (theirs.some((r) => r.state === 'open')) return false;
  if (theirs.length > 0 && !shareIs(locked.consent, share)) return false;
  return writeAnswer(k, row, locked.label_ver, {
    shareRequests: [...requests, request],
  });
}

export async function closeShareRequests(
  k: PgKernelTx,
  row: AnswerRowRef,
  asks: OpenAsks & { state: ClosedShareRequestState; quiet?: boolean },
): Promise<string[]> {
  const locked = await lockAnswer(k, row);
  if (!locked) return [];
  const { requests, askers } = closing(locked.share_requests, asks, asks.state);
  if (askers.length === 0) return [];
  // A quiet close takes no change stamp, as on the document store: nobody's feed or socket hears of it.
  return (await writeAnswer(
    k,
    row,
    locked.label_ver,
    { shareRequests: requests },
    asks.quiet === true,
  ))
    ? askers
    : [];
}

export async function setAnswerConsent(
  k: PgKernelTx,
  row: AnswerRowRef,
  share: NewAnswerShare,
): Promise<string[] | null> {
  const { consent, consentTo, labelVer, expected } = share;
  const locked = await lockAnswer(k, row);
  if (
    !locked ||
    !atVersion(locked, labelVer) ||
    !shareIs(locked.consent, expected)
  ) {
    return null;
  }
  // The people it names beside those it adds come from the share it read. A stop for one of them changes no field of
  // that share, so each must still be named: else this write would name again someone just stopped.
  const adds = share.covers === 'everyone' ? undefined : share.covers;
  const kept =
    consentTo && adds ? consentTo.filter((e) => !adds.includes(e.userId)) : [];
  const named = listOf(locked.consent_to);
  if (
    !kept.every((e) =>
      named.some(
        (n) => String(n.userId) === e.userId && n.memberSince === e.memberSince,
      ),
    )
  ) {
    return null;
  }
  const { requests, askers } = closing(
    locked.share_requests,
    { ver: consent.ver, ...(adds && { by: adds }) },
    'shared',
  );
  const written = await writeAnswer(k, row, locked.label_ver, {
    consent,
    // A share with everyone covers everyone: whom an earlier share named goes.
    consentTo: consentTo ?? [],
    shareRequests: requests,
  });
  return written ? askers : null;
}

export async function changeAnswerConsent(
  k: PgKernelTx,
  row: AnswerRowRef,
  change: AnswerConsentChange,
): Promise<boolean> {
  const { expected, people } = change;
  const locked = await lockAnswer(k, row);
  if (
    !locked ||
    !atVersion(locked, change.labelVer) ||
    !shareIs(locked.consent, expected) ||
    !isObj(locked.consent)
  ) {
    return false;
  }
  const current = locked.consent;
  const except = Array.isArray(current.except)
    ? (current.except as unknown[]).map(String)
    : undefined;
  if (change.stop && expected.scope === 'people') {
    return writeAnswer(k, row, locked.label_ver, {
      consentTo: listOf(locked.consent_to).filter(
        (e) => !people.includes(String(e.userId)),
      ),
    });
  }
  const next = change.stop
    ? [...(except ?? []), ...people.filter((p) => !except?.includes(p))]
    : except?.filter((p) => !people.includes(p));
  return writeAnswer(k, row, locked.label_ver, {
    consent: next === undefined ? current : { ...current, except: next },
  });
}

export async function clearAnswerConsent(
  k: PgKernelTx,
  row: AnswerRowRef,
  onlyBy: string | undefined,
): Promise<EndedAnswerShare | null> {
  const locked = await lockAnswer(k, row);
  const consent = locked?.consent;
  if (
    !locked ||
    !isObj(consent) ||
    (onlyBy !== undefined && String(consent.by) !== onlyBy)
  ) {
    return null;
  }
  if (
    !(await writeAnswer(k, row, locked.label_ver, {
      consent: null,
      consentTo: [],
    }))
  ) {
    return null;
  }
  return {
    consent: consentDtoOf(consent),
    consentTo: listOf(locked.consent_to).map(entryDtoOf),
  };
}

export async function clearArchivedConsents(
  k: PgKernelTx,
  row: AnswerRowRef,
  only: { by?: string; ver?: string } = {},
): Promise<AnswerConsentDto[]> {
  const locked = await lockAnswer(k, row);
  if (!locked || !Array.isArray(locked.label_history)) return [];
  const ended: AnswerConsentDto[] = [];
  const history = (locked.label_history as unknown[]).map((entry) => {
    if (
      !isObj(entry) ||
      !isObj(entry.consent) ||
      (only.by !== undefined && String(entry.consent.by) !== only.by) ||
      (only.ver !== undefined && entry.ver !== only.ver)
    ) {
      return entry;
    }
    ended.push(consentDtoOf(entry.consent));
    const { consent: _c, consentTo: _t, ...rest } = entry;
    return rest;
  });
  // Nothing archived is shared, as on every answer never shared at an earlier version: no stamp is taken for nothing.
  if (ended.length === 0) return [];
  return (await writeAnswer(k, row, locked.label_ver, {
    labelHistory: history,
  }))
    ? ended
    : [];
}
