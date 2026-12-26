import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import { DASHBOARDS_AVAILABLE } from '../../../src/modules/dashboards/availability';

describe('dashboards: availability', () => {
  it('is off', () => {
    expect(DASHBOARDS_AVAILABLE).to.equal(false);
  });

  it('is a literal in code: no setting or environment variable turns it on', () => {
    const source = readFileSync(join(__dirname, '../../../src/modules/dashboards/availability.ts'), 'utf8');
    expect(source).to.match(/^export const DASHBOARDS_AVAILABLE: boolean = false;$/m);
    expect(source).not.to.match(/process\.env|import /);
  });
});
