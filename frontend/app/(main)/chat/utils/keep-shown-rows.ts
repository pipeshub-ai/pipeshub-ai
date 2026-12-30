import type { ThreadMessageLike } from '@assistant-ui/react';

const isSame = (a: unknown, b: unknown): boolean => Object.is(a, b) || JSON.stringify(a) === JSON.stringify(b);

function isSameFields(a: object, b: object): boolean {
  const fields = Object.keys(b);
  return fields.length === Object.keys(a).length && fields.every((f) => f in a && isSame(a[f as keyof typeof a], b[f as keyof typeof b]));
}

/**
 * Puts every row of `next` that says the same as one of `shown` back as that one; the list stays the one given. A row is
 * drawn again when its object is a new one, and the thread's rows are built anew whenever an answer ends or an older
 * page comes in: a chat with a few hundred messages then redrew all of them, and stood still for half a second.
 */
export function keepShownRows(shown: readonly ThreadMessageLike[], next: ThreadMessageLike[]): ThreadMessageLike[] {
  if (shown === next || shown.length === 0) return next;
  const byId = new Map(shown.map((row) => [row.id, row]));
  next.forEach((row, i) => {
    const old = row.id === undefined ? undefined : byId.get(row.id);
    if (!old || old === row) return;
    const { metadata: was, ...oldRest } = old;
    const { metadata: now, ...rest } = row;
    const { custom: wasCustom = {}, ...wasOther } = was ?? {};
    const { custom: nowCustom = {}, ...nowOther } = now ?? {};
    if (isSameFields(oldRest, rest) && isSameFields(wasOther, nowOther) && isSameFields(wasCustom, nowCustom)) next[i] = old;
  });
  return next;
}
