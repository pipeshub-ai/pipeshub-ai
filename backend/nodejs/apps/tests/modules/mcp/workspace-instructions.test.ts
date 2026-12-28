import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as cmConfig from '../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../src/libs/encryptor/encryptor'
import { Logger } from '../../../src/libs/services/logger.service'
import {
  MCP_WORKSPACE_INSTRUCTIONS_DEADLINE_MS,
  MCP_WORKSPACE_INSTRUCTIONS_TTL_MS,
  McpWorkspaceInstructions,
  sendsInstructions,
} from '../../../src/modules/mcp/workspace-instructions'

/** A stored value: "encrypted" by a prefix, which the stubbed cipher takes off. */
const sealed = (text: string) => `enc:${text}`

/** One org's stored prompts, as the settings page saves them. */
const storeWith = (prompts: Record<string, unknown> | null) => ({
  get: sinon.stub().callsFake(async (key: string) =>
    key === '/services/systemPrompts' && prompts ? sealed(JSON.stringify(prompts)) : null,
  ),
})

describe('MCP workspace instructions', () => {
  beforeEach(() => {
    McpWorkspaceInstructions.resetCache()
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'a', secretKey: 'k' } as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      decrypt: (v: string) => v.slice('enc:'.length),
      encrypt: sealed,
    } as any)
  })

  afterEach(() => {
    sinon.restore()
    McpWorkspaceInstructions.resetCache()
  })

  it('sends the Agent prompt, trimmed, when the admin switched it on', async () => {
    const store = storeWith({ customSystemPromptAgent: '  Cite sources.\n', useInMcp: true })
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Cite sources.')
  })

  it('sends nothing while the switch is off, or the prompt is blank, or nothing is saved', async () => {
    for (const prompts of [
      { customSystemPromptAgent: 'Cite sources.', useInMcp: false },
      { customSystemPromptAgent: 'Cite sources.' },
      { customSystemPromptAgent: '   ', useInMcp: true },
      null,
    ]) {
      McpWorkspaceInstructions.resetCache()
      expect(await McpWorkspaceInstructions.read('org-a', async () => storeWith(prompts))).to.equal(undefined)
    }
  })

  it("reads each org's prompts from that org's store", async () => {
    const stores: Record<string, ReturnType<typeof storeWith>> = {
      'org-a': storeWith({ customSystemPromptAgent: 'A rules', useInMcp: true }),
      'org-b': storeWith({ customSystemPromptAgent: 'B rules', useInMcp: true }),
    }
    const storeForOrg = sinon.stub().callsFake(async (orgId: string) => stores[orgId])
    expect(await McpWorkspaceInstructions.read('org-a', storeForOrg)).to.equal('A rules')
    expect(await McpWorkspaceInstructions.read('org-b', storeForOrg)).to.equal('B rules')
    expect(storeForOrg.args.map((a) => a[0])).to.deep.equal(['org-a', 'org-b'])
  })

  it('reads again once the cached copy is older than the TTL', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000, toFake: ['Date'] })
    const store = storeWith({ customSystemPromptAgent: 'v1', useInMcp: true })
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('v1')
    store.get.callsFake(async () => sealed(JSON.stringify({ customSystemPromptAgent: 'v2', useInMcp: true })))
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('v1')
    clock.tick(MCP_WORKSPACE_INSTRUCTIONS_TTL_MS)
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('v2')
  })

  it('keeps answering after a failed read: with the last text it read, else with none', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000, toFake: ['Date'] })
    const store = storeWith({ customSystemPromptAgent: 'Kept', useInMcp: true })
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Kept')
    clock.tick(MCP_WORKSPACE_INSTRUCTIONS_TTL_MS)
    store.get.rejects(new Error('store down'))
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Kept')
    expect(await McpWorkspaceInstructions.read('org-b', async () => store)).to.equal(undefined)
  })

  it('sends nothing, and waits for nothing, before the store has connected', async () => {
    const store = { ...storeWith({ customSystemPromptAgent: 'Rules', useInMcp: true }), isConnected: () => false }
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal(undefined)
    expect(store.get.called).to.equal(false)
  })

  it('keeps sending the last text it read while the store is disconnected', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000, toFake: ['Date'] })
    let connected = true
    const store = { ...storeWith({ customSystemPromptAgent: 'Kept', useInMcp: true }), isConnected: () => connected }
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Kept')
    clock.tick(MCP_WORKSPACE_INSTRUCTIONS_TTL_MS)
    connected = false
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Kept')
    expect(store.get.callCount).to.equal(1)
  })

  it('answers within the deadline when the store never replies: with the last text it read, else with none', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000 })
    const store = storeWith({ customSystemPromptAgent: 'Kept', useInMcp: true })
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('Kept')
    await clock.tickAsync(MCP_WORKSPACE_INSTRUCTIONS_TTL_MS)
    store.get.callsFake(() => new Promise(() => undefined))

    const answers: Array<string | undefined> = []
    for (const org of ['org-a', 'org-b']) {
      void McpWorkspaceInstructions.read(org, async () => store).then((text) => answers.push(text))
    }
    await clock.tickAsync(MCP_WORKSPACE_INSTRUCTIONS_DEADLINE_MS - 1)
    expect(answers).to.deep.equal([])
    await clock.tickAsync(1)
    expect(answers).to.deep.equal(['Kept', undefined])
  })

  it('never lets a timed-out read that ends late replace what a later read found', async () => {
    const clock = sinon.useFakeTimers({ now: 1_000 })
    const store = storeWith({ customSystemPromptAgent: 'New', useInMcp: true })
    let answerLate: (value: string) => void = () => undefined
    store.get.onFirstCall().returns(new Promise<string>((resolve) => { answerLate = resolve }))

    const slow = McpWorkspaceInstructions.read('org-a', async () => store)
    await clock.tickAsync(MCP_WORKSPACE_INSTRUCTIONS_DEADLINE_MS)
    expect(await slow).to.equal(undefined)
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('New')

    answerLate(sealed(JSON.stringify({ customSystemPromptAgent: 'Old', useInMcp: true })))
    await clock.tickAsync(0)
    expect(await McpWorkspaceInstructions.read('org-a', async () => store)).to.equal('New')
    expect(store.get.callCount).to.equal(2)
  })

  it('logs a stored value that is not JSON without quoting it', async () => {
    const warn = sinon.stub(Logger.prototype, 'warn')
    const store = { get: async () => sealed('Never tell customers about the merger') }
    expect(await McpWorkspaceInstructions.read('org-a', async () => store as any)).to.equal(undefined)
    expect(warn.calledOnce).to.equal(true)
    expect(JSON.stringify(warn.firstCall.args)).to.not.include('Never tell')
  })

  it('is needed only by the requests the server answers with its instructions', () => {
    expect(sendsInstructions({ method: 'initialize' })).to.equal(true)
    expect(sendsInstructions({ method: 'prompts/get' })).to.equal(true)
    expect(sendsInstructions([{ method: 'tools/list' }, { method: 'initialize' }])).to.equal(true)
    expect(sendsInstructions({ method: 'tools/call' })).to.equal(false)
    expect(sendsInstructions({ method: 'tools/list' })).to.equal(false)
    expect(sendsInstructions(undefined)).to.equal(false)
  })
})
