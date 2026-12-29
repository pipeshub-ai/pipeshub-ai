/** A client picks its token from the API text, so each of these operations says what its route does. */
import 'reflect-metadata'
import { expect } from 'chai'
import type { Router } from 'express'
import { createScheduleRouter } from '../../../src/modules/agent-harness/transport/schedule-routes'
import { createMemoryRouter } from '../../../src/modules/agent-harness/transport/memory-routes'
import { createConfigurationManagerRouter } from '../../../src/modules/configuration_manager/routes/cm_routes'
import { CONNECTION_ROUTES } from '../../../src/modules/control-plane/transport/connection-routes'
import { createUserRouter } from '../../../src/modules/user_management/routes/users.routes'
import { asksAsSaid, publishedSpec, routeAccess, standInContainer, TokenAccess, textProblems } from '../../helpers/token-access'

type Row = [method: string, routePath: string, specPath: string, access: TokenAccess]

const ROUTERS: Array<[name: string, build: () => Router, rows: Row[]]> = [
  [
    'memories',
    () => createMemoryRouter(standInContainer()),
    [
      ['PUT', '/preference', '/agent-harness/memories/preference', 'session'],
      ['PATCH', '/:memoryId', '/agent-harness/memories/{memoryId}', 'session'],
      ['DELETE', '/:memoryId', '/agent-harness/memories/{memoryId}', 'session'],
      ['POST', '/:memoryId/review', '/agent-harness/memories/{memoryId}/review', 'session'],
    ],
  ],
  [
    'schedules',
    () => createScheduleRouter(standInContainer()),
    [
      ['POST', '/', '/agent-harness/schedules', 'session'],
      ['PATCH', '/:scheduleId', '/agent-harness/schedules/{scheduleId}', 'session'],
      ['PUT', '/:scheduleId/agent-version', '/agent-harness/schedules/{scheduleId}/agent-version', 'session'],
      ['POST', '/:scheduleId/run', '/agent-harness/schedules/{scheduleId}/run', 'session'],
      ['GET', '/:scheduleId', '/agent-harness/schedules/{scheduleId}', ['agent:read']],
      ['POST', '/:scheduleId/pause', '/agent-harness/schedules/{scheduleId}/pause', ['agent:execute']],
    ],
  ],
  [
    'settings',
    () => createConfigurationManagerRouter(standInContainer()) as Router,
    [['GET', '/platform/feature-flags/effective', '/configurationManager/platform/feature-flags/effective', []]],
  ],
  [
    'users',
    () => createUserRouter(standInContainer()) as Router,
    [
      ['GET', '/me/chat-panel', '/users/me/chat-panel', ['user:read']],
      ['PATCH', '/me/chat-panel', '/users/me/chat-panel', ['user:write']],
    ],
  ],
]

describe('API text: which tokens a route takes', () => {
  const spec = publishedSpec()

  for (const [name, build, rows] of ROUTERS) {
    describe(name, () => {
      let router: Router
      before(function () {
        this.timeout(60000)
        router = build()
      })
      for (const [method, routePath, specPath, access] of rows) {
        it(`${method} ${specPath}`, () => {
          expect(routeAccess(router, method, routePath), 'what the route does').to.deep.equal(access)
          asksAsSaid(router, method, routePath, access)
          expect(textProblems(spec, method, specPath, access)).to.deep.equal([])
        })
      }
    })
  }

  it('reads the security of an operation as OpenAPI does', () => {
    const session = { bearerAuth: [] }
    const token = { oauth2: ['user:read'] }
    const problems = (security: unknown, root?: unknown) =>
      textProblems({ security: root, paths: { '/x': { get: { security } } } }, 'GET', '/x', ['user:read']).map((p) => p.slice('GET /x: '.length))

    expect(problems([session, token])).to.deep.equal([])
    expect(problems(undefined, [session, token]), 'inherited').to.deep.equal([])
    expect(problems([], [session, token]), 'switched off').to.include("the app's session is not named")
    expect(problems([{}, session, token])).to.deep.equal(['offered without signing in'])
    expect(problems([{ ...session, ...token }])).to.deep.equal(['asks for two kinds of sign-in at once'])
  })

  it('GET /control-plane/bindings', () => {
    const access = [...CONNECTION_ROUTES.find((r) => r.id === 'R14')!.scopes!]
    expect(access).to.deep.equal(['config:read'])
    expect(textProblems(spec, 'GET', '/control-plane/bindings', access)).to.deep.equal([])
  })
})
