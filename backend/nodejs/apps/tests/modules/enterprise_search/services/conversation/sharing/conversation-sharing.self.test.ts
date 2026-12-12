import 'reflect-metadata'
import { expect } from 'chai'
import { ConversationSharing } from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { BadRequestError } from '../../../../../../src/libs/errors/http.errors'
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { setUserRepository } from '../../../../../../src/libs/repositories/user'

/**
 * A chat's owner already reads it: listing them among its readers would count the chat as read by others, so a share
 * that names the caller is refused before anything is read or written, for a chat as for an agent chat.
 */
const ORG = '6b0e00000000000000000001'
const OWNER = '6b0e00000000000000000002'
const ANN = '6b0e00000000000000000003'
const CHAT_ID = '6b0e00000000000000000005'

describe('sharing a chat with yourself', () => {
  let touched: string[]
  const identity = { userId: OWNER, orgId: ORG, requestKey: {} } as never
  const grantFor = (agentKey?: string) =>
    ({
      session: { _id: CHAT_ID, orgId: ORG, userId: OWNER, initiator: OWNER, ...(agentKey !== undefined && { agentKey }) },
      role: 'owner',
      via: [{ type: 'owner' }],
      caller: { userId: OWNER, orgId: ORG },
    }) as never

  beforeEach(() => {
    touched = []
    const refuse = (name: string) => async () => {
      touched.push(name)
      throw new Error(`${name} must not be reached`)
    }
    setUserRepository({ listLiveByIds: refuse('listLiveByIds') } as never)
    setConversationRepository({
      findGranted: refuse('findGranted'),
      findSession: refuse('findSession'),
      setSharing: refuse('setSharing'),
      updateSession: refuse('updateSession'),
    } as never)
  })
  afterEach(() => {
    setConversationRepository()
    setUserRepository()
  })

  for (const [kind, agentKey] of [['a chat', undefined], ['an agent chat', 'agent-1']] as const) {
    it(`${kind}: is refused with a 400, and nothing is read or written`, async () => {
      for (const ids of [[OWNER], [ANN, OWNER], [OWNER.toUpperCase()]]) {
        const refused = await new ConversationSharing({} as never, false).share(grantFor(agentKey), identity, ids).then(
          () => null,
          (error: unknown) => error,
        )
        expect(refused, JSON.stringify(ids)).to.be.instanceOf(BadRequestError)
        expect((refused as BadRequestError).message).to.equal('You cannot share a conversation with yourself')
      }
      expect(touched).to.deep.equal([])
    })
  }
})
