import { expect } from 'chai';
import type { SecureVersion } from 'tls';

import { enforceTlsFloor } from '../../../src/libs/config/store-tls';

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
});
