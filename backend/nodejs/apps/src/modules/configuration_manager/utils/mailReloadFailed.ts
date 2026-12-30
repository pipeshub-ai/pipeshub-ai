import { unansweredKind } from '../../../libs/errors/backend-error';
import { withCause } from '../../../libs/errors/base.error';
import {
  GatewayTimeoutError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';

const SAVED =
  'The change is saved, but the mail service did not confirm that it reloaded the settings';
// No resend is asked for: someone else may have saved since, and it would be written over.
const NEXT = 'Check the current settings before changing them again.';

/**
 * The answer when the mail service can't be told to reload. The settings are already stored by then, so "please try
 * again" alone would mislead: whatever went wrong is a 504 (no answer in time) or 503 that says so.
 */
export const mailReloadFailed = (error: unknown): unknown => {
  const Refusal =
    unansweredKind(error) === 'timeout'
      ? GatewayTimeoutError
      : ServiceUnavailableError;
  return withCause(markClientSafe(new Refusal(`${SAVED}. ${NEXT}`)), error);
};
