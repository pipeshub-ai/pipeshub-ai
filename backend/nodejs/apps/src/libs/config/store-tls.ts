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

/**
 * The minVersion to pass when connecting to a data store: TLS 1.2, or the process floor when that is higher. An
 * explicit minVersion overrides tls.DEFAULT_MIN_VERSION, so passing STORE_TLS_MIN_VERSION alone would let such a
 * connection drop to TLS 1.2 under `--tls-min-v1.3`.
 */
export function storeTlsMinVersion(
  source: { DEFAULT_MIN_VERSION: SecureVersion } = tls,
): SecureVersion {
  return ORDER.indexOf(source.DEFAULT_MIN_VERSION) >
    ORDER.indexOf(STORE_TLS_MIN_VERSION)
    ? source.DEFAULT_MIN_VERSION
    : STORE_TLS_MIN_VERSION;
}
