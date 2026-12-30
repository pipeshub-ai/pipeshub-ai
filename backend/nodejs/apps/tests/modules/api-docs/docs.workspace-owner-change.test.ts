import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

type Node = Record<string, any>

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as Node

/**
 * Every route whose handler binds a workspace of the session's root tree (`WorkspaceService.bind`), or uploads to it,
 * can answer 409 HTTP_AGENT_HARNESS_WORKSPACE_OWNER_CHANGING (the code on the wire) while the conversation's owner changes.
 */
const ROOT_TREE_ROUTES: Array<[string, string]> = [
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}', 'get'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/revisions/{revision}', 'get'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/commit', 'post'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/fork', 'post'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/merge', 'post'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/rollback', 'post'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/writer', 'post'],
  ['/agent-harness/internal/runs/{runId}/workspaces/{workspaceId}/writer/release', 'post'],
  ['/agent-harness/internal/runs/{runId}/children', 'post'],
  ['/conversations/{sessionId}/workspace/files', 'post'],
  ['/agents/{agentKey}/conversations/{sessionId}/workspace/files', 'post'],
]

describe('OpenAPI: the routes that reach a conversation root held for its new owner name its 409', () => {
  for (const [path, method] of ROOT_TREE_ROUTES) {
    it(`${method.toUpperCase()} ${path}`, () => {
      const operation = spec.paths?.[path]?.[method] as Node | undefined
      expect(operation, 'documented').to.not.equal(undefined)
      expect(String(operation?.responses?.['409']?.description ?? '')).to.contain(
        '`HTTP_AGENT_HARNESS_WORKSPACE_OWNER_CHANGING`',
      )
    })
  }
})

describe("OpenAPI: the worker routes that bind a conversation root name the previous owner's 403", () => {
  for (const [path, method] of ROOT_TREE_ROUTES.filter(([path]) => path.startsWith('/agent-harness/internal/'))) {
    it(`${method.toUpperCase()} ${path}`, () => {
      const description = String((spec.paths?.[path]?.[method] as Node | undefined)?.responses?.['403']?.description ?? '')
      expect(description).to.contain('`HTTP_AGENT_HARNESS_WORKSPACE_FORBIDDEN`')
      expect(description).to.contain('not its new owner')
      expect(description).to.contain("reaches the session's root tree")
    })
  }
})
