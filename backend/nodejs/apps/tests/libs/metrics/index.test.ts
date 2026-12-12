import { expect } from 'chai';
import sinon from 'sinon';
import * as capabilities from '../../../src/libs/plugins/capabilities';
import { opsMetrics } from '../../../src/libs/metrics';

describe('libs/metrics: opsMetrics', () => {
  afterEach(() => sinon.restore());

  it('creates an instrument nobody used yet when the registry is scraped, so its zero series is there', async () => {
    const created: string[] = [];
    const registry = {
      createCounter: (def: { name: string }) => {
        created.push(def.name);
        return { inc: () => undefined };
      },
      createGauge: (def: { name: string }) => {
        created.push(def.name);
        return { set: () => undefined, reset: () => undefined };
      },
      createHistogram: (def: { name: string }) => {
        created.push(def.name);
        return { observe: () => undefined };
      },
      serialize: async () => 'scraped',
    };
    opsMetrics.createCounter({
      name: 'ops_test_never_incremented_total',
      help: 'h',
      labelNames: [],
    });
    sinon.stub(capabilities, 'getCapability').returns(registry as never);

    expect(await opsMetrics.serialize()).to.equal('scraped');
    expect(created).to.include('ops_test_never_incremented_total');
  });

  it('answers an empty registry without a metrics plug-in', async () => {
    sinon.stub(capabilities, 'getCapability').returns(undefined as never);
    expect(await opsMetrics.serialize()).to.equal('');
  });
});
