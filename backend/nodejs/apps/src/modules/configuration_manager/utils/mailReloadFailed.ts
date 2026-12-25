import { unansweredKind } from '../../../libs/errors/backend-error';
import { withCause } from '../../../libs/errors/base.error';
import {
  GatewayTimeoutError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';

const SAVED =
  'The change is saved, but the mail service did not confirm that it reloaded the settings';

/**
 * The answer when the mail service can't be told to reload. The settings are already stored by then, so "please try
 * again" alone would mislead: a call with no answer is a 504 or 503 that says so. Anything else is left as it is.
 */
export const mailReloadFailed = (error: unknown): unknown => {
  const unanswered = unansweredKind(error);
  if (unanswered === null) return error;
  const Refusal =
    unanswered === 'timeout' ? GatewayTimeoutError : ServiceUnavailableError;
  return withCause(
    markClientSafe(
      new Refusal(`${SAVED}. Send the same change again to have it reloaded.`),
    ),
    error,
  );
};
