// Pins PipesHub's licence public keys into an image: run by the Dockerfiles before the TypeScript build, it writes
// the keys into src/ee/modules/license/license-trust.ts and turns off reading a key from the environment, so the
// image trusts only the keys it was built with.
//
//   node docker/pin-license-keys.js src/ee/modules/license/license-trust.ts
//
// Reads two build arguments from the environment:
// - PIPESHUB_LICENSE_PUBLIC_KEYS: one or more Ed25519 public keys as PEM blocks (several while a key is rotated).
//   Real newlines, literal \n or spaces may separate the lines, so a build argument can carry them on one line.
// - PIPESHUB_LICENSE_KEYS_REQUIRED: "true" in release builds, which then fail without a key.
// With no keys and not required (development and CI builds) the file is left as it is, and that build reads
// PIPESHUB_LICENSE_PUBLIC_KEY at run time.
'use strict';

const { createPublicKey } = require('crypto');
const { readFileSync, writeFileSync } = require('fs');

// The exact lines of license-trust.ts this rewrites; a change there must change these too, or every build fails.
const KEYS_LINE =
  'export const BUILT_IN_LICENSE_PUBLIC_KEYS: readonly string[] = [];';
const ENV_LINE = 'export const LICENSE_KEY_FROM_ENV: boolean = true;';
const PEM_BLOCK =
  /-----BEGIN PUBLIC KEY-----([\s\S]*?)-----END PUBLIC KEY-----/g;

/** Every key in `text` as a normalised PEM block; throws on anything that is not an Ed25519 public key. */
function pemKeys(text) {
  const bodies = [...text.matchAll(PEM_BLOCK)].map((match) =>
    match[1].replace(/\\[nr]|\s/g, ''),
  );
  if (bodies.length === 0 && text.trim() !== '') {
    throw new Error('PIPESHUB_LICENSE_PUBLIC_KEYS holds no PEM public key');
  }
  return bodies.map((body, index) => {
    const pem = `-----BEGIN PUBLIC KEY-----\n${(body.match(/.{1,64}/g) ?? []).join('\n')}\n-----END PUBLIC KEY-----\n`;
    let type = null;
    try {
      type = createPublicKey(pem).asymmetricKeyType;
    } catch {
      // reported below
    }
    if (type !== 'ed25519') {
      throw new Error(`key ${index + 1} is not an Ed25519 public key`);
    }
    return pem;
  });
}

function pin(source, keys) {
  if (!source.includes(KEYS_LINE) || !source.includes(ENV_LINE)) {
    throw new Error(
      'license-trust.ts does not hold the lines this script rewrites; update the script with it',
    );
  }
  return source
    .replace(
      KEYS_LINE,
      () =>
        `export const BUILT_IN_LICENSE_PUBLIC_KEYS: readonly string[] = ${JSON.stringify(keys)};`,
    )
    .replace(
      ENV_LINE,
      () => 'export const LICENSE_KEY_FROM_ENV: boolean = false;',
    );
}

try {
  const file = process.argv[2];
  if (!file) throw new Error('usage: pin-license-keys.js <license-trust.ts>');
  const keys = pemKeys(process.env.PIPESHUB_LICENSE_PUBLIC_KEYS ?? '');
  if (keys.length === 0) {
    if (process.env.PIPESHUB_LICENSE_KEYS_REQUIRED === 'true') {
      throw new Error(
        'a release build needs the licence public keys: set the repository variable PIPESHUB_LICENSE_PUBLIC_KEYS',
      );
    }
    console.log(
      'No licence public keys given: this build reads PIPESHUB_LICENSE_PUBLIC_KEY at run time (development only).',
    );
  } else {
    writeFileSync(file, pin(readFileSync(file, 'utf8'), keys));
    console.log(`Pinned ${keys.length} licence public key(s) into ${file}.`);
  }
} catch (error) {
  console.error(`pin-license-keys: ${error.message}`);
  process.exit(1);
}
