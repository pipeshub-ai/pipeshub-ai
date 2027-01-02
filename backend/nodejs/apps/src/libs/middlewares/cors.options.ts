import type { CorsOptions } from 'cors';
import { HttpMethod } from '../enums/http-methods.enum';

/**
 * The app's CORS rule; `ALLOWED_ORIGINS` is read when the app is built. `extraExposedHeaders` are response headers
 * an edition's routes add for the web app to read.
 */
export const corsOptions = (
  env: Readonly<Record<string, string | undefined>> = process.env,
  extraExposedHeaders: readonly string[] = [],
): CorsOptions => ({
  origin: env.ALLOWED_ORIGINS?.split(',') || ['http://localhost:3001'],
  credentials: true,
  exposedHeaders: [
    'x-session-token',
    'x-request-id',
    'content-disposition',
    'etag',
    // Record previews read ranges of a record's stream.
    'accept-ranges',
    'content-range',
    'content-length',
    // A list of people says that not every source was read for it (`SOURCES_LEFT_OUT_HEADER`).
    'x-pipeshub-sources-left-out',
    ...extraExposedHeaders,
  ],
  methods: [
    HttpMethod.DELETE,
    HttpMethod.GET,
    HttpMethod.OPTIONS,
    HttpMethod.PATCH,
    HttpMethod.POST,
    HttpMethod.PUT,
  ],
  allowedHeaders: [
    'Content-Type',
    'Authorization',
    'x-session-token',
    'x-request-id',
    // Sent by the SDKs to say which client is calling; a browser may
    // only add them cross-origin when they are listed here.
    'x-pipeshub-client',
    'x-pipeshub-channel',
    'client-name',
    'x-record-content-open',
    'range',
    'if-range',
    // Revisions of control-plane documents (CPD-11): editors send what they read.
    'if-match',
    'if-none-match',
    'idempotency-key',
    // WP-100: the revision of the durable stream's frames the web app reads.
    'x-pipeshub-frames',
    // ADR-WEB-02: the web app asks for its refresh token as a cookie.
    'x-pipeshub-session',
    // ADR-WEB-02: which organisation's session a refresh or sign-out is for.
    'x-pipeshub-session-org',
  ],
});
