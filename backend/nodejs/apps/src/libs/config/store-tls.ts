// The default import is the writable module; a namespace import compiles to a getter-only copy that throws on assignment.
import tls, { type SecureVersion } from 'tls';

/** The lowest TLS version a connection to a data store (MongoDB, Redis) may negotiate. */
export const STORE_TLS_MIN_VERSION: SecureVersion = 'TLSv1.2';

const ORDER: readonly SecureVersion[] = [
  'TLSv1',
  'TLSv1.1',
  'TLSv1.2',
  'TLSv1.3',
];

/**
 * Raises the process-wide floor to STORE_TLS_MIN_VERSION. The MongoDB driver passes no minVersion of its own to
 * tls.connect, so this default is what holds it; `--tls-min-v1.0` (or the same in NODE_OPTIONS) would otherwise
 * lower it for every client without a line in the code. A higher floor already set is kept.
 */
export function enforceTlsFloor(
  target: { DEFAULT_MIN_VERSION: SecureVersion } = tls,
): void {
  if (
    ORDER.indexOf(target.DEFAULT_MIN_VERSION) <
    ORDER.indexOf(STORE_TLS_MIN_VERSION)
  ) {
    target.DEFAULT_MIN_VERSION = STORE_TLS_MIN_VERSION;
  }
}
