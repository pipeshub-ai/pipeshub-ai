// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { describe, expect, it } from 'vitest';
import { parseSamlMetadata } from '../saml-metadata';

const CERT = 'MIIC8DCCAdigAwIBAgIQ';
const SSO = 'https://login.example.com/saml2';

// As Entra ID and Okta publish it: everything in the metadata namespace, without a prefix.
const defaultNamespace = `<?xml version="1.0" encoding="utf-8"?>
<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" entityID="https://sts.example.com/">
  <IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
    <KeyDescriptor use="signing">
      <KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#"><X509Data><X509Certificate>
        ${CERT}
      </X509Certificate></X509Data></KeyInfo>
    </KeyDescriptor>
    <SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="${SSO}/redirect"/>
    <SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" Location="${SSO}"/>
  </IDPSSODescriptor>
</EntityDescriptor>`;

// As OneLogin publishes it: prefixed elements.
const prefixed = `<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="x">
  <md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
    <md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>${CERT}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>
    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="${SSO}"/>
  </md:IDPSSODescriptor>
</md:EntityDescriptor>`;

describe('parseSamlMetadata', () => {
  it('reads metadata whose elements are in the default metadata namespace', () => {
    expect(parseSamlMetadata(defaultNamespace)).toEqual({
      errorKind: null,
      values: {
        // The redirect endpoint: sign-in sends its request by HTTP-Redirect.
        entryPoint: `${SSO}/redirect`,
        certificate: `-----BEGIN CERTIFICATE-----\n${CERT}\n-----END CERTIFICATE-----`,
      },
    });
  });

  it('reads metadata with prefixed elements', () => {
    expect(parseSamlMetadata(prefixed).values).toEqual({
      entryPoint: SSO,
      certificate: `-----BEGIN CERTIFICATE-----\n${CERT}\n-----END CERTIFICATE-----`,
    });
  });

  it('falls back to the POST endpoint when the IdP lists no redirect one', () => {
    const postOnly = defaultNamespace.replace(/\s*<SingleSignOnService[^>]*HTTP-Redirect[^>]*\/>/, '');
    expect(parseSamlMetadata(postOnly).values?.entryPoint).toBe(SSO);
  });

  it('takes the signing certificate, not an encryption one listed before it', () => {
    const withEncryptionFirst = defaultNamespace.replace(
      '<KeyDescriptor use="signing">',
      `<KeyDescriptor use="encryption"><KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#"><X509Data><X509Certificate>ENCRYPTIONKEY</X509Certificate></X509Data></KeyInfo></KeyDescriptor>
    <KeyDescriptor use="signing">`,
    );
    expect(parseSamlMetadata(withEncryptionFirst).values?.certificate).toBe(
      `-----BEGIN CERTIFICATE-----\n${CERT}\n-----END CERTIFICATE-----`,
    );
  });

  it('takes a certificate whose key names no use, since it serves both', () => {
    const noUse = defaultNamespace.replace('<KeyDescriptor use="signing">', '<KeyDescriptor>');
    expect(parseSamlMetadata(noUse).values?.certificate).toBe(
      `-----BEGIN CERTIFICATE-----\n${CERT}\n-----END CERTIFICATE-----`,
    );
  });

  it('says a file is not SAML metadata, or not XML', () => {
    expect(parseSamlMetadata('<root><child/></root>').errorKind).toBe('not-saml');
    expect(parseSamlMetadata('<root><unclosed></root>').errorKind).toBe('malformed');
  });

  it('refuses a sign-on address that is not http(s)', () => {
    expect(parseSamlMetadata(defaultNamespace.replaceAll(`"${SSO}/redirect"`, '"javascript:alert(1)"')).errorKind).toBe('invalid-url');
  });
});
