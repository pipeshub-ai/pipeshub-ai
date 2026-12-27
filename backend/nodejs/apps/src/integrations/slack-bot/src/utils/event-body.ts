import type { IncomingMessage } from 'node:http';
import type { Response } from 'express';

/**
 * The signature covers the whole body, so the body is held in memory before the sender is known. This bounds what an
 * unsigned request can make the process hold; Slack's own deliveries are far smaller.
 */
export const MAX_SLACK_EVENT_BODY_BYTES = 1024 * 1024;

export function declaresOversizedSlackEvent(req: IncomingMessage): boolean {
  return Number(req.headers['content-length']) > MAX_SLACK_EVENT_BODY_BYTES;
}

/** The raw body, or null as soon as it is known to be over the limit. What was read until then is dropped. */
export async function readSlackEventBody(
  req: IncomingMessage,
): Promise<Buffer | null> {
  if (declaresOversizedSlackEvent(req)) {
    return null;
  }

  return new Promise<Buffer | null>((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    const onData = (chunk: string | Buffer): void => {
      const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      size += bytes.length;
      if (size > MAX_SLACK_EVENT_BODY_BYTES) {
        req.off('data', onData);
        chunks.length = 0;
        resolve(null);
        return;
      }
      chunks.push(bytes);
    };
    req.on('data', onData);
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

/** Answers 413 and closes the connection, so the rest of the body is never read. */
export function refuseOversizedSlackEvent(
  req: IncomingMessage,
  res: Response,
): void {
  res.once('finish', () => req.destroy());
  res
    .status(413)
    .set('Connection', 'close')
    .json({ error: 'Slack event body is too large' });
}
