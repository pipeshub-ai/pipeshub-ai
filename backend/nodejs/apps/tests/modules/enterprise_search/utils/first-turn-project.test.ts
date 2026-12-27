import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as nonStreaming from '../../../../src/modules/enterprise_search/utils/non-streaming-chat'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { FakeAIBackend } from '../controller/chat-test-harness'
import { createPlainFirstTurn } from '../../../../src/modules/enterprise_search/utils/first-turn'

describe('a first turn whose question picks a source', () => {
  const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never

  beforeEach(() => {
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
  })
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  it('its answer keeps which of them were closed to the asker as they asked', async () => {
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({ status: 200, body: { accessible: ['kb-2'], accessibleUrls: [], unmatchedUrls: [] } }))
    sinon.stub(nonStreaming, 'openConversation').resolves({
      conversation: { _id: 'f00000000000000000000001' },
      userRow: { _id: 'e00000000000000000000001' },
    } as never)
    const { run } = await createPlainFirstTurn({
      req: { headers: {} },
      target: { kind: 'assistant' },
      userId: 'a00000000000000000000001',
      orgId: 'b00000000000000000000001',
      body: { query: 'What changed?', filters: { kb: ['kb-1', 'kb-2'] } },
      link: {},
      deps: { appConfig },
    } as never)
    expect(run.sourcesGiven).to.deep.equal({ recordIds: [], unopened: ['kb-1'], complete: true })
  })

  it('in a project, only what they named with @ is their pick', async () => {
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({ status: 200, body: { accessible: [], accessibleUrls: [], unmatchedUrls: [] } }))
    sinon.stub(nonStreaming, 'openConversation').resolves({
      conversation: { _id: 'f00000000000000000000001' },
      userRow: { _id: 'e00000000000000000000001' },
    } as never)
    const pick = (id: string, mentioned: boolean) => ({ id, name: id, nodeType: 'kb', mentioned })
    const { run } = await createPlainFirstTurn({
      req: { headers: {} },
      target: { kind: 'assistant' },
      userId: 'a00000000000000000000001',
      orgId: 'b00000000000000000000001',
      body: { query: 'What changed?', appliedFilters: { kb: [pick('kb-project', false), pick('kb-named', true)] } },
      link: { projectId: 'abcdef0123456789abcdef01', projectVisibility: 'project', project: { _id: 'abcdef0123456789abcdef01' } },
      deps: { appConfig },
    } as never)
    expect(run.sourcesGiven).to.deep.equal({ recordIds: [], unopened: ['kb-named'], complete: true })
  })
})

describe('a first turn in a project', () => {
  afterEach(() => sinon.restore())

  it('stores the id of the project that passed the access check, however the request spelled it', async () => {
    const open = sinon.stub(nonStreaming, 'openConversation').resolves({
      conversation: { _id: 'f00000000000000000000001' },
      userRow: { _id: 'e00000000000000000000001' },
    } as never)
    await createPlainFirstTurn({
      req: { headers: {} },
      target: { kind: 'assistant' },
      userId: 'a00000000000000000000001',
      orgId: 'b00000000000000000000001',
      body: { query: 'What changed?' },
      link: {
        projectId: 'ABCDEF0123456789ABCDEF01',
        projectVisibility: 'project',
        project: { _id: 'abcdef0123456789abcdef01' },
      },
      deps: {},
    } as never)
    expect(open.firstCall.args[0]).to.include({ projectId: 'abcdef0123456789abcdef01', projectVisibility: 'project' })
  })
})
