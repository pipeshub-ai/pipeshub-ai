import 'reflect-metadata'
import sinon from 'sinon'
import express from 'express'
import http from 'http'
import type { AddressInfo } from 'net'
import type { NextFunction, Request, RequestHandler, Response } from 'express'
import { Container } from 'inversify'
import { createConfigurationManagerRouter } from '../../../../src/modules/configuration_manager/routes/cm_routes'
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths'
import { loadConfigurationManagerConfig } from '../../../../src/modules/configuration_manager/config/config'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { accessLog } from '../../../../src/libs/middlewares/access-log.middleware'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { setContextIdentity } from '../../../../src/libs/context/request-context'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor'
import { CONTROL_PLANE_DEPLOYMENT_REVISION, CONTROL_PLANE_TRANSACTION } from '../../../../src/modules/agent-harness/composition'
import { buildConfig } from '../../tokens_manager/routes/connectors-http-harness'
import { testControlPlane } from '../../control-plane/support/in-memory'
import { InMemoryHeadRevisions } from '../../control-plane/support/head-revisions-contract'

// An HTTP harness for the AI-mode routes: the real configuration router over an in-memory key-value store, with an
// auth stub that signs the caller in the way the `x-test-caller` header says.

export const ORG = '64c000000000000000000a01'
export const ADMIN = '64c0000000000000000000a1'
export const MEMBER = '64c0000000000000000000a2'
export const TEST_SECRET_KEY = '5cb4705285c05446326184a38387e7091ebf91ba776c58724a2fa4543d34193b'

export class MemoryKvStore {
  values = new Map<string, string>()
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null
  }
  async set(key: string, value: string): Promise<void> {
    this.values.set(key, value)
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.values.get(key) ?? null) !== expected) return false
    this.values.set(key, next as unknown as string)
    return true
  }
  async delete(key: string): Promise<void> {
    this.values.delete(key)
  }
  isConnected(): boolean {
    return true
  }
}

const cipher = () => {
  const cfg = loadConfigurationManagerConfig()
  return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey)
}
export const encrypt = (value: unknown): string => cipher().encrypt(JSON.stringify(value))
export const decrypt = (ciphertext: string): any => JSON.parse(cipher().decrypt(ciphertext))

/** The stored AI models document, decrypted, or null. */
export const storedModels = (kv: MemoryKvStore): any => {
  const raw = kv.values.get(configPaths.aiModels)
  return raw ? decrypt(raw) : null
}
export const seedModels = (kv: MemoryKvStore, doc: unknown): void => {
  kv.values.set(configPaths.aiModels, encrypt(doc))
}

export const events = () => ({
  start: sinon.stub().resolves(),
  publishEvent: sinon.stub().resolves(),
  stop: sinon.stub().resolves(),
})

/**
 * `x-test-caller`: `admin` (default; an admin in a browser session), `member` (a session user who is not an admin),
 * `pat:<scope>,<scope>` (an admin's personal access token with those scopes).
 */
const signedIn: RequestHandler = (req: Request, _res: Response, next: NextFunction) => {
  const caller = String(req.headers['x-test-caller'] ?? 'admin')
  const userId = caller === 'member' ? MEMBER : ADMIN
  const user: Record<string, unknown> = { userId, orgId: ORG }
  if (caller.startsWith('pat:')) {
    user.isOAuth = true
    user.oauthScopes = caller.slice(4).split(',').filter(Boolean)
  }
  ;(req as any).user = user
  setContextIdentity({ orgId: ORG, userId })
  runWithOrgContext(makeOrgContext({ orgId: ORG, userId, kind: 'user', source: caller.startsWith('pat:') ? 'pat' : 'jwt' } as never), next)
}

export interface Served {
  origin: string
  aiEvents: ReturnType<typeof events>
  close: () => Promise<void>
}

/** The configuration router over `kv`, with the AI event producer it publishes to. */
export function configRouter(kv: unknown, backendUrl: string) {
  const aiEvents = events()
  const container = new Container()
  container.bind('KeyValueStoreService').toConstantValue(kv)
  container.bind('AppConfig').toConstantValue({ ...buildConfig(backendUrl), communicationBackend: backendUrl })
  container.bind('AiConfigEventProducer').toConstantValue(aiEvents)
  container.bind('SyncEventProducer').toConstantValue(events())
  container.bind('ConfigService').toConstantValue({ updateConfig: sinon.stub().resolves({ statusCode: 200 }) })
  container.bind('AuthMiddleware').toConstantValue({ authenticate: signedIn, scopedTokenValidator: () => signedIn })
  container.bind(CONTROL_PLANE_TRANSACTION).toConstantValue(testControlPlane())
  container.bind(CONTROL_PLANE_DEPLOYMENT_REVISION).toConstantValue(new InMemoryHeadRevisions())
  return { router: createConfigurationManagerRouter(container), aiEvents }
}

export async function serve(kv: unknown, backendUrl: string): Promise<Served> {
  const { router, aiEvents } = configRouter(kv, backendUrl)
  const app = express()
  app.use(requestContextMiddleware)
  app.use(accessLog())
  app.use(express.json())
  app.use('/api/v1/configurationManager', router)
  app.use(ErrorMiddleware.handleError())
  const server = await new Promise<http.Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening))
  })
  return {
    origin: `http://127.0.0.1:${(server.address() as AddressInfo).port}`,
    aiEvents,
    close: async () => {
      server.closeAllConnections()
      await new Promise<void>((resolve) => server.close(() => resolve()))
    },
  }
}

export interface Answer {
  status: number
  type: string
  text: string
  json: any
}

export async function call(
  s: Served,
  method: string,
  path: string,
  body?: unknown,
  caller = 'admin',
): Promise<Answer> {
  const res = await fetch(`${s.origin}/api/v1/configurationManager${path}`, {
    method,
    headers: { 'content-type': 'application/json', 'x-test-caller': caller },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const text = await res.text()
  let json: any
  try {
    json = JSON.parse(text)
  } catch {
    json = null
  }
  return { status: res.status, type: res.headers.get('content-type') ?? '', text, json }
}

export interface SseEvent {
  event: string
  data: any
}

/** The events of a `text/event-stream` body, in order; comments are dropped. */
export function sseEvents(text: string): SseEvent[] {
  return text
    .split('\n\n')
    .map((block) => block.split('\n').filter((line) => line && !line.startsWith(':')))
    .filter((lines) => lines.length > 0)
    .map((lines) => ({
      event: (lines.find((l) => l.startsWith('event: ')) ?? 'event: message').slice(7),
      data: JSON.parse((lines.find((l) => l.startsWith('data: ')) ?? 'data: null').slice(6)),
    }))
}

/** Sets `SECRET_KEY` for the suite (the store's cipher needs one) and puts it back after. */
export function withSecretKey(): void {
  let saved: string | undefined
  before(() => {
    saved = process.env.SECRET_KEY
    process.env.SECRET_KEY = process.env.SECRET_KEY || TEST_SECRET_KEY
  })
  after(() => {
    if (saved === undefined) delete process.env.SECRET_KEY
    else process.env.SECRET_KEY = saved
  })
}

// Model entries for the documents the suites seed.
export const cloudLlm = (modelKey: string, isDefault = false) => ({
  modelKey,
  provider: 'openAI',
  isDefault,
  isMultimodal: false,
  isReasoning: false,
  modelFriendlyName: `cloud ${modelKey}`,
  configuration: { model: 'gpt-4o', apiKey: `sk-${modelKey}-secret` },
})
export const localEntry = (modelKey: string, isDefault = false, endpoint = 'http://ollama.internal:11434') => ({
  modelKey,
  provider: 'ollama',
  isDefault,
  isMultimodal: false,
  isReasoning: false,
  locality: 'local',
  modelFriendlyName: `local ${modelKey}`,
  configuration: { model: 'qwen3:8b', endpoint },
})
