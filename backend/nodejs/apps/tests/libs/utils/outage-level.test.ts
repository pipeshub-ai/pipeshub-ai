import { expect } from 'chai';
import sinon from 'sinon';
import { OutageLevel, oncePerOutage } from '../../../src/libs/utils/outage-level';

describe('OutageLevel: a WARNING per failure, one ERROR once it has lasted', () => {
  let now: number;
  const outage = () => new OutageLevel(30_000, { now: () => now });

  beforeEach(() => {
    now = 1_000_000;
  });

  it('warns until the failures have lasted 30 s, then alerts once', () => {
    const o = outage();
    const levels: string[] = [];
    for (let t = 0; t <= 60_000; t += 2_000) {
      now = 1_000_000 + t;
      levels.push(o.failed());
    }
    expect(levels.indexOf('error')).to.equal(15); // 30 s in
    expect(levels.filter((l) => l === 'error')).to.have.length(1);
    expect(o.downMs()).to.equal(60_000);
  });

  it('a recovery ends the outage, so the next one can alert again', () => {
    const o = outage();
    const failFor = (ms: number): string[] => {
      const levels = [o.failed()];
      for (let t = 10_000; t <= ms; t += 10_000) {
        now += 10_000;
        levels.push(o.failed());
      }
      return levels;
    };
    expect(failFor(30_000)).to.deep.equal(['warn', 'warn', 'warn', 'error']);
    o.recovered();
    expect(o.downMs()).to.equal(0);
    expect(failFor(30_000)).to.deep.equal(['warn', 'warn', 'warn', 'error']);
  });

  it('a caller that sees recovery adds up failures 30 s apart: a health check probed every 30 s still alerts', () => {
    const o = new OutageLevel(30_000, { now: () => now, seesRecovery: true });
    expect(o.failed()).to.equal('warn');
    now += 30_000;
    expect(o.failed()).to.equal('error');
    now += 30_000;
    expect(o.failed()).to.equal('warn');
    o.recovered();
    now += 30_000;
    expect(o.failed()).to.equal('warn');
  });

  it('oncePerOutage logs the start and the alert of each outage, not every attempt', () => {
    const clock = sinon.useFakeTimers();
    try {
      const levels: string[] = [];
      const onError = oncePerOutage((level) => levels.push(level));
      const attempts = (): void => {
        for (let i = 0; i < 100; i += 1) {
          onError(new Error('ENOTFOUND'));
          clock.tick(2_000);
        }
      };
      attempts();
      expect(levels).to.deep.equal(['warn', 'error']);
      clock.tick(60_000);
      attempts();
      expect(levels).to.deep.equal(['warn', 'error', 'warn', 'error']);
    } finally {
      clock.restore();
    }
  });

  it('oncePerOutage logs the start when the clock moves on at every reading', () => {
    let t = 1_000_000;
    const clock = sinon.stub(Date, 'now').callsFake(() => (t += 1));
    try {
      const levels: string[] = [];
      const onError = oncePerOutage((level) => levels.push(level));
      onError(new Error('ECONNREFUSED'));
      onError(new Error('ECONNREFUSED'));
      expect(levels).to.deep.equal(['warn']);
    } finally {
      clock.restore();
    }
  });

  it('oncePerOutage logs the start once when several errors share one timestamp, in each outage', () => {
    const clock = sinon.useFakeTimers();
    try {
      const levels: string[] = [];
      const onError = oncePerOutage((level) => levels.push(level));
      for (let i = 0; i < 3; i += 1) onError(new Error('ECONNREFUSED'));
      expect(levels).to.deep.equal(['warn']);
      clock.tick(60_000);
      for (let i = 0; i < 3; i += 1) onError(new Error('ECONNREFUSED'));
      expect(levels).to.deep.equal(['warn', 'warn']);
    } finally {
      clock.restore();
    }
  });

  it('oncePerOutage logs an outage that begins soon after a recovery as a new one', () => {
    const clock = sinon.useFakeTimers();
    try {
      const levels: string[] = [];
      const onError = oncePerOutage((level) => levels.push(level));
      const failFor = (ms: number): void => {
        for (let t = 0; t <= ms; t += 2_000) {
          onError(new Error('ECONNREFUSED'));
          clock.tick(2_000);
        }
      };
      failFor(30_000);
      expect(levels).to.deep.equal(['warn', 'error']);
      onError.recovered();
      failFor(30_000);
      expect(levels).to.deep.equal(['warn', 'error', 'warn', 'error']);
    } finally {
      clock.restore();
    }
  });

  it('failures far apart are separate blips, never an outage', () => {
    const o = outage();
    for (let i = 0; i < 5; i += 1) {
      expect(o.failed()).to.equal('warn');
      now += 31_000;
    }
  });
});
