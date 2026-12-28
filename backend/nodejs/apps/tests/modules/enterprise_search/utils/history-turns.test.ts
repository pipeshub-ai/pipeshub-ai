import fs from 'fs'
import path from 'path'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  formatPreviousConversations,
  historyTurns,
} from '../../../../src/modules/enterprise_search/utils/utils'
import { IMessage, IMessagePart } from '../../../../src/modules/enterprise_search/types/conversation.interfaces'
import { NO_RECORD_OPTIONS } from '../../../../src/libs/utils/card-options-access'
import { answersOnlyTurns } from '../../../../src/modules/enterprise_search/utils/earlier-turns'
import { asHistory, harnessLedgerAfter } from '../../../../src/libs/repositories/agent-harness/history-source/mongo'
import { EMPTY_LEDGER, planSessionImport } from '../../../../src/modules/agent-harness/domain/session-import'
import { projectHistoryTurns, withoutSandboxCommands } from '../../../../src/modules/agent-harness/domain/session-audience'
import { STEERED_SCENARIOS } from '../../../contracts/support/durable'
import { GOLDEN_DIR } from '../../../contracts/support/golden'
import { persistedRun } from '../../../contracts/support/surfaces'

/**
 * The history a later turn sends the model (`previousConversations`), for a
 * conversation a durable run steered (P1b T3, MG-3b): legacy continues it with
 * each steering message the run took as a user turn where it took it.
 */

type OracleToolResult = { tool_name?: string } & Record<string, unknown>

/** main's ask_user_question rows for a bot turn (#3592), frozen as the oracle reads them. */
const askRows = (msg: IMessage | undefined): OracleToolResult[] =>
  (msg?.tools ?? [])
    .filter((tool) => tool.toolName.includes('ask_user_question') && tool.toolResult)
    .map((tool) => ({
      tool_id: 'ask_user_question',
      tool_name: tool.toolName.includes('internaltools') ? tool.toolName : 'internaltools__ask_user_question',
      result: typeof tool.toolResult === 'string' ? tool.toolResult : JSON.stringify(tool.toolResult),
      status: 'success',
    }))

const askRowsForTurn = (messages: IMessage[], botIndex: number): OracleToolResult[] => {
  const own = askRows(messages[botIndex])
  if (own.length) return own
  let trailing: OracleToolResult[] = []
  for (let j = botIndex + 1; j < messages.length; j++) {
    if (messages[j]?.messageType !== 'tool_call') break
    const rows = askRows(messages[j])
    if (rows.length) trailing = rows
  }
  if (trailing.length) return trailing
  return messages[botIndex - 1]?.messageType === 'tool_call' ? askRows(messages[botIndex - 1]) : []
}

/** A question call's own preview, when it holds the whole card (`{questions: [...]}`). */
const previewCard = (part: IMessagePart): string | undefined => {
  if (!part.toolName?.includes('ask_user_question') || !part.resultPreview) return undefined
  try {
    const value = JSON.parse(part.resultPreview) as { questions?: unknown }
    return Array.isArray(value?.questions) ? part.resultPreview : undefined
  } catch {
    return undefined
  }
}

/**
 * `formatPreviousConversations` before T3 (with main's #3592 ask_user_question
 * rows), the oracle for every message without steering. Since replies are
 * matched to their card by ids, a question call's row carries the card itself
 * as its result: the saved one, else the call's own preview when it is whole.
 */
const turnsBeforeT3 = (messages: IMessage[]) =>
  messages
    .map((msg, index) => ({ msg, index }))
    .filter(({ msg }) => msg.messageType !== 'error' && msg.messageType !== 'tool_call')
    .map(({ msg, index }) => {
      const partResults: OracleToolResult[] =
        msg.messageType === 'bot_response'
          ? (msg.parts ?? [])
              .filter((part) => part.type === 'tool_call' && part.toolName)
              .map((part) => {
                let args: Record<string, unknown> | undefined
                try {
                  const parsed = JSON.parse(part.args ?? '')
                  if (parsed && typeof parsed === 'object') args = parsed as Record<string, unknown>
                } catch {
                  args = undefined
                }
                return {
                  tool_id: part.toolCallId,
                  tool_name: part.toolName,
                  ...(args && { args }),
                  result: previewCard(part) ?? (part.resultSummary || part.resultPreview || ''),
                  ...(part.resultSummary && { result_summary: part.resultSummary }),
                  status: part.status === 'failed' ? 'error' : 'success',
                  ...(part.artifactId && { artifact_id: part.artifactId }),
                }
              })
          : []
      const saved = msg.messageType === 'bot_response' ? askRowsForTurn(messages, index) : []
      const lastAsk = partResults.map((row) => row.tool_name?.includes('ask_user_question') === true).lastIndexOf(true)
      const toolResults =
        msg.messageType !== 'bot_response'
          ? partResults
          : lastAsk < 0
            ? [...partResults, ...saved]
            : partResults.map((row, i) =>
                i === lastAsk && saved.length > 0 ? { ...row, result: saved[saved.length - 1]?.result } : row,
              )
      return {
        content: msg.content,
        role: msg.messageType,
        ...(msg.attachments && msg.attachments.length > 0 && { attachments: msg.attachments }),
        ...(msg.referenceData && msg.referenceData.length > 0 && { referenceData: msg.referenceData }),
        ...(toolResults.length > 0 && { tool_results: toolResults }),
        // Main's additions to every history turn since: a stopped reply says so, and an answer names its model.
        ...(msg.messageType === 'bot_response' && msg.status === 'stopped' && { status: 'stopped' }),
        ...(msg.messageType === 'bot_response' &&
          msg.modelInfo?.modelKey && {
            modelKey: msg.modelInfo.modelKey,
            modelName: msg.modelInfo.modelName,
            ...(msg.modelInfo.reasoningEffort && { reasoningEffort: msg.modelInfo.reasoningEffort }),
            ...(msg.modelInfo.modelNote && { modelNote: msg.modelInfo.modelNote }),
          }),
      }
    })

/** Main's failed-turn marker: an error row with no answer after it, while its question is open, is a failed answer. */
const answerFollowsAt = (messages: IMessage[], index: number): boolean => {
  for (const msg of messages.slice(index + 1)) {
    if (msg.messageType === 'bot_response') return true
    if (msg.messageType === 'user_query') return false
  }
  return false
}
const beforeT3 = (messages: IMessage[]) => {
  const turns = turnsBeforeT3(messages)
  const out: Array<Record<string, unknown>> = []
  let next = 0
  let questionOpen = false
  messages.forEach((msg, index) => {
    if (msg.messageType === 'tool_call') return
    if (msg.messageType === 'error') {
      if (questionOpen && !answerFollowsAt(messages, index)) {
        out.push({ role: 'bot_response', content: '', status: 'failed' })
        questionOpen = false
      }
      return
    }
    if (msg.messageType === 'user_query') questionOpen = true
    if (msg.messageType === 'bot_response') questionOpen = false
    out.push(turns[next++] as Record<string, unknown>)
  })
  return out
}

const tool = (id: string, extra: Partial<IMessagePart> = {}): IMessagePart => ({
  type: 'tool_call',
  toolCallId: id,
  toolName: `docs__${id}`,
  args: JSON.stringify({ q: id }),
  status: 'completed',
  resultPreview: `${id} preview`,
  resultSummary: `${id} summary`,
  ...extra,
})

const input = (content: string, messageSeq: number, consumed?: false): IMessagePart => ({
  type: 'user_input',
  content,
  messageSeq,
  ...(consumed === false ? { consumed } : {}),
})

const answer = (parts: IMessagePart[], extra: Partial<IMessage> = {}): IMessage => ({
  messageType: 'bot_response',
  content: 'The final answer.',
  parts,
  ...extra,
})

describe('history turns: a durable answer steered while it ran (MG-3b)', () => {
  afterEach(() => sinon.restore())

  it('every legacy golden transcript formats exactly as before T3', () => {
    const files = fs.readdirSync(GOLDEN_DIR).filter((file) => file.endsWith('.transcript.json'))
    expect(files.length).to.be.greaterThan(10)
    // Each entry also carries the seal of the row it came from (`_ref`, the version of its text `_ver`, `_pub`): what the
    // new answer's label names. Without it, every entry is as before T3; with it, each names a row of the transcript.
    const SEAL = new Set(['_ref', '_ver', '_pub'])
    const withoutSeal = (turn: Record<string, unknown>): Record<string, unknown> =>
      Object.fromEntries(Object.entries(turn).filter(([key]) => !SEAL.has(key)))
    for (const file of files) {
      const { messages } = JSON.parse(fs.readFileSync(path.join(GOLDEN_DIR, file), 'utf8')) as {
        messages: IMessage[]
      }
      const turns = formatPreviousConversations(messages, NO_RECORD_OPTIONS) as unknown as Array<Record<string, unknown>>
      expect(turns.map(withoutSeal), file).to.deep.equal(beforeT3(messages))
      const rows = new Set(messages.map((m) => String((m as { _id?: unknown })._id)))
      for (const turn of turns.filter((t) => '_ref' in t)) expect(rows.has(String(turn._ref)), `${file}: a sealed row`).to.equal(true)
    }
  })

  it('messages without a taken steering message format exactly as before T3', () => {
    const messages: IMessage[] = [
      { messageType: 'user_query', content: 'q1', attachments: [{ recordId: 'r1', recordName: 'a.pdf' }] as never },
      answer([{ type: 'text', content: 'narration' }, tool('a'), { type: 'text', content: 'The final answer.', isFinal: true } as IMessagePart], {
        referenceData: [{ name: 'Doc', key: 'k' }] as never,
      }),
      { messageType: 'error', content: 'failed' },
      { messageType: 'tool_call', content: '', tools: [{ toolName: 'ask_user_question' }] as never },
      answer([tool('b'), input('never taken', 1, false)]),
      { messageType: 'feedback', content: 'thumbs' },
      answer([tool('c', { status: 'failed', resultSummary: undefined, artifactId: 'art-1' })]),
    ]
    expect(formatPreviousConversations(messages, NO_RECORD_OPTIONS)).to.deep.equal(beforeT3(messages))
  })

  it('a message taken after a tool call is a user turn between the tool calls before and after it', () => {
    const turns = historyTurns(
      answer([{ type: 'text', content: '' }, tool('a'), input('Add Q4 too', 1), { type: 'text', content: '' }, tool('b'), { type: 'text', content: 'The final answer.', isFinal: true } as IMessagePart]),
      NO_RECORD_OPTIONS,
    )
    expect(turns.map((t) => [t.role, t.content, (t.tool_results ?? []).map((r) => r.tool_id)])).to.deep.equal([
      ['bot_response', '', ['a']],
      ['user_query', 'Add Q4 too', []],
      ['bot_response', 'The final answer.', ['b']],
    ])
  })

  it('an answer the model gave before a message it then took is kept; narration before a tool call is not', () => {
    const turns = historyTurns(
      answer([
        { type: 'text', content: 'You get 25 days.' },
        input('And sick leave?', 1),
        { type: 'text', content: 'Looking it up' },
        tool('a'),
        input('Only this year', 2),
        { type: 'text', content: 'The final answer.', isFinal: true } as IMessagePart,
      ]),
      NO_RECORD_OPTIONS,
    )
    expect(turns.map((t) => [t.role, t.content])).to.deep.equal([
      ['bot_response', 'You get 25 days.'],
      ['user_query', 'And sick leave?'],
      ['bot_response', ''],
      ['user_query', 'Only this year'],
      ['bot_response', 'The final answer.'],
    ])
  })

  it("a copy of someone else's answer gives the model its last reply alone until it is judged for its reader, and all of it then", () => {
    const copy = (mark: object) =>
      answer([
        { type: 'text', content: 'THE STORY' } as IMessagePart,
        { ...input('Shorter.', 1), ...mark },
        { type: 'text', content: 'The final answer.', isFinal: true } as IMessagePart,
      ])
    const whole = [['bot_response', 'THE STORY'], ['user_query', 'Shorter.'], ['bot_response', 'The final answer.']]
    const said = (turns: ReturnType<typeof historyTurns>) => turns.map((t) => [t.role, t.content])
    expect(said(historyTurns(copy({ askedBy: 'someone' }), NO_RECORD_OPTIONS))).to.deep.equal([whole[2]])
    for (const mark of [{ askedByOther: true }, { askedByOther: false }]) expect(said(historyTurns(copy(mark), NO_RECORD_OPTIONS))).to.deep.equal(whole)
    // A durable run's import: the admission's own check stands for the judgement.
    expect(said(asHistory({ ...copy({ askedBy: 'someone' }), seq: 1 } as never).turns as never)).to.deep.equal(whole)
  })

  it('a message taken before the first model call, or two at one boundary, are consecutive user turns', () => {
    const turns = historyTurns(answer([input('first', 1), input('second', 2), { type: 'text', content: 'The final answer.', isFinal: true } as IMessagePart]), NO_RECORD_OPTIONS)
    expect(turns.map((t) => [t.role, t.content])).to.deep.equal([
      ['user_query', 'first'],
      ['user_query', 'second'],
      ['bot_response', 'The final answer.'],
    ])
  })

  it('a message the run never took is left out; the rest of the answer is unchanged', () => {
    const parts = [tool('a'), input('taken', 1), tool('b'), input('untaken', 2, false)]
    const turns = historyTurns(answer(parts, { referenceData: [{ name: 'Doc', key: 'k' }] as never }), NO_RECORD_OPTIONS)
    expect(turns.map((t) => t.content)).to.not.include('untaken')
    const last = turns[turns.length - 1]!
    expect(last.referenceData).to.deep.equal([{ name: 'Doc', key: 'k' }])
    expect((last.tool_results ?? []).map((r) => r.tool_id)).to.deep.equal(['b'])
    expect(turns[0]).to.not.have.property('referenceData')
  })

  for (const [scenario, text] of Object.entries(STEERED_SCENARIOS)) {
    it(`${scenario}: the saved conversation continues on legacy with the message where the run took it`, async () => {
      const { run, store } = await persistedRun(scenario)
      const history = formatPreviousConversations(store.messagesOf(run.sessionId) as unknown as IMessage[], NO_RECORD_OPTIONS)
      const roles = history.map((turn) => turn.role)
      expect(roles[0]).to.equal('user_query')
      const at = history.findIndex((turn) => turn.content === text)
      expect(at, 'the steering message is a user turn').to.be.greaterThan(1)
      expect(roles[at]).to.equal('user_query')
      expect(roles[at - 1], 'what the run did before taking it').to.equal('bot_response')
      expect(roles.slice(at + 1)).to.deep.equal(['bot_response'])
    })
  }
})

describe('history turns: an answer removed because a file it used was deleted', () => {
  // As the redaction leaves it (`rowWithoutRecords`): no text, no tool results or references, `sourceRemoved: true`.
  const removed = (over: Partial<IMessage> = {}): IMessage =>
    ({
      _id: 'a1',
      messageType: 'bot_response',
      content: '',
      sourceRemoved: true,
      parts: [{ type: 'tool_call', toolCallId: 't1', toolName: 'docs__search', status: 'completed' }, { type: 'text', content: '' }],
      ...over,
    }) as unknown as IMessage
  const asked = { _id: 'q1', messageType: 'user_query', content: 'What do the 2027 bands say?' } as unknown as IMessage
  const next = [
    { _id: 'q2', messageType: 'user_query', content: 'And the review date?' },
    { _id: 'a2', messageType: 'bot_response', content: 'March 3.' },
  ] as unknown as IMessage[]
  const removedTurn = (turns: ReadonlyArray<Record<string, unknown>>) => turns.find((t) => t['status'] === 'source_removed')

  it('classic, follow-up, regenerate and non-streaming chat (formatPreviousConversations): a marked turn with no content', () => {
    const turns = formatPreviousConversations([asked, removed(), ...next], NO_RECORD_OPTIONS)
    expect(turns.map((t) => [t.role, t.content, t.status])).to.deep.equal([
      ['user_query', 'What do the 2027 bands say?', undefined],
      ['bot_response', '', 'source_removed'],
      ['user_query', 'And the review date?', undefined],
      ['bot_response', 'March 3.', undefined],
    ])
    expect(removedTurn(turns)).to.not.have.property('tool_results')
    expect(removedTurn(turns)).to.not.have.property('referenceData')
  })

  it('is marked over a stopped status, and never sends text that reached the row', () => {
    const turns = historyTurns(removed({ status: 'stopped', content: 'Band 3 starts at' }), NO_RECORD_OPTIONS)
    expect(turns).to.deep.equal([{ content: '', role: 'bot_response', status: 'source_removed' }])
  })

  it('a steered answer: its last segment is the marked turn, the steering message stays', () => {
    const turns = historyTurns(
      removed({
        parts: [
          { type: 'text', content: '' },
          { type: 'user_input', content: 'and Q3?', messageSeq: 1, consumed: true },
          { type: 'text', content: '', isFinal: true },
        ] as IMessagePart[],
      }),
      NO_RECORD_OPTIONS,
    )
    expect(turns.map((t) => [t.role, t.content, t.status])).to.deep.equal([
      ['user_query', 'and Q3?', undefined],
      ['bot_response', '', 'source_removed'],
    ])
  })

  it('a steered answer gives a later one no steps, those before the added message included', () => {
    const turns = historyTurns(
      removed({
        parts: [
          { type: 'tool_call', toolCallId: 't1', toolName: 'docs__search', status: 'completed', artifactId: 'art-1' },
          { type: 'user_input', content: 'and Q3?', messageSeq: 1, consumed: true },
          { type: 'text', content: '', isFinal: true },
        ] as IMessagePart[],
      }),
      NO_RECORD_OPTIONS,
    )
    expect(turns).to.deep.equal([
      { content: 'and Q3?', role: 'user_query' },
      { content: '', role: 'bot_response', status: 'source_removed' },
    ])
  })

  it('a row the reader check withheld keeps its mark', () => {
    const turns = formatPreviousConversations([asked, removed({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } } as Partial<IMessage>)], NO_RECORD_OPTIONS)
    expect(removedTurn(turns)).to.include({ content: '', status: 'source_removed' })
  })

  it('the agent harness admission (asHistory, then the sender projection and answers-only): the mark survives', () => {
    const imported = [asked, removed(), ...next].flatMap((m, i) => asHistory({ ...m, seq: i + 1 } as IMessage & { seq: number }).turns)
    expect(removedTurn(imported)).to.include({ content: '', status: 'source_removed' })
    const projected = answersOnlyTurns(projectHistoryTurns(withoutSandboxCommands(imported), '', ''))
    expect(removedTurn(projected)).to.include({ content: '', status: 'source_removed' })
  })

  describe('an answer that kept no whole list of what its run read', () => {
    const FOUND = 'What the search returned.'
    const steps = (toolName: string) =>
      [{ type: 'tool_call', toolCallId: 't1', toolName, status: 'completed', resultPreview: FOUND }, { type: 'text', content: 'It is so.' }] as IMessagePart[]
    const said = (over: Record<string, unknown>) =>
      ({ _id: 'a1', seq: 2, messageType: 'bot_response', content: 'It is so.', citations: [], ...over }) as unknown as IMessage & { seq: number }

    it('goes to the agent harness as its text, without what its steps returned; one with a list goes whole', () => {
      for (const over of [{}, { sourcesRead: { recordIds: [], complete: false } }, { sourcesGiven: { recordIds: [], complete: true } }]) {
        const given = asHistory(said({ ...over, parts: steps('knowledgegraph__search'), referenceData: [{ name: FOUND }] }))
        expect(given.unlisted, JSON.stringify(over)).to.equal(true)
        expect(given.turns).to.have.length(1)
        expect(given.turns[0]).to.deep.include({ role: 'bot_response', content: 'It is so.' })
        expect(JSON.stringify(given.turns)).to.not.include(FOUND)
      }
      for (const over of [
        { sourcesRead: { recordIds: ['rec-1'], complete: true }, parts: steps('knowledgegraph__search') },
        { label: { complete: true, sources: [] }, parts: steps('knowledgegraph__search') },
        { parts: steps('web_search') },
      ]) {
        const given = asHistory(said(over))
        expect(given).to.not.have.property('unlisted')
        expect(JSON.stringify(given.turns), JSON.stringify(over)).to.include(FOUND)
      }
    })

    it('a chat the harness wrote it in is imported once without them, and is then up to date', () => {
      const rows = [{ ...asked, seq: 1 } as IMessage & { seq: number }, said({ parts: steps('jira__search') })]
      const written = harnessLedgerAfter(EMPTY_LEDGER, 0, rows)
      const history = { messages: rows.map((row) => asHistory(row)), lastSeq: 2, ledger: written }
      const { plan, ledger } = planSessionImport(history, true)
      expect(plan?.replacesHistory).to.equal(true)
      expect(plan?.turns.map((t) => t.content)).to.deep.equal([asked.content, 'It is so.'])
      expect(JSON.stringify(plan)).to.not.include(FOUND)
      expect(planSessionImport({ ...history, ledger }, true).plan).to.equal(null)
    })
  })

  it('an answer no redaction removed carries no mark', () => {
    expect(formatPreviousConversations([asked, ...next], NO_RECORD_OPTIONS).some((t) => t.status === 'source_removed')).to.equal(false)
    expect(historyTurns({ messageType: 'bot_response', content: 'a', sourceRemoved: { scope: 'whole' } } as unknown as IMessage, NO_RECORD_OPTIONS)[0]).to.not.have.property('status')
  })
})
