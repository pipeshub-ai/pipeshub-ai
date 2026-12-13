import 'reflect-metadata';
import { expect } from 'chai';
import { turnWrite } from '../../../../../src/modules/enterprise_search/services/conversation/turn/turn-run';
import {
  LeaseLostError,
  type LeaseHandle,
} from '../../../../../src/modules/enterprise_search/services/conversation/turn/run-lease';
import type { Tx } from '../../../../../src/libs/repositories/uow';

describe("turnWrite with a lease and the caller's unit", () => {
  const outer = { kind: 'outer' } as unknown as Tx;
  const leaseRenewing = (
    holds: boolean,
    seen: Array<Tx | null | undefined>,
  ): LeaseHandle =>
    ({
      runId: 'run-1',
      renew: (tx?: Tx | null) => {
        seen.push(tx);
        return Promise.resolve(holds);
      },
    }) as unknown as LeaseHandle;

  it("renews the lease and writes in the caller's unit, so both commit or roll back with its other writes", async () => {
    const renewedIn: Array<Tx | null | undefined> = [];
    const wroteIn: Array<Tx | null> = [];
    const out = await turnWrite(
      { lease: leaseRenewing(true, renewedIn) },
      outer,
      (tx) => {
        wroteIn.push(tx);
        return Promise.resolve('saved');
      },
    );
    expect(out).to.equal('saved');
    // The caller's own unit, not a copy of it.
    expect(renewedIn).to.have.length(1);
    expect(renewedIn[0]).to.equal(outer);
    expect(wroteIn).to.have.length(1);
    expect(wroteIn[0]).to.equal(outer);
  });

  it('writes nothing once the lease is lost', async () => {
    let wrote = false;
    let failed: unknown;
    await turnWrite({ lease: leaseRenewing(false, []) }, outer, () => {
      wrote = true;
      return Promise.resolve();
    }).catch((e: unknown) => (failed = e));
    expect(failed).to.be.instanceOf(LeaseLostError);
    expect(wrote).to.equal(false);
  });
});
