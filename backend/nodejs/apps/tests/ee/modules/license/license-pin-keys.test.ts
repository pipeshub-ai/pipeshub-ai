// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { expect } from 'chai';
import { spawnSync } from 'child_process';
import { generateKeyPairSync } from 'crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import {
  LICENSE_PUBLIC_KEY_ENV,
  resolveLicenseKeys,
} from '../../../../src/ee/modules/license/license-keys';

const APP = join(__dirname, '../../../..');
const SCRIPT = join(APP, 'docker/pin-license-keys.js');
const TRUST = readFileSync(
  join(APP, 'src/ee/modules/license/license-trust.ts'),
  'utf8',
);
const POLICY = readFileSync(
  join(APP, 'src/ee/modules/license/license-policy.ts'),
  'utf8',
);
const ENFORCED_OFF = 'export const LICENSE_ENFORCED: boolean = false;';

const pem = (type: 'ed25519' | 'rsa' = 'ed25519'): string =>
  (type === 'rsa'
    ? generateKeyPairSync('rsa', { modulusLength: 1024 })
    : generateKeyPairSync('ed25519')
  ).publicKey.export({ format: 'pem', type: 'spki' }) as string;

describe('pinning the licence public keys into an image build', () => {
  let dir: string;
  let file: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'pin-license-keys-'));
    file = join(dir, 'license-trust.ts');
    writeFileSync(file, TRUST);
    writeFileSync(join(dir, 'license-policy.ts'), POLICY);
  });

  const setEnforced = (on: boolean) =>
    writeFileSync(
      join(dir, 'license-policy.ts'),
      POLICY.replace(
        ENFORCED_OFF,
        `export const LICENSE_ENFORCED: boolean = ${String(on)};`,
      ),
    );

  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  const run = (env: Record<string, string>) =>
    spawnSync(process.execPath, [SCRIPT, file], {
      env: { PATH: process.env.PATH ?? '', ...env },
      encoding: 'utf8',
    });

  /** The keys the pinned file trusts and whether it reads env, as the checker resolves them. */
  const pinned = () => {
    const text = readFileSync(file, 'utf8');
    const keys =
      /BUILT_IN_LICENSE_PUBLIC_KEYS: readonly string\[\] = (\[.*\]);/.exec(
        text,
      )?.[1];
    return {
      keys: JSON.parse(keys ?? '[]') as string[],
      fromEnv: !text.includes('LICENSE_KEY_FROM_ENV: boolean = false;'),
    };
  };

  it('writes several keys, for rotation, and turns the env key off', () => {
    const [first, second] = [pem(), pem()];
    for (const keys of [
      `${first}${second}`,
      // How the release workflow passes them: on one line.
      `${first}${second}`.replace(/\n/g, ' '),
      // Or with literal \n between the lines.
      `${first}${second}`.replace(/\n/g, '\\n'),
    ]) {
      writeFileSync(file, TRUST);
      const result = run({
        PIPESHUB_LICENSE_PUBLIC_KEYS: keys,
        PIPESHUB_LICENSE_KEYS_REQUIRED: 'true',
      });
      expect(result.status, result.stderr).to.equal(0);
      const { keys: pems, fromEnv } = pinned();
      expect(fromEnv).to.equal(false);
      const config = resolveLicenseKeys(
        { [LICENSE_PUBLIC_KEY_ENV]: pem() },
        pems,
        fromEnv,
      );
      expect(config.source).to.equal('built-in');
      expect(config.keys).to.have.length(2);
      expect(config.problems.join(' ')).to.include('is ignored');
    }
  });

  it('fails a release build without a key once the licence is enforced, and leaves the file alone', () => {
    setEnforced(true);
    const result = run({ PIPESHUB_LICENSE_KEYS_REQUIRED: 'true' });
    expect(result.status).to.equal(1);
    expect(result.stderr).to.include('PIPESHUB_LICENSE_PUBLIC_KEYS');
    expect(readFileSync(file, 'utf8')).to.equal(TRUST);
  });

  it('builds a release without a key while the licence is not enforced, with a warning', () => {
    expect(POLICY).to.include(ENFORCED_OFF);
    setEnforced(false);
    const result = run({ PIPESHUB_LICENSE_KEYS_REQUIRED: 'true' });
    expect(result.status, result.stderr).to.equal(0);
    expect(result.stderr).to.include(
      'WARNING: release built without licence public keys',
    );
    expect(readFileSync(file, 'utf8')).to.equal(TRUST);
    expect(pinned()).to.deep.equal({ keys: [], fromEnv: true });
  });

  it('pins a key given to a release whether or not the licence is enforced', () => {
    for (const on of [false, true]) {
      setEnforced(on);
      writeFileSync(file, TRUST);
      const result = run({
        PIPESHUB_LICENSE_PUBLIC_KEYS: pem(),
        PIPESHUB_LICENSE_KEYS_REQUIRED: 'true',
      });
      expect(result.status, result.stderr).to.equal(0);
      expect(pinned().keys).to.have.length(1);
      expect(pinned().fromEnv).to.equal(false);
    }
  });

  it('fails a release without a key when license-policy.ts no longer holds the enforcement line', () => {
    writeFileSync(
      join(dir, 'license-policy.ts'),
      POLICY.replace(ENFORCED_OFF, ''),
    );
    const result = run({ PIPESHUB_LICENSE_KEYS_REQUIRED: 'true' });
    expect(result.status).to.equal(1);
    expect(result.stderr).to.include('LICENSE_ENFORCED line');
  });

  it("keeps today's behaviour for a development or CI build without a key", () => {
    const result = run({});
    expect(result.status).to.equal(0);
    expect(readFileSync(file, 'utf8')).to.equal(TRUST);
    expect(pinned()).to.deep.equal({ keys: [], fromEnv: true });
  });

  it('refuses a key that is not Ed25519, and text that holds no key', () => {
    for (const [keys, why] of [
      [`${pem()}${pem('rsa')}`, 'key 2 is not an Ed25519 public key'],
      ['not a key', 'outside complete PEM public key blocks'],
    ] as const) {
      const result = run({ PIPESHUB_LICENSE_PUBLIC_KEYS: keys });
      expect(result.status, keys).to.equal(1);
      expect(result.stderr).to.include(why);
      expect(readFileSync(file, 'utf8')).to.equal(TRUST);
    }
  });

  it('refuses a second key cut short, rather than pinning only the first', () => {
    const second = pem().replace('-----END PUBLIC KEY-----', '');
    for (const keys of [
      `${pem()}${second}`,
      `${pem()}${second}`.replace(/\n/g, ' '),
    ]) {
      const result = run({ PIPESHUB_LICENSE_PUBLIC_KEYS: keys });
      expect(result.status, keys).to.equal(1);
      expect(result.stderr).to.include('is a key cut short?');
      expect(readFileSync(file, 'utf8')).to.equal(TRUST);
    }
  });

  it('runs in every build that compiles the API, before the compile', () => {
    const repo = join(APP, '../../..');
    const pinStep =
      'node docker/pin-license-keys.js src/ee/modules/license/license-trust.ts';
    for (const build of [
      'Dockerfile',
      'backend/nodejs/apps/Dockerfile',
      'deployment/native/build-node.sh',
    ]) {
      const text = readFileSync(join(repo, build), 'utf8');
      const at = text.indexOf(pinStep);
      expect(at, build).to.be.greaterThan(-1);
      expect(text.lastIndexOf('npm run build', at), build).to.equal(-1);
      expect(text.indexOf('npm run build', at), build).to.be.greaterThan(at);
    }
  });

  it('fails when license-trust.ts no longer holds the lines it rewrites', () => {
    writeFileSync(file, TRUST.replace('= [];', '= [ ];'));
    const result = run({ PIPESHUB_LICENSE_PUBLIC_KEYS: pem() });
    expect(result.status).to.equal(1);
    expect(result.stderr).to.include('does not hold the lines');
  });
});
