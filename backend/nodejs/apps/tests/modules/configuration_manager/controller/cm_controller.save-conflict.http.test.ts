import 'reflect-metadata'
import { expect } from 'chai'
import http from 'http'
import { AddressInfo } from 'net'
import express from 'express'
import sinon from 'sinon'
import { LogRecord, captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture'
import {
  createSlackBotConfig,
  setCustomSystemPrompt,
  updateWebSearchSettings,
  updateModelRoles,
  SLACK_BOT_SETTINGS_CHANGED,
  SYSTEM_PROMPTS_CHANGED,
  WEB_SEARCH_SETTINGS_CHANGED,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'
import { AI_MODELS_SETTINGS_CHANGED } from '../../../../src/modules/configuration_manager/services/aiModelsConfig.repository'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import type { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service'

// A settings save that loses every compare-and-set attempt to another save did not apply the caller's change, and
// saving again will. That is a 409 with a sentence the admin can act on, not the 500 "Something went wrong on
// PipesHub's side" a plain Error became in the error middleware.

/** A store where some other writer always lands first. */
class AlwaysContendedKvStore {
  writes = 0
  async get(): Promise<null> {
    return null
  }
  async set(): Promise<void> {
    this.writes += 1
  }
  async compareAndSet(): Promise<boolean> {
    return false
  }
}

describe('Configuration manager: a save that keeps losing to another save is a 409, not a 500', function () {
  // Each save backs off 50+100+150+200 ms between its five attempts.
  this.timeout(20000)

  let server: http.Server
  let port = 0
  let kv: AlwaysContendedKvStore
  let savedSecretKey: string | undefined

  before(async () => {
    savedSecretKey = process.env.SECRET_KEY
    process.env.SECRET_KEY =
      process.env.SECRET_KEY || '338896dde981af9dae069c81dde0426cf88acb548dabf34c3c113306ad3b8f9f'
    kv = new AlwaysContendedKvStore()
    const store = kv as unknown as KeyValueStoreService
    const app = express()
    app.use(requestContextMiddleware)
    app.use(express.json())
    app.post('/api/v1/configurationManager/slack-bot', createSlackBotConfig(store) as express.RequestHandler)
    app.put('/api/v1/configurationManager/prompts/system', setCustomSystemPrompt(store) as express.RequestHandler)
    app.patch('/api/v1/configurationManager/web-search/settings', updateWebSearchSettings(store) as express.RequestHandler)
    app.put('/api/v1/configurationManager/ai-models/roles', updateModelRoles(store) as express.RequestHandler)
    app.use(ErrorMiddleware.handleError())
    server = http.createServer((req, res) => void app(req, res))
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    port = (server.address() as AddressInfo).port
  })

  let records: LogRecord[]
  beforeEach(() => {
    records = captureLogRecords()
  })
  afterEach(() => {
    sinon.restore()
  })

  after(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()))
    if (savedSecretKey === undefined) delete process.env.SECRET_KEY
    else process.env.SECRET_KEY = savedSecretKey
  })

  async function send(method: string, path: string, body: unknown, requestId: string) {
    const response = await fetch(`http://127.0.0.1:${port}${path}`, {
      method,
      headers: { 'content-type': 'application/json', 'x-request-id': requestId },
      body: JSON.stringify(body),
    })
    return {
      status: response.status,
      body: (await response.json()) as { error: { code: string; message: string } },
    }
  }

  const cases = [
    {
      what: 'adding a Slack bot',
      method: 'POST',
      path: '/api/v1/configurationManager/slack-bot',
      body: { name: 'Support bot', botToken: 'xoxb-new', signingSecret: 'sig-new' },
      message: SLACK_BOT_SETTINGS_CHANGED,
      setting: 'slack_bot',
    },
    {
      what: 'saving the custom system prompts',
      method: 'PUT',
      path: '/api/v1/configurationManager/prompts/system',
      body: { customSystemPrompt: 'a', customSystemPromptWebSearch: 'b', customSystemPromptAgent: 'c' },
      message: SYSTEM_PROMPTS_CHANGED,
      setting: 'system_prompt',
    },
    {
      what: 'saving the web search settings',
      method: 'PATCH',
      path: '/api/v1/configurationManager/web-search/settings',
      body: { includeImages: true, maxImages: 3 },
      message: WEB_SEARCH_SETTINGS_CHANGED,
      setting: 'web_search',
    },
    {
      what: 'saving the AI model settings',
      method: 'PUT',
      path: '/api/v1/configurationManager/ai-models/roles',
      body: { roles: {} },
      message: AI_MODELS_SETTINGS_CHANGED,
      setting: 'ai_models',
    },
  ]

  for (const c of cases) {
    it(`answers 409 with a reload-and-save-again sentence when ${c.what} loses every attempt`, async () => {
      const requestId = newRequestId('cas')
      const { status, body } = await send(c.method, c.path, c.body, requestId)

      expect(status).to.equal(409)
      expect(body.error.code).to.equal('HTTP_CONFLICT')
      expect(body.error.message).to.equal(c.message)
      expect(body.error.message).to.match(/Reload the page and save again\.$/)
      expect(body.error.message).to.not.match(/Something went wrong on PipesHub's side/)
      expect(kv.writes).to.equal(0)
    })

    // Real contention rarely wins every attempt; a stuck store does. The answer stays a 409, but its one failure
    // line is at error so it alerts, naming the setting and the attempts and no value from the request.
    it(`logs one error line naming the setting and the attempts when ${c.what} loses every attempt`, async () => {
      const requestId = newRequestId('cas-log')
      await send(c.method, c.path, c.body, requestId)

      const lines = recordsOf(records, requestId).filter((r) => r.message === 'http.request.error')
      expect(lines).to.have.length(1)
      const line = lines[0] as LogRecord
      expect(line).to.include({ level: 'error', status: 409, error_class: 'conflict' })
      expect(line.metadata.error.metadata).to.deep.equal({ setting: c.setting, attempts: 5 })
      const rendered = JSON.stringify(line)
      for (const value of ['xoxb-new', 'sig-new', 'Support bot']) expect(rendered).to.not.include(value)
    })
  }
})
