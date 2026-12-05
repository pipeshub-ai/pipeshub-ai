import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as nonStreaming from '../../../../src/modules/enterprise_search/utils/non-streaming-chat'
import { createPlainFirstTurn } from '../../../../src/modules/enterprise_search/utils/first-turn'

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
    } as never)
    expect(open.firstCall.args[0]).to.include({ projectId: 'abcdef0123456789abcdef01', projectVisibility: 'project' })
  })
})
