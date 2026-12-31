import { useCallback, useEffect, useRef } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import { clearDraft, loadDraftFields, saveDraft, takeDraft, type DraftQuote } from '../utils/composer-draft';

/** How long typing must pause before the draft is written to storage. */
export const DRAFT_SAVE_DEBOUNCE_MS = 400;

interface UseComposerDraftOptions {
  /** Storage key for the open conversation; null turns drafts off. */
  draftKey: string | null;
  /** Who is signed in. Text never moves from one user to another. */
  userId?: string | null;
  /** Identifies the thread; a new id with the same text means the reader changed thread. */
  slotId: string | null;
  message: string;
  setMessage: Dispatch<SetStateAction<string>>;
  quotedExcerpt?: string | null;
  setQuotedExcerpt?: Dispatch<SetStateAction<string | null>>;
  quotedExcerptTruncated?: boolean;
  setQuotedExcerptTruncated?: Dispatch<SetStateAction<boolean>>;
  /** Text is not the reader's own (edit or regenerate mode), so it is never saved. */
  paused?: boolean;
}

/** Whose box a text was sent from: its key follows a new chat to its real id. */
interface SentFrom {
  key: string | null;
  userId: string | null;
  /** Which send of this composer it was, counted from 1. */
  order: number;
}

/** A sent text that was put back before `since`: after the ones put back that were sent before it. */
interface PutBack {
  key: string | null;
  order: number;
  text: string;
}

interface ComposerDraftControls {
  /** The text in the box has just been sent: drop its draft and stop saving it. */
  markSent: () => SentFrom;
  /**
   * The send did not go through: keep `text` as the draft again. False when the box is not for it by now: it holds a
   * question being edited, or shows another conversation. The text (with its `quote`) is then the draft of the
   * conversation it was sent from, before what was typed there since; after an edit it is put back in the box.
   */
  unmarkSent: (text: string, from?: SentFrom, quote?: DraftQuote) => boolean;
  /** What the box holds with a refused `text` back in it: before `since`, after refused texts that were sent earlier. */
  withPutBack: (since: string, text: string, from?: SentFrom) => string;
}

/**
 * Keeps what the reader has typed in the composer per conversation: restored
 * on return, saved shortly after typing stops, and flushed when they leave.
 */
export function useComposerDraft({
  draftKey,
  userId = null,
  slotId,
  message,
  setMessage,
  quotedExcerpt = null,
  setQuotedExcerpt,
  quotedExcerptTruncated = false,
  setQuotedExcerptTruncated,
  paused = false,
}: UseComposerDraftOptions): ComposerDraftControls {
  const messageRef = useRef(message);
  const quoteRef = useRef(quotedExcerpt);
  const quoteTruncRef = useRef(quotedExcerptTruncated);
  const pausedRef = useRef(paused);
  // Declared first so every effect below sees this commit's values.
  useEffect(() => {
    messageRef.current = message;
    quoteRef.current = quotedExcerpt;
    quoteTruncRef.current = quotedExcerptTruncated;
    pausedRef.current = paused;
  });
  const persist = useCallback((key: string, text: string) => {
    saveDraft(key, text, { excerpt: quoteRef.current, truncated: quoteTruncRef.current });
  }, []);
  // The key the text currently in the box belongs to. It only moves in the
  // effect below, so a text change that lands in the same commit as a thread
  // switch can never be filed under the wrong conversation.
  const ownerKeyRef = useRef<string | null>(null);
  // Set from the moment a message is sent until the reader types again. The box
  // still holds the sent text for a while, and the reader may leave the page in
  // that window. A ref, not state, so its last save already sees it.
  const sentRef = useRef(false);
  const sentFromRef = useRef<SentFrom | null>(null);
  const sentCountRef = useRef(0);
  const putBackRef = useRef<PutBack[]>([]);
  // Text that came back while a question was being edited, for the box once the edit is over.
  // `since`: what was typed after it was sent; `draft`: both joined, as the stored draft has them when it could be stored.
  const heldRef = useRef<{ key: string; text: string; since: string; draft: string; quote?: DraftQuote } | null>(null);
  const canSave = useCallback(() => !pausedRef.current && !sentRef.current, []);
  const lastRef = useRef<{ key: string | null; slotId: string | null } | null>(null);
  // The last user seen, kept across a signed-out gap so A -> signed out -> B is
  // still a change of person.
  const knownUserRef = useRef<string | null>(null);

  useEffect(() => {
    const last = lastRef.current;
    lastRef.current = { key: draftKey, slotId };
    if (last && last.key === draftKey) return;

    const leavingKey = last?.key ?? null;
    // Two new chats with no thread yet (another agent's) are not one.
    const sameThread = last !== null && slotId !== null && last.slotId === slotId;
    const userChanged = Boolean(userId && knownUserRef.current && knownUserRef.current !== userId);
    if (userId) knownUserRef.current = userId;

    if (leavingKey && draftKey && sameThread && !userChanged) {
      // A new chat just got its real id: the text in the box moves with it.
      clearDraft(leavingKey);
      ownerKeyRef.current = draftKey;
      if (sentFromRef.current?.key === leavingKey) sentFromRef.current.key = draftKey;
      putBackRef.current = putBackRef.current.map((item) => (item.key === leavingKey ? { ...item, key: draftKey } : item));
      if (heldRef.current?.key === leavingKey) heldRef.current.key = draftKey;
      if (canSave()) persist(draftKey, messageRef.current);
      return;
    }

    if (leavingKey && canSave()) persist(leavingKey, messageRef.current);
    ownerKeyRef.current = draftKey;
    if (!draftKey) return;

    // Read now, not inside the state updater: a strict-mode remount flushes the
    // still-empty box in between, which would otherwise erase the draft first.
    const stored = takeDraft(draftKey);
    if (leavingKey || userChanged) {
      // Another conversation, or another person: show that draft, or nothing.
      setMessage(stored.text);
      setQuotedExcerpt?.(stored.quotedExcerpt);
      setQuotedExcerptTruncated?.(stored.quotedExcerptTruncated);
    } else {
      // First load, or the account became known: never overwrite text already there.
      setMessage((current) => (current === '' ? stored.text : current));
      setQuotedExcerpt?.((current) => current ?? stored.quotedExcerpt);
      setQuotedExcerptTruncated?.((current) => current || stored.quotedExcerptTruncated);
    }
  }, [draftKey, userId, slotId, setMessage, setQuotedExcerpt, setQuotedExcerptTruncated, canSave, persist]);

  useEffect(() => {
    if (message !== '' || quotedExcerpt) sentRef.current = false;
  }, [message, quotedExcerpt]);

  useEffect(() => {
    const held = heldRef.current;
    if (paused || !held) return;
    heldRef.current = null;
    // In another conversation by now: it is that one's stored draft.
    if (held.key !== ownerKeyRef.current) return;
    const stored = loadDraftFields(held.key);
    // Storage may have refused the draft (full, or a text too long to keep): the older one there has not got the text.
    const back = stored.text.includes(held.text) ? stored.text : held.draft;
    setMessage((current) => (!current || current === held.since ? back : `${held.text}\n${current}`));
    setQuotedExcerpt?.((current) => current ?? stored.quotedExcerpt ?? held.quote?.excerpt ?? null);
    setQuotedExcerptTruncated?.((current) => current || stored.quotedExcerptTruncated || Boolean(held.quote?.truncated));
  }, [paused, setMessage, setQuotedExcerpt, setQuotedExcerptTruncated]);

  useEffect(() => {
    const key = ownerKeyRef.current;
    if (!key || paused) return;
    const timer = setTimeout(() => {
      if (!sentRef.current) persist(key, message);
    }, DRAFT_SAVE_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // `draftKey` re-arms the timer when the owner changes, so a save queued
    // before a chat got its id cannot land under the new key.
  }, [message, quotedExcerpt, quotedExcerptTruncated, paused, draftKey, persist]);

  useEffect(() => {
    const flush = () => {
      const key = ownerKeyRef.current;
      if (key && canSave()) persist(key, messageRef.current);
    };
    window.addEventListener('pagehide', flush);
    return () => {
      window.removeEventListener('pagehide', flush);
      flush();
      // Gone: a text refused later joins that draft instead of taking its place.
      ownerKeyRef.current = null;
      lastRef.current = null;
    };
  }, [canSave, persist]);

  const markSent = useCallback(() => {
    sentRef.current = true;
    const key = ownerKeyRef.current;
    if (key) clearDraft(key);
    // What was put back in this box has gone with it.
    putBackRef.current = putBackRef.current.filter((item) => item.key !== key);
    sentCountRef.current += 1;
    sentFromRef.current = { key, userId: knownUserRef.current, order: sentCountRef.current };
    return sentFromRef.current;
  }, []);

  const withPutBack = useCallback((since: string, text: string, from?: SentFrom) => {
    const earlier = putBackRef.current
      .filter((item) => from && item.key === from.key && item.order < from.order)
      .map((item) => item.text)
      .join('\n');
    // Changed in the box since: there is no place after it any more, so the text goes first.
    const stands = earlier !== '' && (since === earlier || since.startsWith(`${earlier}\n`));
    return (stands ? [earlier, text, since.slice(earlier.length + 1)] : [text, since]).filter(Boolean).join('\n');
  }, []);

  const unmarkSent = useCallback((text: string, from?: SentFrom, quote?: DraftQuote) => {
    const key = ownerKeyRef.current;
    if (from) {
      putBackRef.current = [...putBackRef.current, { key: from.key, order: from.order, text }].sort((a, b) => a.order - b.order);
    }
    if (from?.key && (from.key !== key || pausedRef.current)) {
      // Never kept for one person once another is signed in.
      if (from.userId === knownUserRef.current) {
        const since = loadDraftFields(from.key);
        const held = heldRef.current?.key === from.key ? heldRef.current : null;
        const before = held && !since.text.includes(held.text) ? held.draft : since.text;
        const joined = withPutBack(before, text, from);
        saveDraft(from.key, joined, {
          excerpt: quote?.excerpt || since.quotedExcerpt,
          truncated: quote?.excerpt ? quote.truncated : since.quotedExcerptTruncated,
        });
        if (from.key === key) {
          heldRef.current = {
            key,
            text: held ? withPutBack(held.text, text, from) : text,
            since: held ? held.since : since.text,
            draft: joined,
            quote: quote?.excerpt ? quote : held?.quote,
          };
        }
      }
      return false;
    }
    sentRef.current = false;
    if (key && !pausedRef.current) persist(key, text);
    return !pausedRef.current;
  }, [persist, withPutBack]);

  return { markSent, unmarkSent, withPutBack };
}
