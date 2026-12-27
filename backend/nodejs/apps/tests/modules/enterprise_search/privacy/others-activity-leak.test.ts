import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { createCompareBranch, copySessionUpToMessage as copyUnbound } from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { InMemoryChatStore, oid } from '../controller/chat-test-harness'
import { withoutOthersSteps } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { asRequestUser } from '../../../helpers/request-org-context'
import { frameFor, type AudienceContext } from '../../../../src/modules/agent-harness/projection/audiences'
import { AGUI } from '../../../../src/modules/agent-harness/projection/frames'

/**
 * Another person's answer reaches a reader as its text alone: never its steps (reasoning, tool calls, tool output),
 * which can name records the reader cannot open. Here Bob's answer cites `rec-R`, which everyone can open, while its
 * steps read `SECRET-PAYROLL.xlsx`, which only Bob can.
 */
const SECRET = 'SECRET-PAYROLL.xlsx'
const copySessionUpToMessage = ((...args: Parameters<typeof copyUnbound>) =>
  asRequestUser({ orgId: args[3] }, () => copyUnbound(...args))) as typeof copyUnbound

const direct = (records: string[]) => ({ records, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] })

/** Bob's answer as the classic loop stores it in a group chat: `requestedBy`, no `senderId`, with its steps. */
const bobsAnswer = (bob: unknown, tool = 'knowledgegraph__fetch_record') => {
  const content = 'R says revenue grew.'
  const parts = [
    { type: 'reasoning', content: `I should open ${SECRET}` },
    { type: 'tool_call', toolName: tool, args: { name: SECRET }, resultSummary: `${SECRET}: CEO salary 900k` },
    { type: 'text', content, isFinal: true },
  ]
  const ver = String(oid())
  return {
    messageType: 'bot_response',
    requestedBy: bob,
    content,
    parts,
    reasoning: [{ content: `thinking about ${SECRET}` }],
    tools: [{ toolName: tool, args: { name: SECRET }, result: `${SECRET}: CEO salary 900k` }],
    labelVer: ver,
    provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct: direct(['rec-R']), parents: [], complete: true, tagset: 1, pub: false },
  }
}

describe("another person's activity never reaches a reader", () => {
  beforeEach(() => {
    configureVisibility({
      labelRule: async () => true,
      // Everyone opens rec-R; nobody but Bob opens the secret (which no label names anyway).
      readable: async (_who, ids) => ({ readable: new Set(ids.filter((id) => id === 'rec-R')), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    })
  })
  afterEach(() => {
    resetVisibility()
    sinon.restore()
  })

  it("a fork of the room carries Bob's answer text but none of his steps into the forker's own chat", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const bob = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
    store.addMessage(source, { messageType: 'user_query', content: 'What does R say?', authorUserId: bob })
    store.addMessage(source, { messageType: 'tool_call', requestedBy: bob, content: `${SECRET}: CEO salary 900k`, tools: [{ toolName: 'read_file', args: { name: SECRET } }] } as never)
    const at = store.addMessage(source, bobsAnswer(bob) as never)

    const result = await copySessionUpToMessage(source, String(at._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copied = store.messagesOf(result.conversation._id)
    const answer = copied.find((m) => m.messageType === 'bot_response')
    expect(answer, 'the answer text is copied').to.exist
    expect(JSON.stringify(answer)).to.include('R says revenue grew.')
    expect(copied.filter((m) => JSON.stringify(m).includes(SECRET)).map((m) => m.messageType)).to.deep.equal([])
  })

  it("a fork leaves out an answer of Bob's made with a tool whose results nothing lists", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const bob = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
    store.addMessage(source, { messageType: 'user_query', content: 'What does R say?', authorUserId: bob })
    store.addMessage(source, { messageType: 'tool_call', requestedBy: bob, content: `${SECRET}: CEO salary 900k`, tools: [{ toolName: 'read_file', args: { name: SECRET } }] } as never)
    const at = store.addMessage(source, bobsAnswer(bob, 'read_file') as never)

    const result = await copySessionUpToMessage(source, String(at._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copied = store.messagesOf(result.conversation._id)
    expect(JSON.stringify(copied)).to.not.include('R says revenue grew.')
    expect(JSON.stringify(copied)).to.not.include(SECRET)
  })

  it("a Compare branch of the owner's chat carries Bob's answer text but none of his steps", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const bob = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
    store.addMessage(source, { messageType: 'user_query', content: 'What does R say?', authorUserId: bob })
    store.addMessage(source, { messageType: 'tool_call', requestedBy: bob, content: `${SECRET}: CEO salary 900k`, tools: [{ toolName: 'read_file', args: { name: SECRET } }] } as never)
    store.addMessage(source, bobsAnswer(bob) as never)
    const q = store.addMessage(source, { messageType: 'user_query', content: 'And now?', authorUserId: owner })

    const result = await asRequestUser({ orgId: String(orgId) }, () =>
      createCompareBranch(source as never, { _id: String(q._id), seq: (q as unknown as { seq: number }).seq }, String(owner), String(orgId)),
    )

    const copied = store.messagesOf(result.conversation._id)
    expect(JSON.stringify(copied)).to.include('R says revenue grew.')
    expect(copied.filter((m) => JSON.stringify(m).includes(SECRET)).map((m) => m.messageType)).to.deep.equal([])
  })

  it("Bob's sub-agent starts on the live stream of another viewer without the task Bob's run gave it", () => {
    const context: AudienceContext = {
      checkedCitations: () => ({ citations: (c: unknown) => c, messages: <T>(m: T) => m }) as never,
      checkedArtifacts: () => ({}) as never,
      answer: () => 'undecided',
      asksUser: () => false,
    }
    const started = {
      type: AGUI.RUN_STARTED,
      threadId: 'chat-1',
      runId: 'child-1',
      parentRunId: 'run-1',
      model: { provider: 'p', model: 'm' },
      goal: `Summarise ${SECRET}`,
      codeTaskGoal: `Parse ${SECRET}`,
      codeTaskHandoff: `Notes on ${SECRET}`,
    }
    const shown = frameFor('shared', started as never, context)
    expect(JSON.stringify(shown)).to.not.include(SECRET)
    // The run's own start still reaches the viewer: they see that an answer is being written.
    expect(frameFor('shared', { type: AGUI.RUN_STARTED, threadId: 'chat-1', runId: 'run-1' } as never, context)).to.deep.include({ runId: 'run-1' })
  })

  it("Bob's saved answer keeps its job card for another reader, without the task his run gave the job", () => {
    const job = {
      type: 'sub_agent',
      runId: 'child-1',
      parentRunId: 'run-1',
      roleName: 'pipeshub-subagent-general',
      status: 'completed',
      goal: `Summarise ${SECRET}`,
      codeTaskGoal: `Parse ${SECRET}`,
      codeTaskHandoff: { summary: `Notes on ${SECRET}` },
      parts: [{ type: 'tool_call', resultSummary: SECRET }],
    }
    const stored = { messageType: 'bot_response', content: 'Done.', parts: [job, { type: 'text', content: 'Done.', isFinal: true }] }
    const view = withoutOthersSteps({ ...stored }, 'bot_response', stored)
    expect(JSON.stringify(view)).to.not.include(SECRET)
    expect(view.parts).to.deep.include({ type: 'sub_agent', runId: 'child-1', parentRunId: 'run-1', roleName: 'pipeshub-subagent-general', status: 'completed', parts: [] })
    expect(view).to.include({ activityWithheld: true })
  })
})
