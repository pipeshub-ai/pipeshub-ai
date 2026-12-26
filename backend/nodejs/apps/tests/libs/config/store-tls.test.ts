import { expect } from 'chai';
import { spawnSync } from 'child_process';
import * as path from 'path';
import type { SecureVersion } from 'tls';

import { enforceTlsFloor, storeTlsMinVersion } from '../../../src/libs/config/store-tls';

describe('enforceTlsFloor', () => {
  const run = (start: SecureVersion): SecureVersion => {
    const target = { DEFAULT_MIN_VERSION: start };
    enforceTlsFloor(target);
    return target.DEFAULT_MIN_VERSION;
  };

  it('raises a floor lowered to TLS 1.0 or 1.1 (as --tls-min-v1.0 does) to TLS 1.2', () => {
    expect(run('TLSv1')).to.equal('TLSv1.2');
    expect(run('TLSv1.1')).to.equal('TLSv1.2');
  });

  it('keeps TLS 1.2, and keeps a higher floor set by the operator', () => {
    expect(run('TLSv1.2')).to.equal('TLSv1.2');
    expect(run('TLSv1.3')).to.equal('TLSv1.3');
  });

  it('raises the real process floor under --tls-min-v1.0, where the module is compiled to CommonJS', () => {
    const root = path.resolve(__dirname, '../../..');
    const script =
      "require('./src/libs/config/store-tls').enforceTlsFloor();" +
      "process.stdout.write(require('tls').DEFAULT_MIN_VERSION);";
    const result = spawnSync(
      process.execPath,
      ['--tls-min-v1.0', '--require', 'ts-node/register', '--eval', script],
      {
        cwd: root,
        env: {
          ...process.env,
          NODE_OPTIONS: '',
          TS_NODE_PROJECT: 'tsconfig.test.json',
          TS_NODE_TRANSPILE_ONLY: 'true',
        },
        encoding: 'utf8',
      },
    );
    expect(result.stderr).to.equal('');
    expect(result.stdout).to.equal('TLSv1.2');
  });
});

describe('storeTlsMinVersion', () => {
  const floor = (start: SecureVersion): SecureVersion => storeTlsMinVersion({ DEFAULT_MIN_VERSION: start });

  it('is TLS 1.2 under a lower process floor', () => {
    expect(floor('TLSv1')).to.equal('TLSv1.2');
    expect(floor('TLSv1.2')).to.equal('TLSv1.2');
  });

  it('keeps a higher process floor, which an explicit minVersion would otherwise lower', () => {
    expect(floor('TLSv1.3')).to.equal('TLSv1.3');
  });
});
