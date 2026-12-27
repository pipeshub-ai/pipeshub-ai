import { AxiosHeaders, type AxiosRequestConfig } from 'axios';

/**
 * Tells two sends of the same request apart from two different ones, without keeping what was sent: only a short
 * fingerprint of method, address, body and byte range is made, mixed with a value drawn once per page load so that it cannot be
 * tried out against guesses elsewhere. A request that looks as if it sends a secret (by its address or a field's name)
 * gets none, so no success is taken to answer its failure and its notice stays for its full time.
 *
 * Not crypto.subtle: it is asynchronous and missing on an install served without https.
 */
const SECRET_ROUTE =
  /configurationManager|account|auth|login|sign|password|otp|sso|saml|ldap|token|secret|credential|key|smtp|mail|provider|ai-?model|web-?search|slack|connector|toolset|mcp|webhook|storage|licen[cs]e|harness|sandbox|integration/i;
const SECRET_NAME = /pass|pwd|secret|token|key|credential|cert|private|auth|otp|smtp|cookie/i;

const [saltA, saltB] = (() => {
  const words = new Uint32Array(2);
  if (typeof crypto !== 'undefined' && crypto.getRandomValues) crypto.getRandomValues(words);
  else words.set([Math.random() * 2 ** 32, Math.random() * 2 ** 32]);
  return words;
})();

/** 64 bits from two differently multiplied lanes (cyrb53's mixing). */
function fingerprint(text: string): string {
  let a = 0xdeadbeef ^ saltA;
  let b = 0x41c6ce57 ^ saltB;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    a = Math.imul(a ^ code, 2654435761);
    b = Math.imul(b ^ code, 1597334677);
  }
  a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909);
  b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909);
  return `${(a >>> 0).toString(36)}.${(b >>> 0).toString(36)}`;
}

/** Whether a body, as sent, may carry a secret: unknown shapes count as carrying one. */
function carriesSecret(body: string): boolean {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    // A form sent as text; anything else unreadable is taken to hold a secret.
    return !/^[^=&\s]+=[^&]*(&[^=&\s]+=[^&]*)*$/.test(body) || [...new URLSearchParams(body).keys()].some((name) => SECRET_NAME.test(name));
  }
  // Bare text could be the secret itself.
  if (typeof parsed === 'string') return true;
  const unseen: unknown[] = [parsed];
  while (unseen.length > 0) {
    const value = unseen.pop();
    if (typeof value !== 'object' || value === null) continue;
    for (const [name, child] of Object.entries(value)) {
      if (SECRET_NAME.test(name)) return true;
      unseen.push(child);
    }
  }
  return false;
}

/**
 * Undefined when the request cannot or must not be compared: a form or a file, or a secret in the body or parameters.
 * `address` is the request's full address with its parameters.
 */
export function requestKeyOf(config: AxiosRequestConfig, address: string): string | undefined {
  const { data } = config;
  const hasBody = data !== undefined && data !== null;
  if (hasBody && typeof data !== 'string') return undefined;
  const at = address.indexOf('?');
  const path = at < 0 ? address : address.slice(0, at);
  const query = at < 0 ? '' : address.slice(at + 1);
  if ([...new URLSearchParams(query).keys()].some((name) => SECRET_NAME.test(name))) return undefined;
  if (hasBody && (SECRET_ROUTE.test(path) || carriesSecret(data))) return undefined;
  // Part of a file is not the file: a range that arrives does not answer a failed download of the whole.
  const range = AxiosHeaders.from(config.headers as AxiosHeaders | undefined).get('Range') ?? null;
  return fingerprint(JSON.stringify([(config.method ?? 'get').toUpperCase(), address, data ?? null, range]));
}
