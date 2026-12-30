import { expect } from 'chai'
import sinon from 'sinon'
import type { ClientSession } from 'mongoose'
import { InvalidIdFilterError } from '../../../src/libs/repositories/errors'
import { AgentWorkspaceHeadModel } from '../../../src/libs/repositories/agent-harness/execution/schema/execution.schema'
import {
  moveWorkspaceHead,
  type WorkspaceHeadMove,
} from '../../../src/libs/repositories/agent-harness/workspace-head-cas/mongo'
import { moveWorkspaceHeadIn } from '../../../src/libs/repositories/agent-harness/workspace-head-cas/pg'
import type { PgKernelTx } from '../../../src/libs/repositories/agent-harness/pg-documents/pg'

const session = {} as ClientSession
const base: WorkspaceHeadMove = { orgId: 'o1', workspaceId: 'w1', expectedRevision: 0, revision: 1, runId: 'r1' }

describe('workspace head CAS: the move is rebuilt from checked fields (CodeQL js/sql-injection #1619)', () => {
  let insert: sinon.SinonStub
  let update: sinon.SinonStub
  let query: sinon.SinonStub
  const pg = (): PgKernelTx => ({ query } as unknown as PgKernelTx)

  beforeEach(() => {
    insert = sinon.stub(AgentWorkspaceHeadModel, 'findOneAndUpdate').returns({ lean: async () => null } as never)
    update = sinon.stub(AgentWorkspaceHeadModel, 'updateOne').resolves({ modifiedCount: 1 } as never)
    query = sinon.stub().resolves({ rowCount: 1 })
  })
  afterEach(() => sinon.restore())

  const refused = async (move: unknown, field: string) => {
    for (const run of [
      () => moveWorkspaceHead(move as WorkspaceHeadMove, 5, session),
      () => moveWorkspaceHeadIn(pg(), move as WorkspaceHeadMove, 5),
    ]) {
      try {
        await run()
        expect.fail(`expected ${field} to be refused`)
      } catch (error) {
        expect(error, String(error)).to.be.instanceOf(InvalidIdFilterError)
        expect((error as Error).message).to.equal(`The ${field} given is not a valid identifier`)
      }
    }
    expect(insert.called || update.called || query.called, 'a refused move reaches no driver').to.equal(false)
  }

  it('refuses an operator-shaped onCreate before any driver call', async () => {
    await refused({ ...base, onCreate: { forkOf: { workspaceId: { $gt: '' }, revision: 1 }, mergeBase: 0 } }, 'onCreate.forkOf.workspaceId')
    await refused({ ...base, onCreate: { forkOf: { $gt: '' }, mergeBase: 0 } }, 'onCreate.forkOf.workspaceId')
    await refused({ ...base, onCreate: { forkOf: null, mergeBase: 0 } }, 'onCreate.forkOf')
    await refused({ ...base, onCreate: { forkOf: { workspaceId: 'w0', revision: 1 }, mergeBase: { $gt: 0 } } }, 'onCreate.mergeBase')
  })

  it('refuses a revision that is not a non-negative safe integer, and ids that are not strings', async () => {
    await refused({ ...base, revision: 1.5 }, 'revision')
    await refused({ ...base, revision: -1 }, 'revision')
    await refused({ ...base, revision: Number.MAX_SAFE_INTEGER + 1 }, 'revision')
    await refused({ ...base, expectedRevision: '0' }, 'expectedRevision')
    await refused({ ...base, expectedRevision: { $gte: 0 } }, 'expectedRevision')
    await refused({ ...base, workspaceId: { $ne: null } }, 'workspaceId')
    await refused({ ...base, orgId: ['o1'] }, 'orgId')
    await refused({ ...base, runId: 7 }, 'runId')
    await refused({ ...base, onCreate: { forkOf: { workspaceId: 'w0', revision: 0.5 }, mergeBase: 0 } }, 'onCreate.forkOf.revision')
  })

  it('writes exactly the named fields of a create: an extra key in onCreate is dropped', async () => {
    const move = {
      ...base,
      onCreate: { forkOf: { workspaceId: 'w0', revision: 3, extra: 'x' }, mergeBase: 2, $where: 'x', orgId: 'o2' },
    } as unknown as WorkspaceHeadMove
    expect(await moveWorkspaceHead(move, 5, session)).to.equal(true)
    const [filter, change] = insert.firstCall.args
    expect(filter).to.deep.equal({ orgId: { $eq: 'o1' }, workspaceId: { $eq: 'w1' } })
    expect(change).to.deep.equal({
      $setOnInsert: { revision: 1, runId: 'r1', updatedAt: 5, forkOf: { workspaceId: 'w0', revision: 3 }, mergeBase: 2 },
    })
    expect(await moveWorkspaceHeadIn(pg(), move, 5)).to.equal(true)
    const doc = JSON.parse(String(query.firstCall.args[1][2]))
    expect(doc).to.deep.include({ orgId: 'o1', workspaceId: 'w1', forkOf: { workspaceId: 'w0', revision: 3 }, mergeBase: 2 })
    expect(Object.keys(doc).sort()).to.deep.equal(['forkOf', 'mergeBase', 'orgId', 'revision', 'runId', 'updatedAt', 'workspaceId'])
  })

  it("a fork's root ownership is written only as a string or null; anything else is refused", async () => {
    const fork = (rootGeneration: unknown) =>
      ({ ...base, onCreate: { forkOf: { workspaceId: 'w0', revision: 3 }, mergeBase: 2, rootGeneration } }) as unknown as WorkspaceHeadMove
    expect(await moveWorkspaceHead(fork('gen-1'), 5, session)).to.equal(true)
    expect(insert.firstCall.args[1].$setOnInsert).to.deep.include({ rootGeneration: 'gen-1' })
    expect(await moveWorkspaceHeadIn(pg(), fork(null), 5)).to.equal(true)
    expect(JSON.parse(String(query.firstCall.args[1][2]))).to.deep.include({ rootGeneration: null })
    insert.resetHistory()
    query.resetHistory()
    await refused(fork({ $ne: '' }), 'onCreate.rootGeneration')
    await refused(fork(7), 'onCreate.rootGeneration')
  })

  it('moves an existing head with eq filters and a fixed $set', async () => {
    expect(await moveWorkspaceHead({ ...base, expectedRevision: 4, revision: 5 }, 9, session)).to.equal(true)
    const [filter, change] = update.firstCall.args
    expect(filter).to.deep.equal({ orgId: { $eq: 'o1' }, workspaceId: { $eq: 'w1' }, revision: { $eq: 4 }, retired: { $ne: true } })
    expect(change).to.deep.equal({ $set: { revision: 5, runId: 'r1', updatedAt: 9 } })
  })

  it('a reopen moves only the head its retirement holds and ends it, keeping its id; a reopen that is not a string is refused', async () => {
    expect(await moveWorkspaceHead({ ...base, expectedRevision: 4, revision: 5, reopen: 'rt-1' }, 9, session)).to.equal(true)
    const [filter, change] = update.firstCall.args
    expect(filter).to.deep.equal({
      orgId: { $eq: 'o1' },
      workspaceId: { $eq: 'w1' },
      revision: { $eq: 4 },
      retired: true,
      retirement: { $eq: 'rt-1' },
    })
    expect(change).to.deep.equal({ $set: { revision: 5, runId: 'r1', updatedAt: 9 }, $unset: { retired: 1 } })
    expect(insert.called).to.equal(false)
    await moveWorkspaceHeadIn(pg(), { ...base, expectedRevision: 4, revision: 5, reopen: 'rt-1' }, 9)
    expect(String(query.firstCall.args[0])).to.contain("(doc->>'retired')::boolean IS TRUE")
    expect(String(query.firstCall.args[0])).to.contain("doc->>'retirement' = $7::text")
    expect(query.firstCall.args[1]).to.deep.equal(['o1', 'w1', 4, 5, 'r1', 9, 'rt-1'])
    expect(String(query.firstCall.args[0])).to.contain("SET doc = (doc - 'retired') ||")
    update.resetHistory()
    query.resetHistory()
    await refused({ ...base, reopen: { $ne: '' } }, 'reopen')
    await refused({ ...base, reopen: true }, 'reopen')
  })

  it('a create loses to any head already there, a retired root kept at 0 included', async () => {
    insert.returns({ lean: async () => ({ revision: 0, retired: true }) } as never)
    expect(await moveWorkspaceHead(base, 5, session)).to.equal(false)
    expect(update.called).to.equal(false)
    query.resolves({ rowCount: 0 })
    expect(await moveWorkspaceHeadIn(pg(), base, 5)).to.equal(false)
    expect(String(query.firstCall.args[0])).to.contain('ON CONFLICT (org_id, workspace_id) DO NOTHING')
  })
})
