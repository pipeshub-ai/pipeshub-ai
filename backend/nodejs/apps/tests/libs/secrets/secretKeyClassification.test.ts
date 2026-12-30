import { expect } from 'chai';
import fs from 'fs';
import os from 'os';
import path from 'path';
import {
  InvalidConfigKey,
  SECRET_KEY_REGISTRY,
  UNENCRYPTED_KEYS,
  checkKeyName,
  classify,
  isSecretBearing,
  unscopedPath,
} from '../../../src/libs/secrets/secretKeys';

/**
 * One classifier: Node decides plain / secret / legacy-plaintext exactly as Python does, from the shared registry. The
 * cases file lists every key the stack writes; Python runs the same file (tests/unit/config/test_secret_key_classification.py).
 */
/** The plain keys this build adds through its extension point: merged into UNENCRYPTED_KEYS beside the registry's. */
const extraPlain = UNENCRYPTED_KEYS.filter((key) => !SECRET_KEY_REGISTRY.unencryptedKeys.includes(key));
/** The class this build gives a key: the shared case's, except a key it adds as plain through its extension point. */
const builtClass = (key: string, sharedClass: string): string =>
  extraPlain.includes(unscopedPath(key)) ? 'plain' : sharedClass;

/** The shared cases file and any case file this build adds one subfolder down (EXTRA_CASES in scripts/gen_secret_key_registry.py). */
const caseFilesIn = (config: string): string[] => [
  path.join(config, 'secret_key_classification_cases.json'),
  ...fs
    .readdirSync(config, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name)
    .sort()
    .flatMap((dir) =>
      fs
        .readdirSync(path.join(config, dir))
        .filter((f) => /^secret_key_classification_cases.*\.json$/.test(f))
        .sort()
        .map((f) => path.join(config, dir, f)),
    ),
];

describe('secret key classification (shared cases)', () => {
  const config = path.resolve(__dirname, '../../../../../config');
  const cases: { key: string; class: string }[] = caseFilesIn(config).flatMap(
    (file) => JSON.parse(fs.readFileSync(file, 'utf8')).cases,
  );

  it('reads the case files a build adds one config subfolder down, and no other file', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'classification-cases-'));
    try {
      const files = [
        'secret_key_classification_cases.json',
        'secret_key_classification_cases_top.json',
        'extra/secret_key_classification_cases_extra.json',
        'extra/other_cases.json',
        'extra/deeper/secret_key_classification_cases_deep.json',
      ];
      for (const file of files) {
        fs.mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
        fs.writeFileSync(path.join(dir, file), '{"cases": []}');
      }
      expect(caseFilesIn(dir).map((f) => path.relative(dir, f))).to.deep.equal([
        'secret_key_classification_cases.json',
        path.join('extra', 'secret_key_classification_cases_extra.json'),
      ]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('gives every written key the shared class', () => {
    const wrong = cases.filter((c) => classify(c.key) !== builtClass(c.key, c.class));
    expect(wrong.map((c) => `${c.key}: ${classify(c.key)} != ${c.class}`)).to.deep.equal([]);
    for (const c of cases) expect(isSecretBearing(c.key), c.key).to.equal(builtClass(c.key, c.class) !== 'plain');
  });

  it('judges an org-scoped key by its unscoped path', () => {
    expect(unscopedPath('6a1f/services/storage')).to.equal('/services/storage');
    expect(unscopedPath('6a1f/migrations/x_v1')).to.equal('/migrations/x_v1');
    expect(unscopedPath('a/b/services/storage')).to.equal('a/b/services/storage');
    for (const key of ['org1/services/storage', 'org1/services/inheritance', 'org1/services/mcp/accessPolicy/p1']) {
      expect(classify(key), key).to.equal('plain');
    }
  });

  it('gives every fuzz key (fixed seeds, line terminators, control characters) the shared class', () => {
    const fuzz: { name: string; class: string }[] = JSON.parse(
      fs.readFileSync(path.join(config, 'secret_key_classification_fuzz.json'), 'utf8'),
    ).cases;
    expect(fuzz.length).to.be.greaterThan(2000);
    const wrong = fuzz.filter((c) => classify(c.name) !== builtClass(c.name, c.class));
    expect(wrong.map((c) => `${JSON.stringify(c.name)}: ${classify(c.name)} != ${c.class}`)).to.deep.equal([]);
  });

  it('refuses a key name with a control or line-terminator character', () => {
    for (const key of ['/services/smtp\n', 'org1/services/storage\r', '/services/x\u2028', '/a\u0000b', '/b\u007f']) {
      expect(() => checkKeyName(key), JSON.stringify(key)).to.throw(InvalidConfigKey);
    }
    expect(checkKeyName('org1/services/smtp')).to.equal('org1/services/smtp');
  });

  it('embeds the shared registry file unchanged', () => {
    const file = JSON.parse(fs.readFileSync(path.join(config, 'secret_key_registry.json'), 'utf8'));
    expect(SECRET_KEY_REGISTRY).to.deep.equal(file);
  });
});
