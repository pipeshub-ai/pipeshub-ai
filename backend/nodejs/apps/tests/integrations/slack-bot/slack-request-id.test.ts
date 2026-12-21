/// <reference types="mocha" />
// One request id for a Slack event: minted at the gateway, adopted by the bot, kept by its Bolt handlers and the calls
// they make back to PipesHub, and stamped on the Slack client's own log lines.
import 'reflect-metadata'
import http from 'node:http'
import crypto from 'node:crypto'
import type { AddressInfo } from 'node:net'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import axios from 'axios'
import { App, ExpressReceiver } from '@slack/bolt'
import { Application } from '../../../src/app'
import {
  currentChannel,
  getRootId,
  runWithRequestContext,
} from '../../../src/libs/context/request-context'
import { Logger } from '../../../src/libs/services/logger.service'
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service'
import * as botRegistry from '../../../src/integrations/slack-bot/src/botRegistry'
import {
  registerSlackEventGuards,
  resetSlackEventGuardsForTests,
} from '../../../src/integrations/slack-bot/src/receiver'
import { slackClientOptions } from '../../../src/integrations/slack-bot/src/utils/web-api'
import { createSlackApp } from '../../../src/integrations/slack-bot/src/slackApp'

const SIGNING_SECRET = 'test-signing-secret'

const listen = async (app: express.Express | http.Server): Promise<http.Server> => {
  const server = app.listen(0, '127.0.0.1') as http.Server
  await new Promise((r) => server.once('listening', r))
  return server
}

const close = async (server: http.Server): Promise<void> => {
  server.closeAllConnections()
  await new Promise((r) => server.close(r))
}

function post(
  server: http.Server,
  body: string,
  headers: Record<string, string>,
): Promise<number> {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host: '127.0.0.1',
        port: (server.address() as AddressInfo).port,
        method: 'POST',
        path: '/slack/events',
        agent: false,
        headers: { 'content-type': 'application/json', ...headers },
      },
      (res) => {
        res.resume()
        res.on('end', () => resolve(res.statusCode ?? 0))
      },
    )
    req.on('error', reject)
    req.end(body)
  })
}

function signed(body: string): Record<string, string> {
  const timestamp = String(Math.floor(Date.now() / 1000))
  const digest = crypto
    .createHmac('sha256', SIGNING_SECRET)
    .update(`v0:${timestamp}:${body}`)
    .digest('hex')
  return { 'x-slack-request-timestamp': timestamp, 'x-slack-signature': `v0=${digest}` }
}

describe('Slack request id', () => {
  afterEach(() => sinon.restore())

  describe('the gateway proxy', () => {
    let bot: http.Server
    let gateway: http.Server
    let seen: http.IncomingHttpHeaders[]
    let originalPort: string | undefined

    beforeEach(async () => {
      seen = []
      originalPort = process.env.SLACK_BOT_PORT
      bot = await listen(
        http.createServer((req, res) => {
          seen.push(req.headers)
          req.resume()
          req.on('end', () => res.end('{}'))
        }),
      )
      process.env.SLACK_BOT_PORT = String((bot.address() as AddressInfo).port)
      const app = express()
      const logger = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() }
      ;(Application.prototype as any).setupSlackEventsProxy.call({ app, logger })
      gateway = await listen(app)
    })

    afterEach(async () => {
      if (originalPort === undefined) delete process.env.SLACK_BOT_PORT
      else process.env.SLACK_BOT_PORT = originalPort
      await close(gateway)
      await close(bot)
    })

    it('gives a Slack delivery a user-initiated id and the slack channel', async () => {
      await post(gateway, '{}', {})

      expect(seen[0]?.['x-request-id']).to.match(/^web-[0-9a-f]{32}$/)
      expect(seen[0]?.['x-pipeshub-origin-channel']).to.equal('slack')
    })

    it('treats an empty id as none', async () => {
      await post(gateway, '{}', { 'x-request-id': '' })

      expect(seen[0]?.['x-request-id']).to.match(/^web-[0-9a-f]{32}$/)
    })

    it('treats two empty ids, which arrive joined as ", ", as none', async () => {
      await post(gateway, '{}', { 'x-request-id': ['', ''] as unknown as string })

      expect(seen[0]?.['x-request-id']).to.match(/^web-[0-9a-f]{32}$/)
    })

    it('keeps an id the caller already sent', async () => {
      await post(gateway, '{}', { 'x-request-id': 'web-abc123' })

      expect(seen[0]?.['x-request-id']).to.equal('web-abc123')
    })
  })

  describe('the bot', () => {
    let server: http.Server
    let seen: { rootId?: string; channel?: string }[]

    beforeEach(async () => {
      resetSlackEventGuardsForTests()
      seen = []
      sinon.stub(botRegistry, 'refreshSlackBotRegistry').resolves([
        { botToken: 'xoxb-test', signingSecret: SIGNING_SECRET, botId: 'B1', agentId: null, teamId: 'T1' },
      ])
      // The real receiver and Bolt app: Bolt runs the listener after the guards hand the request on.
      const router = express.Router()
      registerSlackEventGuards(router)
      const receiver = new ExpressReceiver({ signingSecret: 'unused', signatureVerification: false, router })
      const app = new App({
        receiver,
        authorize: async () => ({ botToken: 'xoxb-test', botId: 'B1', botUserId: 'U-BOT' }),
        logger: slackClientOptions().logger,
      })
      app.event('app_mention', async () => {
        await new Promise((r) => setImmediate(r))
        seen.push({ rootId: getRootId(), channel: currentChannel() })
      })
      server = await listen(receiver.app)
    })

    afterEach(async () => close(server))

    const mention = (eventId: string): string =>
      JSON.stringify({
        type: 'event_callback',
        team_id: 'T1',
        api_app_id: 'A1',
        event_id: eventId,
        event: { type: 'app_mention', user: 'U1', text: 'hi', channel: 'C1', ts: '1.1' },
      })

    const handled = async (): Promise<void> => {
      for (let i = 0; i < 100 && seen.length === 0; i += 1) {
        await new Promise((r) => setTimeout(r, 10))
      }
    }

    it('runs a Bolt listener under the id and channel the gateway forwarded', async () => {
      const body = mention('Ev-forwarded')
      const status = await post(server, body, {
        ...signed(body),
        'x-request-id': 'web-0123456789abcdef',
        'x-pipeshub-origin-channel': 'slack',
      })
      await handled()

      expect(status).to.equal(200)
      expect(seen).to.deep.equal([{ rootId: 'web-0123456789abcdef', channel: 'slack' }])
    })

    it('still binds an id for a delivery that reached it with none', async () => {
      const body = mention('Ev-bare')
      await post(server, body, signed(body))
      await handled()

      expect(seen[0]?.rootId).to.match(/^anon-/)
    })
  })

  describe('calls back to PipesHub', () => {
    it('carry the id and channel of the event in flight', async () => {
      sinon.stub(ConfigService, 'getInstance').returns({
        getScopedJwtSecret: async () => 'secret',
      } as unknown as ConfigService)
      const call = sinon.stub(axios, 'post').resolves({ data: { linked: false, linkUrl: null } })

      await runWithRequestContext({ rootId: 'web-abc', originChannel: 'slack' }, () =>
        botRegistry.askWhoIsSlackCaller({ teamId: 'T1', userId: 'U1' } as never),
      )

      const headers = call.firstCall.args[2]?.headers as Record<string, string>
      expect(headers['x-request-id']).to.equal('web-abc')
      expect(headers['x-pipeshub-origin-channel']).to.equal('slack')
      expect(headers.Authorization).to.match(/^Bearer /)
    })
  })

  describe('the Slack client logger', () => {
    it('writes through the service logger, which stamps the request id', () => {
      const warn = sinon.stub(Logger.prototype, 'warn')

      slackClientOptions().logger.warn('http request failed', new Error('socket hang up'))

      expect(warn.firstCall.args).to.deep.equal(['slack.client_log', { detail: 'http request failed socket hang up' }])
    })

    it('drops debug lines, where the client logs request bodies', () => {
      const debug = sinon.stub(Logger.prototype, 'debug')

      slackClientOptions().logger.debug('http request body: {"text":"a message"}')

      expect(debug.called).to.equal(false)
    })

    it('is the logger the Bolt app and its clients use', () => {
      const receiver = new ExpressReceiver({ signingSecret: 'unused', signatureVerification: false })
      const app = createSlackApp(receiver, async () => ({ botToken: 'xoxb-test' }))

      expect((app as any).logger).to.equal(slackClientOptions().logger)
    })
  })
})
