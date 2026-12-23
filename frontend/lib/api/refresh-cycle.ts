import {
  nextRetryDelayMs,
  REFRESH_ATTEMPT_TIMEOUT_MS,
  REFRESH_COOLDOWN_MS,
  REFRESH_LAST_ASK_MS,
  REFRESH_MAX_TOTAL_WAIT_MS,
  REFRESH_RETRY_AFTER_CAP_MS,
  REFRESH_UNANSWERED_COOLDOWN_MS,
  setCooldown,
} from './refresh-retry';

/** An attempt that got no verdict. `sentAt`: when it left, set only when the server may have acted on it. */
export interface NoVerdict {
  retryAfterMs?: number;
  sentAt?: number;
}

/**
 * One cycle of asking for an access token: how long to wait before the next attempt, or null when the cycle ends.
 *
 * Backoff and `Retry-After` decide the wait, for `REFRESH_MAX_TOTAL_WAIT_MS`. One rule goes before both. The server
 * replaces the refresh token on every yes, and takes the replaced one for a minute only (ADR-WEB-02 D9). A yes whose
 * answer was lost looks like any other failure here, and the next attempt after that minute ends the session. So once
 * an attempt may have reached the server, one more is always sent `REFRESH_LAST_ASK_MS` after it, earlier than a
 * longer `Retry-After` asks for, and the pause before the next cycle is short.
 */
export function createRefreshCycle(): { nextWaitMs(answer: NoVerdict): number | null } {
  const startedAt = Date.now();
  let attempt = 0;
  let unansweredSince: number | null = null;
  let lastAskPlanned = false;

  return {
    nextWaitMs(answer) {
      const now = Date.now();
      unansweredSince ??= answer.sentAt ?? null;
      const wait = nextRetryDelayMs(attempt, answer.retryAfterMs);
      attempt += 1;

      if (unansweredSince !== null && !lastAskPlanned) {
        const lastAskAt = unansweredSince + REFRESH_LAST_ASK_MS;
        // An attempt that would still be out at that moment gives way to the one sent then.
        if (now + wait <= lastAskAt - REFRESH_ATTEMPT_TIMEOUT_MS) return wait;
        lastAskPlanned = true;
        if (now < lastAskAt) return lastAskAt - now;
      }

      if (now - startedAt + wait <= REFRESH_MAX_TOTAL_WAIT_MS) return wait;
      setCooldown(
        unansweredSince === null
          ? REFRESH_COOLDOWN_MS
          : Math.max(REFRESH_UNANSWERED_COOLDOWN_MS, Math.min(answer.retryAfterMs ?? 0, REFRESH_RETRY_AFTER_CAP_MS)),
      );
      return null;
    },
  };
}
