/** How a model signs in: with the server's own cloud identity, or with a secret it stores. */

import { CONFIG_SECRET_PLACEHOLDER } from './maskConfigSecrets';

/** Each `authMethod` that uses the server's identity, and the secret such a model never sends. */
const UNUSED_SECRET: Readonly<Record<string, string>> = {
  entraId: 'apiKey',
  applicationDefault: 'serviceAccountJson',
};

/** The keyed `authMethod` of each provider that offers a choice: what a model saved without one uses. */
const KEYED_SIGN_IN: Readonly<Record<string, string>> = {
  azureOpenAI: 'apiKey',
  vertexAI: 'serviceAccount',
};

/** `configuration` without an `authMethod` that says only what leaving it out says. */
export function withoutDefaultSignIn(
  provider: string,
  configuration: Record<string, unknown>,
): Record<string, unknown> {
  if (configuration.authMethod !== KEYED_SIGN_IN[provider]) {
    return configuration;
  }
  const { authMethod: _implied, ...rest } = configuration;
  return rest;
}

export const KEYLESS_TAKES_NO_KEY =
  "This model signs in with this server's identity, so a key would not be used. " +
  'Remove the key, or choose a key as its authentication method.';

const unusedSecretOf = (authMethod: unknown): string | undefined =>
  typeof authMethod === 'string' && Object.hasOwn(UNUSED_SECRET, authMethod)
    ? UNUSED_SECRET[authMethod]
    : undefined;

export const signsInWithServerIdentity = (
  configuration: Record<string, unknown> | undefined,
): boolean => unusedSecretOf(configuration?.authMethod) !== undefined;

/**
 * True when a request types a secret that the chosen sign-in would never send.
 * `stored` supplies the sign-in the request leaves out.
 */
export function sendsUnusedSecret(
  incoming: Record<string, unknown>,
  stored: Record<string, unknown> = {},
): boolean {
  const unused = unusedSecretOf(incoming.authMethod ?? stored.authMethod);
  if (unused === undefined) return false;
  const value = incoming[unused];
  if (value === undefined || value === null) return false;
  // Anything else that is not blank text, an object or a number too, would be stored as it came.
  return (
    typeof value !== 'string' ||
    (value.trim() !== '' && value !== CONFIG_SECRET_PLACEHOLDER)
  );
}

/** `configuration` without the secret its sign-in never sends. `authMethod` defaults to its own. */
export function withoutUnusedSecret(
  configuration: Record<string, unknown>,
  authMethod: unknown = configuration.authMethod,
): Record<string, unknown> {
  const unused = unusedSecretOf(authMethod);
  if (unused === undefined || !(unused in configuration)) return configuration;
  return Object.fromEntries(
    Object.entries(configuration).filter(([key]) => key !== unused),
  );
}
