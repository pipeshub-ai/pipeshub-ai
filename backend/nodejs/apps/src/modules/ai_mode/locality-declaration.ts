/**
 * The `locality: "local"` mark an admin puts on a model entry, checked on every
 * write that sets the mark or changes where the model is reached. A model may be
 * marked local only when its provider sends requests to an address the admin
 * sets (`provider-targets.json`) and that address is private; a provider with a
 * fixed vendor address is refused whatever its `endpoint` says.
 */
import { DomainHttpError } from '../../libs/errors/domain-http.error';
import { sendsToLocalAddress } from './request-target';

export const LOCALITY_NOT_PRIVATE = 'LOCALITY_NOT_PRIVATE';
export const LOCALITY_REMOVED = 'LOCALITY_REMOVED';

/** A model marked local whose provider does not send requests to a private address the admin set. */
export class LocalityNotPrivateError extends DomainHttpError {
  constructor() {
    super(
      LOCALITY_NOT_PRIVATE,
      'A model can be marked local only when its provider sends requests to an address you set, on this machine or a private network. This provider calls its own service.',
      400,
    );
  }
}

/** Throws {@link LocalityNotPrivateError} when `locality` marks a model local that its provider and address do not allow. */
export function assertLocalityDeclarable(
  locality: unknown,
  modelType: unknown,
  provider: unknown,
  configuration: unknown,
): void {
  if (
    locality === 'local' &&
    !sendsToLocalAddress(modelType, provider, configuration)
  ) {
    throw new LocalityNotPrivateError();
  }
}

/** The warning a save answers with when it dropped a model's local mark. */
export const localityRemovedWarning = {
  code: LOCALITY_REMOVED,
  message:
    'The model no longer sends requests to a local address, so it is no longer marked local.',
} as const;

/**
 * Drop the local mark from an entry whose endpoint no longer allows it, in
 * place. True when it dropped one.
 */
export function revalidateLocality(
  modelType: unknown,
  entry: {
    locality?: unknown;
    provider?: unknown;
    configuration?: unknown;
  },
): boolean {
  if (entry.locality === undefined) return false;
  if (
    entry.locality === 'local' &&
    sendsToLocalAddress(modelType, entry.provider, entry.configuration)
  )
    return false;
  delete entry.locality;
  return true;
}
