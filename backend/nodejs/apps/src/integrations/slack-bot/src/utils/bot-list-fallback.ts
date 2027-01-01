/** Slack gives a delivery 3 seconds, so a request with a list to fall back on waits less than that for a new one. */
export const BOT_LIST_REFRESH_WAIT_MS = 2000;

/** A removed bot, or a replaced signing secret, stays accepted at most this long while refreshes are slow or fail. */
export const BOT_LIST_MAX_STALE_MS = 10 * 60 * 1000;

/** An empty list has nothing to fall back on: "no bot is configured" must come from an answer, not an outage. */
export function canServeLastGoodBots(
  bots: readonly unknown[],
  loadedAt: number,
): boolean {
  return bots.length > 0 && Date.now() - loadedAt < BOT_LIST_MAX_STALE_MS;
}

/**
 * The refreshed list, or the last good one when the refresh fails or is slow. A slow refresh goes on and fills the
 * cache when it ends. A last good list that grows too old during the wait is not served: the refresh then decides.
 * The caller logs a failed refresh.
 */
export async function refreshedOrLastGood<T extends readonly unknown[]>(
  refresh: Promise<T>,
  lastGood: T,
  loadedAt: number,
): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  const waitedLongEnough = new Promise<T>((resolve) => {
    timer = setTimeout(
      () => resolve(canServeLastGoodBots(lastGood, loadedAt) ? lastGood : refresh),
      BOT_LIST_REFRESH_WAIT_MS,
    );
  });
  try {
    return await Promise.race([refresh, waitedLongEnough]);
  } catch (error) {
    if (canServeLastGoodBots(lastGood, loadedAt)) {
      return lastGood;
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

/** No bot list could be had, so the signature was never checked. */
export class SlackBotListUnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SlackBotListUnavailableError';
  }
}

/** Keeps only the message: an axios failure carries the request's Authorization header. */
export async function requireBotList<T>(load: Promise<T>): Promise<T> {
  try {
    return await load;
  } catch (error) {
    throw new SlackBotListUnavailableError(
      error instanceof Error ? error.message : String(error),
    );
  }
}
