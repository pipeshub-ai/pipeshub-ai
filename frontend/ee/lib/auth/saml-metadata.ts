// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// ── SAML metadata XML parser ──────────────────────────────────

export type SamlErrorKind = 'malformed' | 'not-saml' | 'invalid-url' | 'invalid-cert';

export interface SamlParseResult {
  values: Record<string, string> | null;
  errorKind: SamlErrorKind | null;
}

/**
 * Elements by local name in any namespace. IdP metadata (Okta, Entra ID,
 * OneLogin) puts every element in the SAML metadata namespace, often with a
 * prefix (`md:EntityDescriptor`), which a plain selector does not match.
 */
function byLocalName(root: Document | Element, name: string): Element[] {
  return Array.from(root.getElementsByTagNameNS('*', name));
}

const BASE64_RE = /^[A-Za-z0-9+/]+=*$/;

function isValidHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

export function parseSamlMetadata(xmlText: string): SamlParseResult {
  let doc: Document;
  try {
    const parser = new DOMParser();
    doc = parser.parseFromString(xmlText, 'application/xml');
  } catch {
    return { values: null, errorKind: 'malformed' };
  }

  if (byLocalName(doc, 'parsererror').length > 0) {
    return { values: null, errorKind: 'malformed' };
  }

  // Confirm this is actually SAML metadata before extracting any fields
  const entityDescriptor = byLocalName(doc, 'EntityDescriptor')[0];
  if (!entityDescriptor) {
    return { values: null, errorKind: 'not-saml' };
  }

  const result: Record<string, string> = {};

  // SSO entry point. Sign-in sends its request by HTTP-Redirect (node-saml's
  // default binding), so that endpoint comes first; HTTP-POST only when it is the only one.
  try {
    const services = byLocalName(doc, 'SingleSignOnService');
    const withBinding = (suffix: string) =>
      services.find((el) => (el.getAttribute('Binding') ?? '').endsWith(suffix));
    const ssoEl = withBinding('HTTP-Redirect') ?? withBinding('HTTP-POST');
    if (ssoEl) {
      const location = ssoEl.getAttribute('Location') ?? '';
      if (location && !isValidHttpUrl(location)) {
        return { values: null, errorKind: 'invalid-url' };
      }
      if (location) result.entryPoint = location;
    }
  } catch {
    return { values: null, errorKind: 'malformed' };
  }

  // The IdP's signing certificate: a key marked for signing, or with no use (both
  // purposes). A key marked only for encryption cannot verify an assertion.
  try {
    const idpDescriptor = byLocalName(doc, 'IDPSSODescriptor')[0];
    if (idpDescriptor) {
      const certEl = byLocalName(idpDescriptor, 'KeyDescriptor')
        .filter((key) => (key.getAttribute('use') ?? 'signing') === 'signing')
        .flatMap((key) => byLocalName(key, 'X509Certificate'))[0];
      if (certEl) {
        const raw = certEl.textContent?.replace(/\s+/g, '').trim() ?? '';
        if (raw) {
          if (!BASE64_RE.test(raw)) {
            return { values: null, errorKind: 'invalid-cert' };
          }
          result.certificate = `-----BEGIN CERTIFICATE-----\n${raw}\n-----END CERTIFICATE-----`;
        }
      }
    }
  } catch {
    return { values: null, errorKind: 'malformed' };
  }

  return { values: result, errorKind: null };
}
