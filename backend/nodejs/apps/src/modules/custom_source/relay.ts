/**
 * Passes a push call to the connectors service. Unlike the connector proxy it
 * sends the body as it came, tries once (every call can safely be sent again by
 * the client, so a retry here would only spend the time limit), stops when the
 * client goes away, and passes the headers the push API answers with.
 */
import { Request, Response } from 'express';
import { injectRequestHeaders } from '../../libs/context/request-context';
import { handleBackendError } from '../../libs/errors/backend-error';
import { BaseError, withLogMessage } from '../../libs/errors/base.error';

const SENT_HEADERS = ['authorization', 'content-type', 'if-match'];
const ANSWERED_HEADERS = ['location', 'retry-after', 'etag'];

export interface RelayedCall {
  method: string;
  url: string;
  body: Buffer | undefined;
  /** Aborts when the client goes away. */
  clientGone: AbortSignal;
  timeoutMs: number;
}

const headersToSend = (req: Request): Record<string, string> => {
  const headers: Record<string, string> = {};
  for (const name of SENT_HEADERS) {
    const value = req.headers[name];
    if (typeof value === 'string') headers[name] = value;
  }
  return injectRequestHeaders(headers);
};

const parsed = (text: string): unknown => {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
};

/** This API's refusals already hold `details` and `fieldErrors`: they are answered as such, not one level deeper. */
const unnested = (error: Error): Error => {
  if (!(error instanceof BaseError)) return error;
  const relayed = error.metadata?.relayedDetails as
    Record<string, unknown> | undefined;
  if (error.metadata && relayed) {
    const { details, fieldErrors, ...others } = relayed;
    const all = { ...others, ...(details as object | undefined) };
    error.metadata.relayedDetails =
      Object.keys(all).length > 0 ? all : undefined;
    if (fieldErrors !== undefined) error.metadata.fieldErrors = fieldErrors;
  }
  return error;
};

/** Answers `res` with the service's success, or throws the error to answer with. */
export async function relay(
  req: Request,
  res: Response,
  call: RelayedCall,
): Promise<void> {
  const answer = await fetch(call.url, {
    method: call.method,
    headers: headersToSend(req),
    body: call.body,
    redirect: 'manual',
    signal: AbortSignal.any([
      call.clientGone,
      AbortSignal.timeout(call.timeoutMs),
    ]),
  });
  const content = Buffer.from(await answer.arrayBuffer());
  for (const name of ANSWERED_HEADERS) {
    // Where to go next, only of a success: a redirect would name the service's own address.
    if (name === 'location' && !answer.ok) continue;
    const value = answer.headers.get(name);
    if (value !== null) res.setHeader(name, value);
  }
  if (answer.ok) {
    res.statusCode = answer.status;
    const type = answer.headers.get('content-type');
    if (type !== null) res.setHeader('Content-Type', type);
    // Not `res.send`: it would add its own ETag and answer 304 by it.
    res.end(content);
    return;
  }
  const retryAfter = answer.headers.get('retry-after');
  // The service's words may name what was pushed: they go to the caller, not to the log.
  throw withLogMessage(
    unnested(
      handleBackendError(
        {
          // A redirect is not an answer of this API.
          statusCode: answer.status < 400 ? 502 : answer.status,
          data: parsed(content.toString('utf8')),
          headers: retryAfter === null ? {} : { 'retry-after': retryAfter },
        },
        'push to this source',
      ),
    ),
    'The custom source refused the push',
  );
}
