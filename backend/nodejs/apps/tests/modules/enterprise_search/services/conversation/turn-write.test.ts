import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { LockNotAvailable } from '../../../../../src/libs/db/errors';
import { ConflictError } from '../../../../../src/libs/errors/http.errors';
import { mapPgStoreError } from '../../../../../src/libs/repositories/pg';
import * as turnRun from '../../../../../src/modules/enterprise_search/services/conversation/turn/turn-run';
import { turnWrite } from '../../../../../src/modules/enterprise_search/services/conversation/turn/turn-run';
import {
  LeaseLostError,
  type LeaseHandle,
} from '../../../../../src/modules/enterprise_search/services/conversation/turn/run-lease';
import * as searchUtils from '../../../../../src/modules/enterprise_search/utils/utils';
import {
  reservedOrBesideGate,
  type TurnGate,
} from '../../../../../src/modules/enterprise_search/services/conversation/turn/turn-gate';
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

  describe('in a unit of its own', () => {
    afterEach(() => sinon.restore());

    /** Units that each run the write, then end as `ends` says in turn. */
    const unitsEnding = (...ends: Array<Error | undefined>): sinon.SinonStub =>
      sinon.stub(turnRun, 'inShortTransaction').callsFake((async (
        fn: (tx: Tx | null) => Promise<unknown>,
      ) => {
        const out = await fn(null);
        const end = ends.shift();
        if (end) throw end;
        return out;
      }) as never);
    const heldRow = (): Error =>
      mapPgStoreError(new LockNotAvailable()) as Error;
    const save = (): Promise<unknown> =>
      turnWrite({ lease: leaseRenewing(true, []) }, null, () =>
        Promise.resolve('saved'),
      ).catch((e: unknown) => e);

    it('runs once more when a row stayed locked too long', async () => {
      const units = unitsEnding(heldRow());
      expect(await save()).to.equal('saved');
      expect(units.callCount).to.equal(2);
    });

    it('fails when the row is still locked the second time', async () => {
      const units = unitsEnding(heldRow(), heldRow());
      expect(await save()).to.be.instanceOf(ConflictError);
      expect(units.callCount).to.equal(2);
    });

    it('runs once when it fails for another reason', async () => {
      const units = unitsEnding(new ConflictError('taken'));
      expect(await save()).to.be.instanceOf(ConflictError);
      expect(units.callCount).to.equal(1);
    });
  });
});

describe('the gate of a turn that is answered whether or not the chat is free', () => {
  afterEach(() => sinon.restore());

  const heldRow = (): Error => mapPgStoreError(new LockNotAvailable()) as Error;
  const free = { runId: 'run-1' };
  const open = (): Promise<TurnGate | Error> =>
    reservedOrBesideGate({ kind: 'chat' }, 'chat-1', {
      orgId: 'org-1',
      userId: 'ann',
    }).catch((e: Error) => e);

  it('is beside a run that has the chat', async () => {
    const reserve = sinon
      .stub(searchUtils, 'reserveRun')
      .rejects(new ConflictError('busy'));
    expect(await open()).to.include({ beside: true });
    expect(reserve.callCount).to.equal(1);
  });

  it('reserves a free chat whose row was held too long the first time', async () => {
    const reserve = sinon.stub(searchUtils, 'reserveRun');
    reserve.onFirstCall().rejects(heldRow());
    reserve.onSecondCall().resolves(free as never);
    const gate = (await open()) as TurnGate;
    expect(gate.beside).to.equal(undefined);
    expect(gate.hold?.runId).to.equal('run-1');
  });

  it('is beside the run that has the chat when the second try says so', async () => {
    const reserve = sinon.stub(searchUtils, 'reserveRun');
    reserve.onFirstCall().rejects(heldRow());
    reserve.onSecondCall().rejects(new ConflictError('busy'));
    expect(await open()).to.include({ beside: true });
  });

  it('refuses the turn when the row is still held', async () => {
    const reserve = sinon.stub(searchUtils, 'reserveRun').rejects(heldRow());
    expect(await open()).to.be.instanceOf(ConflictError);
    expect(reserve.callCount).to.equal(2);
  });
});
