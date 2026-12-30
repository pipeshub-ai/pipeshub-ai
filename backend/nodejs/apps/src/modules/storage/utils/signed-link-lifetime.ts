import { MAX_SIGNED_URL_TTL_SECONDS } from '../constants/constants';

/**
 * The lifetime, in whole seconds, a storage link is signed with. Every signer
 * (`s3-client.ts`, the Azure provider's `sasUrl`, the Google provider's `sign`) passes what it was asked
 * for through here, so no caller can obtain a longer one. Unset means the
 * maximum; anything that is not a positive finite number is refused rather than
 * turned into a link.
 */
export function signedLinkLifetimeSeconds(requested?: unknown): number {
  if (requested === undefined) {
    return MAX_SIGNED_URL_TTL_SECONDS;
  }
  if (
    typeof requested !== 'number' ||
    !Number.isFinite(requested) ||
    requested <= 0
  ) {
    throw new RangeError(
      'A signed link lifetime must be a positive number of seconds',
    );
  }
  // Rounded down, but never to 0, which the vendors do not take as a lifetime.
  return Math.max(
    1,
    Math.min(Math.floor(requested), MAX_SIGNED_URL_TTL_SECONDS),
  );
}
