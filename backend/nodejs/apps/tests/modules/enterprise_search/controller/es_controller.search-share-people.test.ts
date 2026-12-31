/**
 * Who a search can be shared with is read from the store: a token that may share a search carries no
 * `user:read`, so asking `GET /users/:id` with it was answered "User not found" for everybody.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { IAMServiceCommand } from '../../../../src/libs/commands/iam/iam.service.command'
import {
  SemanticSearchRepository,
  setSemanticSearchRepository,
} from '../../../../src/libs/repositories/semantic-search'
import { getUserRepository } from '../../../../src/libs/repositories/user'
import * as userAdmin from '../../../../src/modules/user_management/services/user-admin.service'
import { FakeSSEResponse, oid } from './chat-test-harness'

const appConfig = { iamBackend: 'http://iam.test', frontendUrl: 'http://app.test' } as never
const SEARCH_ID = String(oid())
const ORG = String(oid())
const CALLER = String(oid())
const MEMBER = String(oid())
const SERVICE = String(oid())
/** Has letters, so upper case differs. */
const UPPER = 'abcdefabcdefabcdefabcdef'
const SWITCHED_OFF = String(oid())
const SWITCHED_OFF_SERVICE = String(oid())
/** Another organization's person, a removed one, or an id nobody has: the store lists none of them here. */
const STRANGER = String(oid())

describe('who a search can be shared with', () => {
  let shared: string[] | undefined
  let sharedBefore: string[]
  let asked: sinon.SinonStub
  let isAdmin: sinon.SinonStub

  beforeEach(() => {
    shared = undefined
    sharedBefore = [MEMBER]
    const search = { _id: SEARCH_ID, records: [], sharedWith: [] as Array<{ userId: string }> }
    setSemanticSearchRepository({
      findVisible: async () => ({ ...search, sharedWith: sharedBefore.map((userId) => ({ userId, accessLevel: 'read' })) }),
      setSharing: async (_id: string, patch: { sharedWith: Array<{ userId: string }> }) => {
        shared = patch.sharedWith.map((s) => s.userId)
        return { ...search, ...patch }
      },
      unshare: async (_id: string, sharedWith: Array<{ userId: string }>) => {
        shared = sharedWith.map((s) => s.userId)
        return { ...search, sharedWith }
      },
    } as unknown as SemanticSearchRepository)
    asked = sinon.stub(getUserRepository(), 'listLiveByIds').callsFake(async (orgId: string, ids: string[]) =>
      (orgId === ORG
        ? [
            { _id: MEMBER },
            { _id: UPPER },
            { _id: SERVICE, kind: 'service' },
            // Switched off, not removed: the store still lists them.
            { _id: SWITCHED_OFF, isDisabled: true },
            { _id: SWITCHED_OFF_SERVICE, kind: 'service', isDisabled: true },
          ]
        : []
      ).filter((u) =>
        ids.includes(u._id),
      ) as never,
    )
    isAdmin = sinon.stub(userAdmin, 'isUserOrgAdmin').resolves(false)
    // What the users route answers a token without `user:read`.
    sinon.stub(IAMServiceCommand.prototype, 'execute').resolves({ statusCode: 403, data: null } as never)
  })

  afterEach(() => {
    setSemanticSearchRepository()
    sinon.restore()
  })

  const run = async (handler: ReturnType<typeof controller.shareSearch>, userIds: string[]) => {
    const res = new FakeSSEResponse()
    const next = sinon.stub()
    await handler(
      {
        headers: { authorization: 'Bearer a-token-of-semantic-write' },
        params: { searchId: SEARCH_ID },
        query: {},
        body: { userIds },
        user: { userId: CALLER, orgId: ORG },
        context: { requestId: 'req-share' },
      } as never,
      res as never,
      next,
    )
    return next.firstCall?.args[0] as { statusCode: number; message: string } | undefined
  }

  describe('somebody who is switched off', () => {
    for (const [who, id] of [['person', SWITCHED_OFF], ['service account', SWITCHED_OFF_SERVICE]] as const) {
      it(`cannot be given a search, answered as for somebody who is not there (${who})`, async () => {
        isAdmin.resolves(true)
        const error = await run(controller.shareSearch(appConfig), [MEMBER, id])
        expect(error).to.include({ statusCode: 400, message: `User not found: ${id}` })
        expect(shared).to.equal(undefined)
      })

      it(`can still be taken off a search (${who})`, async () => {
        isAdmin.resolves(true)
        sharedBefore = [MEMBER, id]
        expect(await run(controller.unshareSearch(appConfig), [id])).to.equal(undefined)
        expect(shared).to.deep.equal([MEMBER])
      })
    }
  })

  for (const [name, handler, left] of [
    ['share', controller.shareSearch(appConfig), [MEMBER]],
    ['unshare', controller.unshareSearch(appConfig), []],
  ] as const) {
    describe(name, () => {
      it('works for a person of the organization, asking the store for this organization only', async () => {
        expect(await run(handler, [MEMBER])).to.equal(undefined)
        expect(shared).to.deep.equal([...left])
        expect(asked.firstCall.args[0]).to.equal(ORG)
      })

      it('refuses anybody the store does not list here, and changes nothing', async () => {
        const error = await run(handler, [MEMBER, STRANGER])
        expect(error).to.include({ statusCode: 400, message: `User not found: ${STRANGER}` })
        expect(shared).to.equal(undefined)
      })

      it('takes an id in upper case, once, as the same person', async () => {
        sharedBefore = [UPPER]
        expect(await run(handler, [UPPER.toUpperCase(), UPPER])).to.equal(undefined)
        expect(shared).to.deep.equal(name === 'share' ? [UPPER] : [])
      })

      it('refuses a malformed id', async () => {
        const error = await run(handler, ['not-an-id'])
        expect(error).to.include({ statusCode: 400, message: 'Invalid user ID format: not-an-id' })
      })

      it('names a service account only to an admin, as the users route does', async () => {
        const error = await run(handler, [SERVICE])
        expect(error).to.include({ statusCode: 400, message: `User not found: ${SERVICE}` })
        expect(shared).to.equal(undefined)

        isAdmin.resolves(true)
        expect(await run(handler, [SERVICE])).to.equal(undefined)
        expect(isAdmin.lastCall.args).to.deep.equal([CALLER, ORG])
      })
    })
  }
})
