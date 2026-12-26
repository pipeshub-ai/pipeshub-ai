import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { BadRequestError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { toolsToSave, withVisibleTools } from '../../../../src/modules/projects/utils/project-tools'
import { sourceHandle } from '../../../../src/modules/projects/utils/source-names'

/** An MCP tool's name says which server it comes from, so a project's answer has only those the caller has. */
const appConfig: any = { connectorBackend: 'http://localhost:8088', scopedJwtSecret: 'test-scoped-secret' }
const PROJECT_ID = 'cccccccccccccccccccccccc'
const req = (): any => ({ headers: { authorization: 'Bearer t' }, user: { userId: 'u1', orgId: 'o1' } })
const STORED = ['slack.send', 'mcp_git_list', 'mcp_git_hub_list', 'srv-9:mcp_bens_notes_write']
const HIDDEN = ['mcp_git_hub_list', 'srv-9:mcp_bens_notes_write']

const project = (tools = STORED) => ({ _id: PROJECT_ID, tools })
const standIn = (tool: string) => sourceHandle(appConfig, PROJECT_ID, tool)

/** The caller's servers: `git`, with one tool, and those given. */
const servers = (...more: object[]) =>
  sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
    statusCode: 200,
    data: { instances: [{ _id: 'srv-1', tools: [{ namespacedName: 'mcp_git_list' }] }, ...more] },
  } as never)
const lookupAnswers = (statusCode: number) =>
  sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data: {} } as never)

const shown = async (tools?: string[]) => (await withVisibleTools(appConfig, req(), [project(tools)]))[0]!.tools
const saved = (sent: string[], tools?: string[]) => toolsToSave(appConfig, req(), project(tools), sent)
const refusal = (sent: string[]) => saved(sent).then(() => null, (error: unknown) => error)

describe("a project's tools as the caller sees and saves them", () => {
  afterEach(() => sinon.restore())

  it("sends a stand-in for each tool that is not the caller's, also when the server's name starts like one of theirs", async () => {
    servers()
    expect(await shown()).to.deep.equal(['slack.send', 'mcp_git_list', ...HIDDEN.map(standIn).sort()])
  })

  it('a server with a guessed first word shows nothing, whether or not its tools could be listed', async () => {
    for (const guess of [{ tools: [{ namespacedName: 'mcp_bens_ping' }] }, { tools: [], toolsErrorCode: 'timeout' }]) {
      servers({ _id: 'srv-2', ...guess })
      expect(await shown(['mcp_bens_notes_read'])).to.deep.equal([standIn('mcp_bens_notes_read')])
      sinon.restore()
    }
  })

  it("shows the caller's own by its name alone, and with its own server's id", async () => {
    servers()
    const tools = ['mcp_git_list', 'srv-1:mcp_git_list']
    expect(await shown(tools)).to.deep.equal(tools)
    expect(await shown(['srv-9:mcp_git_list'])).to.deep.equal([standIn('srv-9:mcp_git_list')])
  })

  it('shows no MCP tool when the servers cannot be listed, and asks nothing for a project without one', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').rejects(new Error('down'))
    expect(await shown()).to.deep.equal(['slack.send', ...STORED.slice(1).map(standIn).sort()])
    execute.resetHistory()
    expect(await shown(['slack.send'])).to.deep.equal(['slack.send'])
    expect(execute.called).to.equal(false)
  })

  it("keeps the stored tools the caller can't see, and adds none", async () => {
    servers()
    expect(await saved(['jira.search'])).to.deep.equal(['jira.search', ...HIDDEN])
    // Stored or not, a name the caller can't see changes nothing.
    expect(await saved(['mcp_git_hub_list'])).to.deep.equal(HIDDEN)
    expect(await saved(['mcp_git_hub_other'])).to.deep.equal(HIDDEN)
  })

  it('a list sent back loses nothing, also a tool that was a stand-in when it was read', async () => {
    servers()
    const sent = ['slack.send', ...STORED.slice(1).map(standIn)]
    expect(await saved(sent)).to.have.members(STORED)
  })

  it('counts the tools it keeps for the caller, so the list a read returns can always be sent back', async () => {
    servers()
    const others = (count: number) => Array.from({ length: count }, (_, i) => `jira.tool_${i}`)
    expect(await saved(others(198))).to.have.length(200)
    expect(await refusal(others(199))).to.be.instanceOf(BadRequestError)
  })

  it('refuses the save while the servers cannot be listed', async () => {
    lookupAnswers(503)
    expect(await refusal(['slack.send'])).to.be.instanceOf(ServiceUnavailableError)
    sinon.restore()
    sinon.stub(AIServiceCommand.prototype, 'execute').rejects(new Error('down'))
    expect(await refusal(['slack.send', 'mcp_git_list'])).to.be.instanceOf(ServiceUnavailableError)
  })

  it('refuses a named tool that cannot be placed because a server did not list its tools, the same stored or not', async () => {
    for (const toolsErrorCode of ['timeout', 'error']) {
      servers({ _id: 'srv-2', tools: [], toolsErrorCode })
      for (const guess of ['mcp_git_hub_list', 'mcp_made_up']) {
        expect(await refusal([guess])).to.be.instanceOf(ServiceUnavailableError)
      }
      expect(await saved(['mcp_git_list'])).to.deep.equal(['mcp_git_list', ...HIDDEN])
      sinon.restore()
    }
  })

  describe("with a tool of the caller's personal server that has the same name", () => {
    const mine = { _id: 'srv-mine', scope: 'personal', tools: [{ namespacedName: 'mcp_git_hub_list' }] }

    it('answers as without that server', async () => {
      servers()
      const without = await shown()
      sinon.restore()
      servers(mine)
      expect(await shown()).to.deep.equal(without)
    })

    it("keeps the name for the organization's server when it has the tool too, whichever is listed first", async () => {
      const shared = { _id: 'srv-shared', scope: 'org', tools: [{ namespacedName: 'mcp_git_hub_list' }] }
      for (const listed of [[mine, shared], [shared, mine]]) {
        servers(...listed)
        expect(await saved(['mcp_git_hub_list'], ['mcp_git_hub_list'])).to.deep.equal(['mcp_git_hub_list'])
        sinon.restore()
      }
    })

    it("adds it with its server's id, whether or not the project holds the name, and shows it to its owner alone", async () => {
      servers(mine)
      expect(await saved(['mcp_git_hub_list'], ['slack.send'])).to.deep.equal(['srv-mine:mcp_git_hub_list'])
      expect(await saved(['mcp_git_hub_list'])).to.deep.equal(['srv-mine:mcp_git_hub_list', ...HIDDEN])
      expect(await shown(['srv-mine:mcp_git_hub_list'])).to.deep.equal(['srv-mine:mcp_git_hub_list'])
      expect(await saved([], ['srv-mine:mcp_git_hub_list'])).to.deep.equal([])
      sinon.restore()
      servers()
      expect(await shown(['srv-mine:mcp_git_hub_list'])).to.deep.equal([standIn('srv-mine:mcp_git_hub_list')])
    })
  })

  it("removes a tool that is not the caller's by its stand-in, and only that one, also when nothing can be listed", async () => {
    servers()
    const removed = [standIn('mcp_git_hub_list')]
    expect(await toolsToSave(appConfig, req(), project(), ['slack.send'], removed)).to.deep.equal(['slack.send', HIDDEN[1]])
    sinon.restore()
    lookupAnswers(503)
    expect(await toolsToSave(appConfig, req(), project(), undefined, removed)).to.deep.equal(
      STORED.filter((tool) => tool !== 'mcp_git_hub_list'),
    )
    // The page sends its list too: it names every tool that is left, so nothing has to be listed.
    expect(await toolsToSave(appConfig, req(), project(['mcp_git_hub_list']), [], removed)).to.deep.equal([])
    const rest = ['jira.search', standIn('mcp_git_list')]
    expect(await toolsToSave(appConfig, req(), project(['mcp_git_list', 'mcp_git_hub_list']), rest, removed)).to.deep.equal([
      'jira.search',
      'mcp_git_list',
    ])
    // One left out without its stand-in, or a new one, still needs the list.
    for (const [sent, stored] of [[[], ['mcp_git_list', 'mcp_git_hub_list']], [['mcp_git_list'], ['mcp_git_hub_list']]] as const) {
      const refused = await toolsToSave(appConfig, req(), project([...stored]), [...sent], removed).catch((error: unknown) => error)
      expect(refused).to.be.instanceOf(ServiceUnavailableError)
    }
  })

  it('the last MCP tool can be removed while the servers cannot be listed, and nothing is asked for it', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').rejects(new Error('down'))
    const only = project(['slack.send', HIDDEN[0]!])
    const removed = [standIn(HIDDEN[0]!)]
    expect(await toolsToSave(appConfig, req(), only, ['slack.send'], removed)).to.deep.equal(['slack.send'])
    expect(execute.called).to.equal(false)
  })

  it('with MCP servers switched off, or not allowed to the token, other tools are saved and the MCP ones stay', async () => {
    lookupAnswers(403)
    expect(await saved(['jira.search', ...STORED.slice(1).map(standIn)])).to.deep.equal(['jira.search', ...STORED.slice(1)])
    expect(await refusal(['mcp_git_list'])).to.be.instanceOf(ServiceUnavailableError)
  })
})
