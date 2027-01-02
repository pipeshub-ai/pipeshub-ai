import { expect } from 'chai'
import { readFileSync, readdirSync } from 'fs'
import { relative, resolve } from 'path'
import {
  validateScopes,
  getScopesGroupedByCategoryForRole,
  getScopeDefinition,
  getAllScopesGroupedByCategory,
  isValidScope,
  OAuthScopes,
  ScopeCategories,
  DefaultMcpScopes,
  McpScopesVersions,
  AgentMcpScopes,
  McpToolScopes,
  mcpDiscoveryScopes,
  AdminOnlyScopes,
  getAllowedScopeNamesForRole,
  RetiredTokenScopes,
} from '../../../../src/modules/oauth_provider/config/scopes.config'
import { OAuthScopeNames } from '../../../../src/libs/enums/oauth-scopes.enum'
import { DASHBOARDS_AVAILABLE } from '../../../../src/modules/dashboards/availability'

describe('oauth_provider/config/scopes.config - coverage', () => {
  it('validateScopes marks unknown scopes invalid', () => {
    const result = validateScopes(['openid', 'not-a-real-scope'])
    expect(result.valid).to.be.false
    expect(result.invalid).to.include('not-a-real-scope')
  })

  // No /mcp tool lists user groups, so discovery does not ask for
  // usergroup:read. The cap keeps it, so a client registered with it is not
  // refused when it asks again, and its tokens keep working.
  it('DefaultMcpScopes keeps usergroup:read and grants nothing admin-only, though discovery leaves it out', () => {
    expect(DefaultMcpScopes).to.include('usergroup:read')
    expect(McpToolScopes).to.not.include('usergroup:read')
    expect(mcpDiscoveryScopes(DefaultMcpScopes)).to.not.include('usergroup:read')
    expect(DefaultMcpScopes.filter((s) => AdminOnlyScopes.has(s))).to.deep.equal([])
    expect(DefaultMcpScopes.every((s) => isValidScope(s))).to.be.true
  })

  // The code-graph routes and MCP code tools need code:read; the stock presets
  // grant it so new PATs and agent logins reach them without extra setup.
  it('code:read is in the stock presets and open to non-admins', () => {
    expect(DefaultMcpScopes).to.include('code:read')
    expect(AgentMcpScopes).to.include('code:read')
    expect(getAllowedScopeNamesForRole(false)).to.include('code:read')
  })

  // The MCP write tools create collections and upload into them. The agent
  // preset grants that, never delete; and every preset scope must also be in
  // the stock MCP_SCOPES, or Dynamic Client Registration with the default
  // scope set fails with "scope is not in MCP_SCOPES".
  it('the agent preset can create and upload, not delete, and stays inside MCP_SCOPES', () => {
    expect(AgentMcpScopes).to.include.members(['kb:write', 'kb:upload'])
    expect(AgentMcpScopes).to.not.include('kb:delete')
    // code:write is the one opt-in scope in the preset; Dynamic Client Registration cuts the preset to MCP_SCOPES instead of failing on it.
    expect(DefaultMcpScopes).to.include.members(AgentMcpScopes.filter((s) => s !== 'code:write'))
    expect(getAllowedScopeNamesForRole(false)).to.include.members(['kb:write', 'kb:upload'])
  })

  it('the agent preset can add a web source: create a connector and start its sync, not delete it', () => {
    const webSource = ['connector:write', 'connector:sync']
    expect(AgentMcpScopes).to.include.members(webSource)
    expect(AgentMcpScopes).to.not.include('connector:delete')
    expect(McpToolScopes).to.include.members(webSource)
    expect(getAllowedScopeNamesForRole(false)).to.include.members(webSource)
  })

  // The first-run script mints the agent token with its own copy of the
  // preset; when the preset grew, that copy was missed twice.
  it('the first-run bootstrap mints exactly the agent preset', () => {
    const script = readFileSync(
      resolve(process.cwd(), '../../../deployment/docker-compose/bootstrap-first-run.sh'),
      'utf8',
    )
    const line = script.split('\n').find((l) => l.startsWith('AGENT_SCOPES=')) ?? ''
    const minted = JSON.parse(line.slice(line.indexOf("'") + 1, line.lastIndexOf("'")))
    // code:write (pushing a local repository) is opt-in: a token minted here must work under the stock MCP_SCOPES, which lack it.
    expect([...minted].sort()).to.deep.equal(AgentMcpScopes.filter((s) => s !== 'code:write').sort())
  })

  // Operators copy this list when they mint the token by hand.
  it('BOOTSTRAP.md lists exactly the agent preset', () => {
    const doc = readFileSync(
      resolve(process.cwd(), '../../../deployment/docker-compose/BOOTSTRAP.md'),
      'utf8',
    )
    const listed = doc.split('PAT scopes the script mints')[1]?.split('```')[1] ?? ''
    expect(listed.trim().split('\n').sort()).to.deep.equal(AgentMcpScopes.filter((s) => s !== 'code:write').sort())
  })

  // Pushing a repository to be indexed is opt-in: it is neither in a new token's default scopes nor in the stock MCP_SCOPES. Only the CLI's
  // first-party device app (the agent preset, cut to MCP_SCOPES) asks for it.
  it('code:write is in no default: not DefaultMcpScopes, not the stock MCP_SCOPES, not the compose defaults', () => {
    expect(DefaultMcpScopes).to.not.include('code:write')
    expect(AgentMcpScopes).to.include('code:write')
    const stock = (readFileSync(resolve(process.cwd(), '../../env.template'), 'utf8').split('\n').find((l) => l.startsWith('MCP_SCOPES=')) ?? '')
    expect(stock).to.not.contain('code:write')
    const compose = readFileSync(resolve(process.cwd(), '../../../deployment/docker-compose/docker-compose.yml'), 'utf8')
    expect(compose.split('\n').filter((l) => l.includes('MCP_SCOPES=')).join('')).to.not.contain('code:write')
  })

  // Opt-in for the presets, but not admin-only: a pushed repository becomes the pusher's own personal connector, which a
  // member's session can already create, and the device login app (one for every user, cut to what a member may hold)
  // would lose code:write for everyone, admins included, if it were admin-only.
  it('code:write is a scope a member may register on an app and the device login app may carry', () => {
    expect(AdminOnlyScopes.has('code:write')).to.equal(false)
    expect(getAllowedScopeNamesForRole(false)).to.include('code:write')
    expect(getAllowedScopeNamesForRole(true)).to.include('code:write')
  })

  // MCP clients request every scope discovery lists, so it lists only what
  // the /mcp tools use, never more than MCP_SCOPES allows.
  it('mcpDiscoveryScopes keeps the MCP_SCOPES the tools use, in order', () => {
    expect(
      mcpDiscoveryScopes(['openid', 'kb:read', 'conversation:write', 'semantic:write', 'email']),
    ).to.deep.equal(['kb:read', 'semantic:write'])
    expect(mcpDiscoveryScopes(['kb:read'])).to.deep.equal(['kb:read'])
    expect(mcpDiscoveryScopes([])).to.deep.equal([])
  })

  it('discovery on the stock MCP_SCOPES drops only the scopes no tool uses', () => {
    const template = readFileSync(resolve(process.cwd(), '../../env.template'), 'utf8')
    const line = template.split('\n').find((l) => l.startsWith('MCP_SCOPES=')) ?? ''
    const stock = line.slice('MCP_SCOPES='.length).split(',')
    for (const list of [stock, DefaultMcpScopes]) {
      expect(mcpDiscoveryScopes(list)).to.have.members([...McpToolScopes])
    }
    // Project scopes cap personal access tokens and OAuth apps; no MCP tool calls a project route, or lists user groups.
    expect(stock.filter((s) => !mcpDiscoveryScopes(stock).includes(s))).to.have.members([
      'openid',
      'profile',
      'email',
      'semantic:read',
      'conversation:write',
      'conversation:read',
      'usergroup:read',
      'project:read',
      'project:write',
      'project:delete',
    ])
    expect(McpToolScopes.filter((s) => AdminOnlyScopes.has(s))).to.deep.equal([])
  })

  it('getScopesGroupedByCategoryForRole filters admin-only scopes for non-admin', () => {
    const grouped = getScopesGroupedByCategoryForRole(false)
    const flat = Object.values(grouped).flat()
    expect(flat.some((s) => s.name === 'org:admin')).to.be.false
    expect(flat.some((s) => s.name === 'openid')).to.be.true
  })

  it('getAllScopesGroupedByCategory returns every category bucket', () => {
    const grouped = getAllScopesGroupedByCategory()
    expect(Object.keys(grouped).length).to.be.greaterThan(5)
    expect(grouped.Identity!.some((s) => s.name === 'openid')).to.be.true
  })

  it('isValidScope and getScopeDefinition', () => {
    expect(isValidScope('openid')).to.be.true
    expect(getScopeDefinition('openid')?.name).to.equal('openid')
    expect(getScopeDefinition('___missing___')).to.be.undefined
  })

  // requireScopes checks OAuthScopeNames, but an OAuth app can only be granted
  // what OAuthScopes lists, so a scope missing here locks every app out of its routes.
  // A retired scope is left out on purpose: its routes take an interactive session.
  it('every scope a route can require can be granted to an OAuth app', () => {
    const missing = Object.values(OAuthScopeNames).filter(
      (name) => !(name in OAuthScopes) && !RetiredTokenScopes.has(name),
    )
    // Its routes are served by no build yet. The change that serves them offers it, here and in the API docs.
    expect(missing).to.deep.equal(DASHBOARDS_AVAILABLE ? [] : [OAuthScopeNames.DASHBOARD_READ])
  })

  it('config:write is retired: not grantable, and no other scope is', () => {
    expect([...RetiredTokenScopes]).to.deep.equal(['config:write'])
    expect('config:write' in OAuthScopes).to.equal(false)
  })

  // Scopes are grouped by walking ScopeCategories, so one outside it never
  // appears in the OAuth app scope picker.
  it('every grantable scope belongs to a listed category', () => {
    const unlisted = Object.values(OAuthScopes)
      .filter((scope) => !ScopeCategories.includes(scope.category))
      .map((scope) => scope.name)
    expect(unlisted).to.deep.equal([])
  })
})

// The stock MCP_SCOPES must be one list everywhere it ships, and must hold the read scope the
// conversation routes require, or a token minted on a stock install gets 403 on listing its own chats.
describe('stock MCP_SCOPES', () => {
  const root = resolve(process.cwd(), '../../..')
  const shipped = (path: string): string[] => {
    const line = readFileSync(resolve(root, path), 'utf8').split('\n').find((l) => /MCP_SCOPES[=:]/.test(l) && l.includes('openid')) ?? ''
    return (line.match(/openid[^\s}'"]*/)?.[0] ?? '').split(',')
  }
  // Every file under deployment/ that carries a shipped list, found by content so a new Compose file is covered without an edit here.
  const composeDir = resolve(root, 'deployment/docker-compose')
  const walk = (dir: string): string[] =>
    readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(resolve(dir, e.name)) : [resolve(dir, e.name)]))
  const sources = [
    'backend/env.template',
    ...walk(composeDir).filter((f) => /MCP_SCOPES[=:]/.test(readFileSync(f, 'utf8'))).map((f) => relative(root, f)),
  ]
  it('finds every copy: the two env templates and every Compose file that sets MCP_SCOPES', () => {
    expect(sources.length).to.be.at.least(11)
    expect(sources).to.include('deployment/docker-compose/env.template')
  })
  it('every env template sets the current MCP_SCOPES_VERSION and every Compose file passes it through', () => {
    const current = Math.max(...Object.keys(McpScopesVersions).map(Number))
    expect([...McpScopesVersions[current]!]).to.deep.equal([...DefaultMcpScopes])
    for (const s of sources) {
      const text = readFileSync(resolve(root, s), 'utf8')
      if (s.endsWith('env.template')) expect(text, s).to.match(new RegExp(`^MCP_SCOPES_VERSION=${current}$`, 'm'))
      else expect(text, s).to.include('MCP_SCOPES_VERSION=${MCP_SCOPES_VERSION:-}')
    }
  })

  it('is the same list in every env template and Compose file, and is the code default', () => {
    expect([...DefaultMcpScopes]).to.deep.equal(shipped(sources[0]!))
    for (const s of sources) expect(shipped(s), s).to.deep.equal([...DefaultMcpScopes])
  })
  it('holds conversation:read, and tells the operator that raising it does not widen issued tokens', () => {
    expect(shipped(sources[0]!)).to.include('conversation:read')
    for (const f of ['backend/env.template', 'deployment/docker-compose/env.template']) {
      expect(readFileSync(resolve(root, f), 'utf8')).to.match(/does not widen tokens already issued/)
    }
  })
})
