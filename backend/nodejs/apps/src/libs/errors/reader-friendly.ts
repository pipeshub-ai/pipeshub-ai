import { HttpError, InternalServerError } from './http.errors';

/**
 * Whether a 5xx message may be repeated to the person who made the request.
 *
 * The rule is an allowlist, not a filter: a service's own words are kept only
 * when we know a person wrote them, because guessing from shape lets anything
 * unlisted through — `connector-service connection refused at 10.0.0.4` reads
 * like a sentence and still describes our topology. Everything else is replaced
 * with a plain line and logged.
 *
 * Two ways to be on the list:
 *
 * - we built the error ourselves and marked it as we created it;
 * - a message from another service matches one we know was written for a
 *   reader, named below.
 */

/**
 * Errors whose message this codebase wrote for the person who made the request.
 * A set rather than a flag on the error: nothing arriving from another service
 * can put itself in here, and it keeps the marker out of the metadata we echo
 * back in development.
 */
const clientSafeErrors = new WeakSet<Error>();

/** Records that we wrote this error's message for the reader. */
export const markClientSafe = <T extends Error>(error: T): T => {
  clientSafeErrors.add(error);
  return error;
};

/** True when we built this error and wrote its message for the reader. */
export const isClientSafeError = (error: Error): boolean =>
  clientSafeErrors.has(error);

/**
 * Messages another PipesHub service sends that were written for a reader.
 * Each entry names where it comes from, so a wording change there shows up as
 * a failing test here rather than as a mystery.
 */
const READER_WRITTEN_MESSAGES: ReadonlySet<string> = new Set([
  // backend/python/app/api/routes/mcp_servers.py — the MCP routes' fixed 502
  // sentences, which the MCP proxy passes on with the 502.
  'Dynamic client registration with the OAuth provider failed. Ask an administrator to configure a static OAuth app instead.',
  'Failed to refresh the OAuth token. Please try again or reconnect this MCP server.',
  "We couldn't load this MCP server's tools. Please try again; if it keeps failing, contact your admin.",
  "The server's sign-in address is not a web address, so it can't be opened.",
  "The server's sign-in provider doesn't support PKCE with S256, which PipesHub requires, so it can't be used.",
  // backend/python/app/api/middlewares/auth.py — the 503 when Node can't be
  // reached to check an access token.
  "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (PERMISSION_CHECK_UNAVAILABLE_MESSAGE) — the 503 when search cannot read
  // which documents the user may see, and shows none.
  "We couldn't check which documents you have access to just now, so no results are shown. Please try again in a minute.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (SEARCH_INDEX_TIMEOUT_MESSAGE, SEARCH_INDEX_UNREACHABLE_MESSAGE) — the 503
  // when the vector store timed out or could not be reached, after a retry.
  'The search index took too long to respond, so no results are shown. Please try again in a minute.',
  "We couldn't reach the search index just now, so no results are shown. Please try again in a minute.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_OUT_OF_CREDIT_MESSAGE) — the 503 when the embedding provider
  // refuses a search query because its account has no credit left.
  "Search can't run because the embedding model's provider account is out of credit. An admin can add credit with the provider, or choose another embedding model in Workspace > AI Models.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_RATE_LIMITED_MESSAGE) — the 503 when the embedding provider
  // keeps rate limiting a search query.
  "Search is busy right now because the embedding model's provider is limiting requests, so no results are shown. Please try again in a minute.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_REFUSED_MESSAGE) — the 503 when the embedding provider refuses
  // a search query (a rejected key, an unknown model, input it does not take).
  "Search can't run because the embedding model's provider refused the request. If your search is very long, try a shorter one; otherwise, an admin can check the embedding model in Workspace > AI Models.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_UNAVAILABLE_MESSAGE) — the 503 when nothing is sent to the
  // embedding provider for now.
  "Search can't run because the embedding model's provider is not available right now, so no results are shown. Please try again later.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_TIMED_OUT_MESSAGE) — the 503 when the embedding model does not
  // answer a search query in time.
  'The embedding model took too long to respond, so no results are shown. Please try again in a minute.',
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDING_DOWN_MESSAGE) — the 503 when the embedding model cannot
  // serve a search query (a 5xx or no connection).
  "Search can't run because the embedding model isn't available right now. Try again in a minute; if it keeps failing, an admin can check the embedding model in Workspace > AI Models.",
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (EMBEDDER_LABEL_MISSING_MESSAGE) — the 503 when the search index's
  // manifest entry names no embedding model and search is refused until an
  // admin restores it (or switches back, or reindexes).
  'Search is paused because the search index is missing its embedding-model label. An admin can restore it; if the index was built with another embedding model, switch back to that model or reindex.',
  // backend/python/app/modules/retrieval/retrieval_service.py
  // (SEARCH_STORAGE_OUTAGE_MESSAGE) — the 503 when storage could not read any
  // of a search's matches.
  "The matching documents couldn't be read from storage just now, so no results are shown. Please try again in a minute.",
  // backend/python/app/api/routes/search.py (SEARCH_TIMED_OUT_MESSAGE) — the
  // 503 when a search runs past SEARCH_DEADLINE_SECONDS and is stopped.
  'This search took too long, so it was stopped and no results are shown. Try again, or narrow it with filters or a shorter date range.',
  // backend/python/app/api/middlewares/turn_gate.py (BUSY) — the 503 when a
  // question waited too long for its turn.
  'PipesHub is answering a lot of questions right now. Please try again in a minute.',
  // backend/python/app/utils/user_messages.py (DATABASE_UNREACHABLE) — the 503
  // when a route cannot read the calling user's record.
  "We couldn't reach PipesHub's database just now. Please try again in a few seconds.",
  // backend/python/app/api/routes/chatbot.py (_begin_upload_marker) — the 503
  // when a chat upload cannot record that it started: action_failed("upload these files").
  "We couldn't upload these files. Please try again; if it keeps failing, contact your admin.",
  // backend/python/app/connectors/api/router.py (reindex_single_record) — the
  // 503 when the queue refuses the request: action_failed("start reindexing this file").
  "We couldn't start reindexing this file. Please try again; if it keeps failing, contact your admin.",
  // backend/python/app/connectors/core/registry/connector_registry.py
  // (_CAP_CHECK_FAILED) — the 503 when a personal connector is not added
  // because the per-source limit could not be checked.
  "We couldn't check the limit on personal connectors just now, so this one was not added. Please try again in a moment.",
  // backend/python/app/connectors/api/router.py (CONNECTOR_BUSY) — the 503 when
  // another write held a connector for as long as its delete may wait.
  'This connector is busy right now, so it was not removed. Please try again in a moment.',
  // backend/python/app/connectors/api/router.py (CONNECTOR_LEFT_MARKED) — the
  // 503 when a delete was not started but its DELETING mark is still there.
  'This connector was not removed. It can show as being removed for up to 35 minutes; after that, please try again.',
  // backend/nodejs/apps/src/modules/mail/types/mail-event.types.ts
  // (SMTP_PROBLEM_MESSAGES) — the 502 from the mail route when the SMTP server
  // rejected the sign-in, could not be reached or offers no encryption.
  "The email wasn't sent because the mail (SMTP) server rejected the username or password. An admin can update them in Workspace settings > Mail.",
  "The email wasn't sent because PipesHub couldn't reach the mail (SMTP) server. An admin can check the host and port in Workspace settings > Mail.",
  "The email wasn't sent because the mail (SMTP) server doesn't offer an encrypted connection. An admin can change the port, or allow an unencrypted connection, in Workspace settings > Mail.",
]);

/**
 * Messages written for a reader that name the file they are about. Only the
 * file name varies, and it is the one the reader uploaded, so it tells them
 * nothing about PipesHub's machines. The Python sentences are f-strings, so
 * backend/python/tests/unit/services/chat_attachments/test_reader_written_tails.py
 * builds each one and fails when its tail and this list differ.
 */
const READER_WRITTEN_FILE_MESSAGES: readonly string[] = [
  // backend/python/app/services/chat_attachments/presentations.py (busy,
  // unavailable) — the 503 when a chat upload's deck cannot be read now.
  "wasn't attached because other presentations are being read right now. Try again in a minute.",
  "wasn't attached because presentations can't be read on this server right now. Try again later, or attach it as a PDF.",
  // backend/python/app/services/chat_attachments/documents.py (_busy,
  // _unavailable) — the same for a Word document.
  "wasn't attached because other documents are being read right now. Try again in a minute.",
  "wasn't attached because documents can't be read on this server right now. Try again later, or attach it as a PDF.",
];

// A file name as the upload sent it: one line, and not so long that the sentence is mostly name.
const MAX_FILE_NAME_LENGTH = 512;

const normalise = (text: string): string => text.trim().replace(/\s+/g, ' ');

const isReaderWrittenAboutFile = (text: string): boolean =>
  READER_WRITTEN_FILE_MESSAGES.some((tail) => {
    const name = text.slice(0, -tail.length - 1);
    return (
      text.endsWith(` ${tail}`) &&
      name.length > 0 &&
      name.length <= MAX_FILE_NAME_LENGTH
    );
  });

/**
 * True when this exact message is one a person wrote. An unknown message is
 * not client-safe, however readable it looks.
 */
export const isReaderWritten = (text: string | undefined): boolean => {
  if (typeof text !== 'string') return false;
  const normalised = normalise(text);
  return (
    READER_WRITTEN_MESSAGES.has(normalised) ||
    isReaderWrittenAboutFile(normalised)
  );
};

/**
 * What a reader is told when something failed on PipesHub's side. The failure's
 * own words describe the machine that broke, so they go to the log and this
 * goes to the person. ``operation`` finishes "tried to ..." — "create the
 * organisation", "send the sign-in code" — or "was ..." when it says what was
 * going on ("Getting records").
 */
export const serverFailureMessage = (operation: string): string => {
  const what = /^[A-Z][a-z]/.test(operation)
    ? operation.charAt(0).toLowerCase() + operation.slice(1)
    : operation;
  const doing = /^[a-z]+ing\b/.test(what) ? `was ${what}` : `tried to ${what}`;
  return `Something went wrong while PipesHub ${doing}. Please try again in a moment; if it keeps happening, ask your admin to check the services page.`;
};

/**
 * Keeps the wording of an error this code raised on purpose.
 *
 * A guard clause inside a `try` — "this list is empty", "that name is taken" —
 * is caught by the same `catch` that handles a database going away, and would
 * otherwise be flattened into the generic sentence. The status stays 500
 * because these are internal calls whose callers were built around that.
 */
export const keepDeliberateWording = (error: HttpError): InternalServerError =>
  markClientSafe(new InternalServerError(error.message));
