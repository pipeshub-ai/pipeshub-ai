import type { Request } from 'express';

// Keyed by the request object a guard saw, so nothing a client sends can set or clear it.
const marks = new WeakSet<Request>();

/**
 * Keeps this turn on today's loop, whatever its body asks and however routing would decide: a build's own turn checks,
 * mounted in front of the agent harness, found the turn bound by rules only that loop holds (a chat other people read
 * or write in). Read by the chat turn routes before admission.
 */
export const keepTurnOnClassicLoop = (req: Request): void => {
  marks.add(req);
};

/** Whether a guard in front of the harness kept this turn on today's loop. */
export const turnKeptOnClassicLoop = (req: Request): boolean => marks.has(req);
