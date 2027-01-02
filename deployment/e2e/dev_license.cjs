// A license of this stack's own, for the features a license key turns on (sharing dashboards). Its builds from source trust the
// public key in PIPESHUB_LICENSE_PUBLIC_KEY; a released image trusts only the keys it was built with.
//
//   node dev_license.cjs key <private.pem>                   makes the pair; prints the public key on one line
//   node dev_license.cjs license <private.pem> <dist> <url>  prints a license for the stack at that address, signed as that build
//                                                            checks it. It names sharing alone, so nothing else changes here.
'use strict';

const { createPrivateKey, generateKeyPairSync, sign } = require('crypto');
const { readFileSync, writeFileSync } = require('fs');
const { resolve } = require('path');

const [, , what, keyFile, dist, url] = process.argv;
const DAY_MS = 24 * 60 * 60 * 1000;

if (what === 'key') {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  writeFileSync(keyFile, privateKey.export({ type: 'pkcs8', format: 'pem' }), { mode: 0o600 });
  process.stdout.write(publicKey.export({ type: 'spki', format: 'der' }).toString('base64'));
} else if (what === 'license') {
  const { licenseSigningInput } = require(resolve(dist, 'ee/modules/license/license-codec.js'));
  const { LICENSE_FORMAT } = require(resolve(dist, 'ee/modules/license/license.types.js'));
  const at = (days) => new Date(Date.now() + days * DAY_MS).toISOString();
  const license = {
    version: 1, licenseId: 'e2e', licensee: 'E2E stack', type: 'pro', seats: 'unlimited', url,
    features: ['dashboardSharing'], startDate: at(-1), endDate: at(365), issuedAt: at(-1),
  };
  const signature = sign(null, licenseSigningInput(license), createPrivateKey(readFileSync(keyFile))).toString('base64url');
  process.stdout.write(JSON.stringify({ format: LICENSE_FORMAT, keyId: 'e2e', license, signature }));
} else {
  throw new Error('usage: dev_license.cjs key|license <private.pem> [<dist> <url>]');
}
