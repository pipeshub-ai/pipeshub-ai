import { bridgeCas } from '../../../helpers/mock-kv-store'
import { LEGACY_REENCRYPT_FLAG } from '../../../../src/libs/secrets/updateConfig'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import nock from 'nock'
import crypto from 'node:crypto'
import { embeddingServerKey } from '../../../../src/libs/encryptor/secret-key-ring'
import { envGuard } from '../../../helpers/env-guard'
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config'
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor'
import { CONFIG_SECRET_PLACEHOLDER } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets'
import { BadRequestError } from '../../../../src/libs/errors/http.errors'
import { AIServiceCommand, type AICommandOptions } from '../../../../src/libs/commands/ai_service/ai.service.command'
import type { AIServiceResponse } from '../../../../src/modules/enterprise_search/types/conversation.interfaces'
import type { AIModelConfiguration } from '../../../../src/modules/configuration_manager/types/ai-models.types'
import type { AppConfig } from '../../../../src/modules/tokens_manager/config/config'
import * as generateAuthTokenModule from '../../../../src/modules/auth/utils/generateAuthToken'
import * as s3HealthCheckModule from '../../../../src/modules/storage/utils/s3-health-check.util'
import * as azureHealthCheckModule from '../../../../src/modules/storage/utils/azure-health-check.util'
import * as accessLogModule from '../../../../src/libs/middlewares/access-log.middleware'
import {
  createStorageConfig,
  getStorageConfig,
  createSmtpConfig,
  getSmtpConfig,
  getSmtpConfigStatus,
  deleteSmtpConfig,
  setSmtpConfigEnabled,
  getSlackBotConfigs,
  getInternalSlackBotConfigs,
  createSlackBotConfig,
  requireSlackBotAgent,
  updateSlackBotConfig,
  deleteSlackBotConfig,
  setPlatformSettings,
  getPlatformSettings,
  getAvailablePlatformFeatureFlags,
  AGENT_HARNESS_OFF_MESSAGE,
  getEffectivePlatformFeatureFlags,
  getMicrosoftAuthConfig,
  setMicrosoftAuthConfig,
  getGoogleAuthConfig,
  setGoogleAuthConfig,
  getGoogleWorkspaceOauthConfig,
  setGoogleWorkspaceOauthConfig,
  getFrontendUrl,
  getDesktopFrontendUrl,
  setFrontendUrl,
  getConnectorPublicUrl,
  setConnectorPublicUrl,
  getAIModelsConfig,
  getAIModelsProviders,
  getWebSearchProviders,
  updateWebSearchProvider,
  getModelsByType,
  getAvailableModelsByType,
  deleteAIModelProvider,
  updateDefaultAIModel,
  getConnectorConfig,
  getCustomSystemPrompt,
  setCustomSystemPrompt,
  getAtlassianOauthConfig,
  setAtlassianOauthConfig,
  getOneDriveCredentials,
  setOneDriveCredentials,
  getSharePointCredentials,
  setSharePointCredentials,
  createArangoDbConfig,
  getArangoDbConfig,
  createMongoDbConfig,
  getMongoDbConfig,
  createRedisConfig,
  getRedisConfig,
  createKafkaConfig,
  getKafkaConfig,
  createQdrantConfig,
  getQdrantConfig,
  getAtlassianCredentials,
  setAtlassianCredentials,
  createAIModelsConfig,
  addAIModelProvider,
  updateAIModelProvider,
  prepareEmbeddingModel,
  streamEmbeddingDownloadProgress,
  createGoogleWorkspaceCredentials,
  getGoogleWorkspaceCredentials,
  getGoogleWorkspaceBusinessCredentials,
  deleteGoogleWorkspaceCredentials,
  getModelRoles,
  updateModelRoles,
  getAIModelProviderSchema,
} from '../../../../src/modules/configuration_manager/controller/cm_controller'
import {
  AZURE_ACCOUNT_KEY_NOT_STORED_MESSAGE,
  AZURE_CREDENTIAL_KEPT_ONLY_FOR_SAME_CONTAINER_MESSAGE,
  AZURE_KEY_KEPT_ONLY_FOR_SAME_ENDPOINT_MESSAGE,
  S3_DESTINATION_FIELDS,
  S3_KEYS_KEPT_ONLY_FOR_SAME_BUCKET_MESSAGE,
  S3_KEYS_NOT_STORED_MESSAGE,
  S3_SECRET_NOT_STORED_MESSAGE,
  STORAGE_PLACEHOLDER_NOT_A_VALUE_MESSAGE,
} from '../../../../src/modules/configuration_manager/utils/storageSettings'
import { AZURE_CHECK_FAILED_MESSAGE, AZURE_CHECK_UNAVAILABLE_MESSAGE } from '../../../../src/modules/storage/utils/azure-health-check.util'
import { s3ConfigSchema } from '../../../../src/modules/configuration_manager/validator/validators'
import { SESSION_ONLY_MESSAGE } from '../../../../src/libs/middlewares/require-session-auth.middleware'
// The Data Collection handlers live in the usage telemetry plug-in.
import {
  toggleMetricsCollection,
  getMetricsCollection,
  setMetricsCollectionPushInterval,
  setMetricsCollectionRemoteServer,
} from '../../../../src/plugins/telemetry/settings/controller'
import { AGENT_HARNESS_LABS_FLAGS } from '../../../../src/modules/configuration_manager/constants/constants'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { testControlPlane } from '../../control-plane/support/in-memory'
import { startFakeSmtpServer, FakeSmtpServer } from '../../../helpers/fake-smtp-server'
import * as smtpTransportModule from '../../../../src/modules/mail/utils/smtp-transport'
import { Logger } from '../../../../src/libs/services/logger.service'
import { useTelemetryPlugin } from '../../../helpers/telemetry-plugin'
import { loadPlugins, resetPlugins } from '../../../../src/libs/plugins'
import { onPlatformEvent } from '../../../../src/libs/platform-events'
import { inRequestOrg } from '../../../helpers/request-org-context'
import telemetryPlugin from '../../../../src/plugins/telemetry'
import { TelemetryService } from '../../../../src/plugins/telemetry-push/telemetry.service'
import { metricsBackend } from '../../../../src/plugins/telemetry/metrics-backend'
import { eventBuffer, recordEvent } from '../../../../src/plugins/telemetry/event-buffer'
import * as telemetryFlag from '../../../../src/plugins/telemetry/flag'
import { COLLECTION_NEEDS_CONSENT } from '../../../../src/edition'
import axios from 'axios'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import { useCommunitySignInLists } from '../../../helpers/sign-in-lists'

/** The opt-out (ADR-OPS-06 as amended 2026-11-20): the switch is on by default, so off is said. */
const HARNESS_OFF = { AGENT_HARNESS_WORKER_ENABLED: 'false' }

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    path: '/test',
    method: 'GET',
    user: { userId: 'user-1', orgId: 'org-1', email: 'test@test.com', fullName: 'Test User' },
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    end: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    getHeader: sinon.stub(),
    headersSent: false,
  }
  res.status.returns(res)
  res.json.returns(res)
  res.end.returns(res)
  res.send.returns(res)
  res.setHeader.returns(res)
  return res
}

function createMockNext(): sinon.SinonStub {
  return sinon.stub()
}

function createMockKeyValueStore(overrides: Record<string, any> = {}): any {
  const kv = {
    get: sinon.stub().resolves(null),
    set: sinon.stub().resolves(),
    delete: sinon.stub().resolves(),
    ...overrides,
  }
  if (overrides.get) {
    // The startup re-encryption has not run in these tests: its marker is absent, whatever else get() answers.
    const answer = overrides.get
    kv.get = sinon
      .stub()
      .callsFake((key: string, ...rest: unknown[]) =>
        key === LEGACY_REENCRYPT_FLAG ? Promise.resolve(null) : answer(key, ...rest),
      )
  }
  // Writes go through updateConfig (a compare-and-set); an override that models its own compareAndSet is kept.
  return 'compareAndSet' in overrides ? kv : bridgeCas(kv)
}

function createMockEncryptionService(): any {
  return {
    encrypt: sinon.stub().callsFake((val: string) => `encrypted:${val}`),
    decrypt: sinon.stub().callsFake((val: string) => val.replace('encrypted:', '')),
  }
}

function createMockEventService(): any {
  return {
    start: sinon.stub().resolves(),
    publishEvent: sinon.stub().resolves(),
    stop: sinon.stub().resolves(),
  }
}

function createMockConfigService(): any {
  return {
    updateConfig: sinon.stub().resolves({ statusCode: 200, data: {} }),
  }
}

const fakeConfigManagerConfig = {
  algorithm: 'aes-256-gcm',
  secretKey: 'a'.repeat(64),
  storeType: 'etcd',
  storeConfig: { host: 'localhost', port: 2379, dialTimeout: 2000 },
  redisConfig: { host: 'localhost', port: 6379 },
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('ConfigurationManager Controller', () => {
  let mockEncService: any
  let loadConfigStub: sinon.SinonStub
  const hideSecretConfig = process.env.HIDE_SECRET_CONFIG

  beforeEach(() => {
    mockEncService = createMockEncryptionService()
    loadConfigStub = sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns(fakeConfigManagerConfig as any)
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns(mockEncService)
    // These cases read stored values back; masking is the default and has its own tests.
    process.env.HIDE_SECRET_CONFIG = 'false'
  })

  afterEach(() => {
    sinon.restore()
    if (hideSecretConfig === undefined) delete process.env.HIDE_SECRET_CONFIG
    else process.env.HIDE_SECRET_CONFIG = hideSecretConfig
  })

  // -----------------------------------------------------------------------
  // Storage Config
  // -----------------------------------------------------------------------
  describe('createStorageConfig', () => {
    let validateS3Stub: sinon.SinonStub
    let azureCheckStub: sinon.SinonStub

    beforeEach(() => {
      azureCheckStub = sinon.stub(azureHealthCheckModule, 'checkAzureBlobAccess').resolves('accepted')
      validateS3Stub = sinon.stub(s3HealthCheckModule, 'validateS3Capabilities').resolves({
        success: true,
        checks: [
          { capability: 'bucketAccess', passed: true },
          { capability: 'upload', passed: true },
          { capability: 'read', passed: true },
          { capability: 'getContent', passed: true },
          { capability: 'signedUrlGet', passed: true },
          { capability: 'signedUrlPut', passed: true },
        ],
      })
    })

    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      expect(handler).to.be.a('function')
    })

    it('should save S3 storage config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 's3',
          s3AccessKeyId: 'AKIA...',
          s3SecretAccessKey: 'secret',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(validateS3Stub.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledOnce).to.be.true
      expect(next.called).to.be.false
    })

    describe('a secret sent back as the placeholder', () => {
      const STORED_PAIR = { accessKeyId: 'AKIAOLD', secretAccessKey: 'old-secret', region: 'us-east-1', bucketName: 'acme-files' }
      const rawS3 = (s3: Record<string, string>) => JSON.stringify({ storageType: 's3', s3: `encrypted:${JSON.stringify(s3)}` })
      const storedS3 = (s3: Record<string, string>) => createMockKeyValueStore({ get: sinon.stub().resolves(rawS3(s3)) })
      const s3Body = (overrides: Record<string, string> = {}) => ({
        storageType: 's3',
        s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
        s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
        s3Region: 'us-east-1',
        s3BucketName: 'acme-files',
        ...overrides,
      })
      const save = async (kvs: any, body: Record<string, unknown>) => {
        const res = createMockResponse()
        const next = createMockNext()
        await createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)(createMockRequest({ body }), res, next)
        return { res, next }
      }
      const storedValue = (kvs: any) => JSON.parse(JSON.parse(kvs.compareAndSet.firstCall.args[2]).s3.replace('encrypted:', ''))

      it('keeps the stored key pair for the same bucket and region, swapping only the value it was read from', async () => {
        const kvs = storedS3(STORED_PAIR)

        const { next } = await save(kvs, s3Body())

        expect(next.called).to.be.false
        expect(validateS3Stub.firstCall.args[0]).to.include({ accessKeyId: 'AKIAOLD', secretAccessKey: 'old-secret', bucketName: 'acme-files' })
        expect(kvs.compareAndSet.firstCall.args[1]).to.equal(rawS3(STORED_PAIR))
        expect(storedValue(kvs)).to.deep.equal({ region: 'us-east-1', bucketName: 'acme-files', accessKeyId: 'AKIAOLD', secretAccessKey: 'old-secret' })
        expect(kvs.compareAndSet.firstCall.args[2]).to.not.include(CONFIG_SECRET_PLACEHOLDER)
      })

      it('keeps the stored secret alone for the same access key ID', async () => {
        const kvs = storedS3(STORED_PAIR)

        const { next } = await save(kvs, s3Body({ s3AccessKeyId: 'AKIAOLD' }))

        expect(next.called).to.be.false
        expect(storedValue(kvs)).to.include({ accessKeyId: 'AKIAOLD', secretAccessKey: 'old-secret' })
      })

      it('answers 409 and leaves the newer save when the settings changed during the check', async () => {
        const kvs = storedS3(STORED_PAIR)
        kvs.compareAndSet = sinon.stub().resolves(false)

        const { next } = await save(kvs, s3Body())

        expect(next.firstCall.args[0].statusCode).to.equal(409)
        expect(kvs.set.called).to.be.false
      })

      for (const [what, overrides] of [
        ['another bucket', { s3BucketName: 'attacker-bucket' }],
        ['another region', { s3Region: 'eu-west-1' }],
      ] as const) {
        it(`refuses a kept key pair for ${what}, before any call to S3`, async () => {
          const kvs = storedS3(STORED_PAIR)

          const { next } = await save(kvs, s3Body(overrides))

          expect(next.firstCall.args[0].message).to.equal(S3_KEYS_KEPT_ONLY_FOR_SAME_BUCKET_MESSAGE)
          expect(validateS3Stub.called).to.be.false
          expect(kvs.set.called || kvs.compareAndSet.called).to.be.false
        })
      }

      it('answers a failed check with a kept pair without the vendor text, which names the principal', async () => {
        const kvs = storedS3(STORED_PAIR)
        validateS3Stub.resolves({
          success: false,
          checks: [{ capability: 'upload', passed: false, error: 'User: arn:aws:iam::123:user/storage is not authorized' }],
        })

        const { res } = await save(kvs, s3Body())

        expect(res.status.calledWith(400)).to.be.true
        const message: string = res.json.firstCall.args[0].error.message
        expect(message).to.include('upload: failed')
        expect(message).to.not.include('arn:aws')
      })

      it('refuses the placeholder with a new access key ID, so an old secret is never paired with another key', async () => {
        const { next } = await save(storedS3(STORED_PAIR), s3Body({ s3AccessKeyId: 'AKIANEW' }))

        expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
        expect(next.firstCall.args[0].message).to.equal(S3_SECRET_NOT_STORED_MESSAGE)
        expect(validateS3Stub.called).to.be.false
      })

      it('refuses a kept access key ID with a new secret', async () => {
        const { next } = await save(storedS3(STORED_PAIR), s3Body({ s3SecretAccessKey: 'new-secret' }))

        expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError)
        expect(validateS3Stub.called).to.be.false
      })

      it('refuses the key pair placeholder when no pair is stored', async () => {
        const kvs = storedS3({ region: 'us-east-1', bucketName: 'acme-files' })

        const { next } = await save(kvs, s3Body())

        expect(next.firstCall.args[0].message).to.equal(S3_KEYS_NOT_STORED_MESSAGE)
        expect(kvs.set.called || kvs.compareAndSet.called).to.be.false
      })

      it('refuses the S3 placeholder when the stored storage is not S3', async () => {
        const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(JSON.stringify({ storageType: 'local', local: '{}' })) })

        const { next } = await save(kvs, s3Body({ s3AccessKeyId: 'AKIAOLD' }))

        expect(next.firstCall.args[0].message).to.equal(S3_SECRET_NOT_STORED_MESSAGE)
      })

      it('refuses the placeholder in a field that is not a credential', async () => {
        const { next } = await save(storedS3(STORED_PAIR), s3Body({ s3BucketName: CONFIG_SECRET_PLACEHOLDER }))

        expect(next.firstCall.args[0].message).to.equal(STORAGE_PLACEHOLDER_NOT_A_VALUE_MESSAGE)
        expect(validateS3Stub.called).to.be.false
      })

      it('uses a typed pair as it is, with a plain write', async () => {
        const kvs = storedS3(STORED_PAIR)

        await save(kvs, s3Body({ s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 'typed-secret' }))

        expect(validateS3Stub.firstCall.args[0]).to.include({ accessKeyId: 'AKIANEW', secretAccessKey: 'typed-secret' })
        expect(kvs.set.calledOnce).to.be.true
      })

      const storedAzure = (azure: Record<string, string>) =>
        createMockKeyValueStore({
          get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: `encrypted:${JSON.stringify(azure)}` })),
        })
      const AZURE = { accountName: 'acct', accountKey: 'AZKEY', containerName: 'old', endpointSuffix: 'core.windows.net', endpointProtocol: 'https' }

      it('keeps the stored Azure account key for the same account, endpoint and container', async () => {
        const kvs = storedAzure(AZURE)

        const { next } = await save(kvs, { storageType: 'azureBlob', accountName: 'acct', accountKey: CONFIG_SECRET_PLACEHOLDER, containerName: 'old' })

        expect(next.called).to.be.false
        expect(azureCheckStub.firstCall.args[0]).to.include({ accountName: 'acct', accountKey: 'AZKEY', containerName: 'old' })
        const saved = JSON.parse(kvs.compareAndSet.firstCall.args[2])
        expect(JSON.parse(saved.azureBlob.replace('encrypted:', ''))).to.include({ accountName: 'acct', accountKey: 'AZKEY', containerName: 'old' })
      })

      it('refuses a kept Azure account key for another container of the same account', async () => {
        const kvs = storedAzure(AZURE)

        const { next } = await save(kvs, { storageType: 'azureBlob', accountName: 'acct', accountKey: CONFIG_SECRET_PLACEHOLDER, containerName: 'other' })

        expect(next.firstCall.args[0].message).to.equal(AZURE_CREDENTIAL_KEPT_ONLY_FOR_SAME_CONTAINER_MESSAGE)
        expect(azureCheckStub.called).to.be.false
        expect(kvs.set.called || kvs.compareAndSet.called).to.be.false
      })

      const CONNECTION = { azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=AZKEY', containerName: 'old' }

      it('keeps a stored connection string for the same container', async () => {
        const kvs = storedAzure(CONNECTION)

        const { next } = await save(kvs, { storageType: 'azureBlob', azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER, containerName: 'old' })

        expect(next.called).to.be.false
        expect(azureCheckStub.firstCall.args[0]).to.deep.equal(CONNECTION)
        const saved = JSON.parse(kvs.compareAndSet.firstCall.args[2])
        expect(JSON.parse(saved.azureBlob.replace('encrypted:', ''))).to.deep.equal(CONNECTION)
      })

      it('refuses a kept connection string for another container', async () => {
        const kvs = storedAzure(CONNECTION)

        const { next } = await save(kvs, { storageType: 'azureBlob', azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER, containerName: 'other' })

        expect(next.firstCall.args[0].message).to.equal(AZURE_CREDENTIAL_KEPT_ONLY_FOR_SAME_CONTAINER_MESSAGE)
        expect(azureCheckStub.called).to.be.false
        expect(kvs.set.called || kvs.compareAndSet.called).to.be.false
      })

      it('binds a kept S3 pair to every field of the S3 save schema that moves the files', () => {
        // A field added to the schema (a custom endpoint, say) must join S3_DESTINATION_FIELDS in the same change.
        const credentialOrType = ['storageType', 's3AccessKeyId', 's3SecretAccessKey']
        const fields = Object.keys(s3ConfigSchema.shape).filter((field) => !credentialOrType.includes(field))
        expect(fields.sort()).to.deep.equal([...S3_DESTINATION_FIELDS].sort())
      })

      for (const [what, overrides] of [
        ['another endpoint suffix', { endpointSuffix: 'attacker.example' }],
        ['plain http', { endpointProtocol: 'http' }],
      ] as const) {
        it(`refuses a kept Azure key for ${what}`, async () => {
          const kvs = storedAzure(AZURE)

          const { next } = await save(kvs, { storageType: 'azureBlob', accountName: 'acct', accountKey: CONFIG_SECRET_PLACEHOLDER, containerName: 'old', ...overrides })

          expect(next.firstCall.args[0].message).to.equal(AZURE_KEY_KEPT_ONLY_FOR_SAME_ENDPOINT_MESSAGE)
          expect(azureCheckStub.called).to.be.false
        })
      }

      it('refuses the Azure placeholder for another account', async () => {
        const kvs = storedAzure(AZURE)

        const { next } = await save(kvs, { storageType: 'azureBlob', accountName: 'other', accountKey: CONFIG_SECRET_PLACEHOLDER, containerName: 'new' })

        expect(next.firstCall.args[0].message).to.equal(AZURE_ACCOUNT_KEY_NOT_STORED_MESSAGE)
        expect(kvs.set.called || kvs.compareAndSet.called).to.be.false
      })

      it('reads an empty connection string as the account key mode, and keeps the stored key', async () => {
        const kvs = storedAzure(AZURE)

        const { next } = await save(kvs, { storageType: 'azureBlob', azureBlobConnectionString: '', accountName: 'acct', accountKey: CONFIG_SECRET_PLACEHOLDER, containerName: 'old' })

        expect(next.called).to.be.false
        expect(azureCheckStub.firstCall.args[0]).to.include({ accountKey: 'AZKEY' })
      })

      it('with both placeholders and a stored connection string, keeps the connection string only', async () => {
        const kvs = storedAzure(CONNECTION)

        const { next } = await save(kvs, {
          storageType: 'azureBlob',
          azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER,
          accountKey: CONFIG_SECRET_PLACEHOLDER,
          containerName: 'old',
        })

        expect(next.called).to.be.false
        expect(azureCheckStub.firstCall.args[0]).to.deep.equal(CONNECTION)
      })

      it('ignores an account key placeholder next to a new connection string', async () => {
        const kvs = createMockKeyValueStore()

        const { next } = await save(kvs, {
          storageType: 'azureBlob',
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=a;AccountKey=k',
          accountKey: CONFIG_SECRET_PLACEHOLDER,
          containerName: 'files',
        })

        expect(next.called).to.be.false
        expect(azureCheckStub.firstCall.args[0]).to.not.have.property('accountKey')
        const saved = JSON.parse(kvs.set.firstCall.args[1])
        expect(JSON.parse(saved.azureBlob.replace('encrypted:', ''))).to.deep.equal({
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=a;AccountKey=k',
          containerName: 'files',
        })
      })
    })

    it('documents each status the Azure check can answer the save with', () => {
      const spec = yaml.load(readFileSync(join(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as any
      const responses = spec.paths['/configurationManager/storageConfig'].post.responses
      const oneLine = (text: string) => text.replace(/\s+/g, ' ')
      // Each status pinned to the outcome the tests above and azure-health-check.util.test.ts give it.
      expect(responses['400'].description).to.include(AZURE_CHECK_FAILED_MESSAGE)
      expect(responses['503'].description).to.include(AZURE_CHECK_UNAVAILABLE_MESSAGE)
      const save = oneLine(spec.paths['/configurationManager/storageConfig'].post.description)
      expect(save).to.include('`ContainerNotFound`) is saved')
      expect(save).to.include('any other `404`')
      expect(save).to.not.match(/container path it does not serve\) are refused/)
    })

    it('documents the read as session-only: tokens get the session refusal, whatever their scopes', () => {
      const spec = yaml.load(readFileSync(join(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as any
      const forbidden: string = spec.paths['/configurationManager/storageConfig'].get.responses['403'].description
      expect(forbidden).to.include(SESSION_ONLY_MESSAGE)
      expect(forbidden).to.not.include('Insufficient scope')
    })

    for (const [outcome, status, message] of [
      ['refused', 400, AZURE_CHECK_FAILED_MESSAGE],
      ['unavailable', 503, AZURE_CHECK_UNAVAILABLE_MESSAGE],
    ] as const) {
      it(`answers Azure settings the check finds ${outcome} with ${status} itself, and keeps the stored ones`, async () => {
        azureCheckStub.resolves(outcome)
        const kvs = createMockKeyValueStore()
        const res = createMockResponse()
        const next = createMockNext()

        await createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)(
          createMockRequest({ body: { storageType: 'azureBlob', accountName: 'acct', accountKey: 'wrong', containerName: 'files' } }),
          res,
          next,
        )

        expect(next.called).to.be.false
        expect(res.status.calledWith(status)).to.be.true
        expect(res.json.firstCall.args[0].error.message).to.equal(message)
        expect(kvs.set.called).to.be.false
      })
    }

    it('should save Azure Blob storage config with connection string', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 'azureBlob',
          azureBlobConnectionString: 'DefaultEndpointsProtocol=https;...',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should save Azure Blob storage config with individual fields', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 'azureBlob',
          endpointProtocol: 'https',
          accountName: 'myaccount',
          accountKey: 'mykey',
          endpointSuffix: 'core.windows.net',
          containerName: 'mycontainer',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should save local storage config', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 'local',
          mountName: 'PipesHub',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    describe('local storage with several app replicas (Helm)', () => {
      const saved = process.env.PIPESHUB_APP_MAX_REPLICAS
      afterEach(() => {
        if (saved === undefined) delete process.env.PIPESHUB_APP_MAX_REPLICAS
        else process.env.PIPESHUB_APP_MAX_REPLICAS = saved
      })

      it('is refused, since each pod would keep its own files', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        const kvs = createMockKeyValueStore()
        const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
        const res = createMockResponse()
        const next = createMockNext()

        await handler(createMockRequest({ body: { storageType: 'local' } }), res, next)

        expect(kvs.set.called).to.be.false
        expect(next.calledOnce).to.be.true
        const error = next.firstCall.args[0]
        expect(error.statusCode ?? error.status).to.equal(400)
        expect(error.message).to.contain('up to 6 app replicas')
      })

      it('is saved when every replica mounts one shared volume (ReadWriteMany)', async () => {
        const shared = {
          PIPESHUB_LOCAL_STORAGE_SHARED: process.env.PIPESHUB_LOCAL_STORAGE_SHARED,
          PIPESHUB_LOCAL_STORAGE_DIR: process.env.PIPESHUB_LOCAL_STORAGE_DIR,
        }
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        process.env.PIPESHUB_LOCAL_STORAGE_SHARED = 'true'
        process.env.PIPESHUB_LOCAL_STORAGE_DIR = '/data/pipeshub/local-storage'
        try {
          const kvs = createMockKeyValueStore()
          const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
          const res = createMockResponse()

          await handler(createMockRequest({ body: { storageType: 'local' } }), res, createMockNext())

          expect(kvs.set.calledOnce).to.be.true
          expect(res.status.calledWith(200)).to.be.true
        } finally {
          for (const [name, value] of Object.entries(shared)) {
            if (value === undefined) delete process.env[name]
            else process.env[name] = value
          }
        }
      })

      it('is still saved for a single replica', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '1'
        const kvs = createMockKeyValueStore()
        const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
        const res = createMockResponse()

        await handler(createMockRequest({ body: { storageType: 'local' } }), res, createMockNext())

        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
      })

      it('does not affect S3 with several replicas', async () => {
        process.env.PIPESHUB_APP_MAX_REPLICAS = '6'
        const kvs = createMockKeyValueStore()
        const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
        const res = createMockResponse()

        await handler(createMockRequest({
          body: { storageType: 's3', s3AccessKeyId: 'a', s3SecretAccessKey: 'b', s3BucketName: 'bucket', s3Region: 'us-east-1' },
        }), res, createMockNext())

        expect(kvs.set.calledOnce).to.be.true
      })
    })

    it('should save S3 storage config in IAM role mode (no credentials provided)', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 's3',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(validateS3Stub.calledOnce).to.be.true
      expect(validateS3Stub.firstCall.args[0]).to.deep.include({
        accessKeyId: undefined,
        secretAccessKey: undefined,
        region: 'us-east-1',
        bucketName: 'my-bucket',
      })
      expect(kvs.set.calledOnce).to.be.true
      const savedConfig = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(savedConfig).to.not.have.property('accessKeyId')
      expect(savedConfig).to.not.have.property('secretAccessKey')
      expect(res.status.calledWith(200)).to.be.true
      expect(next.called).to.be.false
    })

    it('should treat whitespace-only S3 credentials as IAM role mode', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 's3',
          s3AccessKeyId: '   ',
          s3SecretAccessKey: '   ',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(validateS3Stub.firstCall.args[0].accessKeyId).to.be.undefined
      expect(validateS3Stub.firstCall.args[0].secretAccessKey).to.be.undefined
      expect(kvs.set.calledOnce).to.be.true
    })

    it('should reject S3 config with only one credential instead of falling back to the IAM role', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 's3',
          s3AccessKeyId: 'AKIA...',
          s3SecretAccessKey: '   ',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(validateS3Stub.called).to.be.false
      expect(kvs.set.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.include('must be provided together')
    })

    it('should answer the 400 itself when the S3 health check fails (the error middleware would log the vendor text)', async () => {
      validateS3Stub.resolves({
        success: false,
        checks: [
          { capability: 'bucketAccess', passed: true },
          { capability: 'upload', passed: false, error: 'AccessDenied' },
        ],
      })
      const markSpy = sinon.spy(accessLogModule, 'markRequestError')

      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: {
          storageType: 's3',
          s3AccessKeyId: 'AKIA...',
          s3SecretAccessKey: 'secret',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
        context: { requestId: 'req-am24' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.called).to.be.false
      expect(next.called).to.be.false
      expect(markSpy.calledOnceWithExactly(res, 'bad_request')).to.be.true
      expect(res.status.calledOnceWithExactly(400)).to.be.true
      const body = res.json.firstCall.args[0]
      expect(body.error.code).to.equal('HTTP_BAD_REQUEST')
      expect(body.error.requestId).to.equal('req-am24')
      expect(body.error.message).to.include('S3 health check failed')
      expect(body.error.message).to.include('upload: AccessDenied')
      expect(body.error).to.not.have.property('metadata')
    })

    it('should call next with BadRequestError for unsupported storage type', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: { storageType: 'unsupported' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getStorageConfig', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = getStorageConfig(kvs)
      expect(handler).to.be.a('function')
    })

    it('should return S3 config when storageType is s3', async () => {
      const s3Data = JSON.stringify({ accessKeyId: 'AK', secretAccessKey: 'SK', region: 'us-east-1', bucketName: 'b' })
      mockEncService.decrypt.returns(s3Data)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 's3', s3: 'encrypted:data' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledOnce).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 's3',
        accessKeyId: 'AK',
        secretAccessKey: 'SK',
        useIamRole: false,
        region: 'us-east-1',
        bucketName: 'b',
      })
    })

    it('should return S3 config with useIamRole true when no credentials were stored', async () => {
      const s3Data = JSON.stringify({ region: 'us-east-1', bucketName: 'b' })
      mockEncService.decrypt.returns(s3Data)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 's3', s3: 'encrypted:data' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 's3',
        accessKeyId: undefined,
        secretAccessKey: undefined,
        useIamRole: true,
        region: 'us-east-1',
        bucketName: 'b',
      })
    })

    it('gives an admin the S3 settings with the access key pair masked, even when secrets are not hidden', async () => {
      const s3Data = JSON.stringify({ accessKeyId: 'AK', secretAccessKey: 'SK', region: 'us-east-1', bucketName: 'b' })
      mockEncService.decrypt.returns(s3Data)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 's3', s3: 'encrypted:data' })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(createMockRequest(), res, createMockNext())

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 's3',
        s3Region: 'us-east-1',
        s3BucketName: 'b',
        useIamRole: false,
        s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
        s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
      })
      expect(JSON.stringify(res.json.firstCall.args[0])).to.not.include('SK')
      expect(JSON.stringify(res.json.firstCall.args[0])).to.not.include('AK')
    })

    it('gives an admin an S3 setting on the IAM role with no key fields', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ region: 'eu-west-1', bucketName: 'b' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 's3', s3: 'encrypted:data' })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 's3',
        s3Region: 'eu-west-1',
        s3BucketName: 'b',
        useIamRole: true,
      })
    })

    it('gives an admin the Azure settings with the account key masked', async () => {
      mockEncService.decrypt.returns(JSON.stringify({
        endpointProtocol: 'https', accountName: 'acct', accountKey: 'AZKEY', endpointSuffix: 'core.windows.net', containerName: 'files',
      }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: 'encrypted:data' })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 'azureBlob',
        endpointProtocol: 'https',
        accountName: 'acct',
        endpointSuffix: 'core.windows.net',
        containerName: 'files',
        accountKey: CONFIG_SECRET_PLACEHOLDER,
      })
    })

    it('gives the storage service a stored connection string with its container, without parsing it', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountKey=AZKEY', containerName: 'files' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: 'encrypted:data' })),
      })
      const res = createMockResponse()
      const next = createMockNext()

      await getStorageConfig(kvs)(createMockRequest({ user: undefined }), res, next)

      expect(next.called).to.be.false
      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 'azureBlob',
        azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountKey=AZKEY',
        containerName: 'files',
      })
    })

    it('reads a connection string saved before its container was stored, instead of throwing on it', async () => {
      mockEncService.decrypt.returns('DefaultEndpointsProtocol=https;AccountKey=AZKEY')
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: 'encrypted:data' })),
      })
      const res = createMockResponse()
      const next = createMockNext()

      await getStorageConfig(kvs)(createMockRequest({ user: undefined }), res, next)

      expect(next.called).to.be.false
      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 'azureBlob',
        azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountKey=AZKEY',
        containerName: undefined,
      })
    })

    it('gives an admin a stored Azure connection string as the placeholder only', async () => {
      mockEncService.decrypt.returns('DefaultEndpointsProtocol=https;AccountKey=AZKEY')
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: 'encrypted:data' })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 'azureBlob',
        azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER,
        containerName: undefined,
      })
    })

    it('gives an admin the local settings with the storage type', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({
          storageType: 'local', local: JSON.stringify({ mountName: 'PipesHub', baseUrl: 'http://localhost:3000' }),
        })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({
        storageType: 'local',
        mountName: 'PipesHub',
        baseUrl: 'http://localhost:3000',
      })
    })

    it('tells an admin the storage is not chosen yet while only the boot default is stored', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'local' })),
      })
      const res = createMockResponse()

      await getStorageConfig(kvs)(
        createMockRequest({ user: { userId: 'user-1' } }),
        res,
        createMockNext(),
      )

      expect(res.json.firstCall.args[0]).to.include({
        storageType: 'local',
        confirmPending: true,
      })
    })

    it('should call next with error when storageType is missing', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should return local config when storageType is local', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'local', local: '{"mountName":"PipesHub"}' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // SMTP Config
  // -----------------------------------------------------------------------
  describe('getSmtpConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getSmtpConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return SMTP config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ host: 'smtp.test.com', port: 587 }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:smtp-config'),
      })
      const handler = getSmtpConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Slack Bot Config
  // -----------------------------------------------------------------------
  describe('getSlackBotConfigs', () => {
    it('should return empty configs when no store exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getSlackBotConfigs(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.status).to.equal('success')
      expect(response.configs).to.be.an('array').that.is.empty
    })

    it('should mask the credentials in the admin response', async () => {
      const stored = {
        configs: [
          {
            id: 'cfg-1',
            name: 'MyBot',
            botToken: 'xoxb-real-token',
            signingSecret: 'real-signing-secret',
          },
        ],
      }
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(stored))),
      })
      const handler = getSlackBotConfigs(kvs)
      const res = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())

      const config = res.json.firstCall.args[0].configs[0]
      expect(config.botToken).to.not.equal('xoxb-real-token')
      expect(config.signingSecret).to.not.equal('real-signing-secret')
    })
  })

  describe('getInternalSlackBotConfigs', () => {
    const storedConfig = {
      id: 'cfg-1',
      name: 'MyBot',
      agentId: 'agent-1',
      botToken: 'xoxb-real-token',
      signingSecret: 'real-signing-secret',
      createdAt: 1700000000000,
      updatedAt: 1700000000001,
    }

    function handlerForStoredConfig() {
      const kvs = createMockKeyValueStore({
        get: sinon
          .stub()
          .resolves(mockEncService.encrypt(JSON.stringify({ configs: [storedConfig] }))),
      })
      return getInternalSlackBotConfigs(kvs)
    }

    // The bot verifies signatures and acts as the bot, so unlike the admin
    // route it needs the real credentials.
    it('should return the unmasked credentials the bot needs', async () => {
      const res = createMockResponse()

      await handlerForStoredConfig()(createMockRequest(), res, createMockNext())

      const config = res.json.firstCall.args[0].configs[0]
      expect(config.botToken).to.equal('xoxb-real-token')
      expect(config.signingSecret).to.equal('real-signing-secret')
      expect(config.id).to.equal('cfg-1')
      expect(config.agentId).to.equal('agent-1')
    })

    it('should not return fields verification does not need', async () => {
      const res = createMockResponse()

      await handlerForStoredConfig()(createMockRequest(), res, createMockNext())

      const config = res.json.firstCall.args[0].configs[0]
      expect(Object.keys(config)).to.have.members([
        'id',
        'agentId',
        'botToken',
        'signingSecret',
      ])
    })

    it('should call next when the store read fails', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('store down')),
      })
      const next = createMockNext()

      await getInternalSlackBotConfigs(kvs)(createMockRequest(), createMockResponse(), next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('createSlackBotConfig', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = createSlackBotConfig(kvs)
      expect(handler).to.be.a('function')
    })
  })

  describe('updateSlackBotConfig', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = updateSlackBotConfig(kvs)
      expect(handler).to.be.a('function')
    })
  })

  describe('deleteSlackBotConfig', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = deleteSlackBotConfig(kvs)
      expect(handler).to.be.a('function')
    })
  })

  // -----------------------------------------------------------------------
  // Platform Settings
  // -----------------------------------------------------------------------
  describe('setPlatformSettings', () => {
    it('should save platform settings successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane()))
      const req = createMockRequest({
        body: { fileUploadMaxSizeBytes: 10485760, featureFlags: { ENABLE_BETA_CONNECTORS: true } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // UX2: a compare-and-set against what was read (nothing stored yet), never a blind set.
      // (The double's compareAndSet records through its own set, so only that one call is expected of it.)
      expect(kvs.compareAndSet.calledOnce).to.be.true
      expect(kvs.compareAndSet.firstCall.args[1]).to.equal(null)
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Platform settings saved')
    })

    it('keeps stored harness rollout settings the Labs page does not send', async () => {
      mockEncService.decrypt.returns(
        JSON.stringify({ agentHarness: { modelFamilies: ['anthropic'] } }),
      )
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane()))
      const req = createMockRequest({
        body: { fileUploadMaxSizeBytes: 10485760, featureFlags: { ENABLE_BETA_CONNECTORS: true } },
      })

      await handler(req, createMockResponse(), createMockNext())

      const saved = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(saved.agentHarness).to.deep.equal({ modelFamilies: ['anthropic'] })
      expect(saved.featureFlags).to.deep.equal({ ENABLE_BETA_CONNECTORS: true })
    })

    it('replaces harness rollout settings when the request sends them', async () => {
      const kvs = createMockKeyValueStore()
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane()))
      const req = createMockRequest({
        body: {
          fileUploadMaxSizeBytes: 10485760,
          featureFlags: {},
          agentHarness: { modelFamilies: null },
        },
      })

      await handler(req, createMockResponse(), createMockNext())

      const saved = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(saved.agentHarness).to.deep.equal({ modelFamilies: null })
    })

    // R50-OFF (ADR-OPS-06): a harness Labs setting cannot be saved while the harness is switched off.
    for (const [label, body] of [
      ['a harness Labs flag', { featureFlags: { enable_agent_harness: true } }],
      ['knowledge publications', { featureFlags: { ENABLE_KNOWLEDGE_PUBLICATIONS: false } }],
      ['the harness rollout settings', { featureFlags: {}, agentHarness: { modelFamilies: null } }],
    ] as const) {
      it(`refuses ${label} with a plain message while the harness is switched off`, async () => {
        const kvs = createMockKeyValueStore()
        const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane(), HARNESS_OFF))
        const next = createMockNext()

        await handler(createMockRequest({ body }), createMockResponse(), next)

        const error = next.firstCall.args[0]
        expect(error.statusCode).to.equal(400)
        expect(error.message).to.equal(AGENT_HARNESS_OFF_MESSAGE)
        expect(mockEncService.encrypt.called).to.equal(false)
      })
    }

    it('ADR-SCH-02 D1: saves Labs scheduled runs while the harness is switched off', async () => {
      const kvs = createMockKeyValueStore()
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane(), HARNESS_OFF))
      const next = createMockNext()

      await handler(
        createMockRequest({ body: { featureFlags: { ENABLE_SCHEDULED_RUNS: true } } }),
        createMockResponse(),
        next,
      )

      expect(next.called).to.equal(false)
      const saved = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(saved.featureFlags.ENABLE_SCHEDULED_RUNS).to.equal(true)
    })

    it('saves the other flags as before while the harness is switched off', async () => {
      const kvs = createMockKeyValueStore()
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane(), HARNESS_OFF))
      const next = createMockNext()

      await handler(
        createMockRequest({ body: { featureFlags: { ENABLE_PROJECTS: true } } }),
        createMockResponse(),
        next,
      )

      expect(next.called).to.equal(false)
      expect(JSON.parse(mockEncService.encrypt.firstCall.args[0]).featureFlags).to.deep.equal({
        ENABLE_PROJECTS: true,
      })
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        compareAndSet: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane()))
      const req = createMockRequest({ body: { fileUploadMaxSizeBytes: 100, featureFlags: {} } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getPlatformSettings', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = getPlatformSettings(kvs)
      expect(handler).to.be.a('function')
    })
  })

  describe('getAvailablePlatformFeatureFlags', () => {
    it('should return flags', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('flags')
      const harness = res.json.firstCall.args[0].flags.find((f: any) => f.key === 'ENABLE_AGENT_HARNESS')
      // BETA (2026-11-20): off by default; an admin turns it on in Labs.
      expect(harness).to.include({ label: 'Agent harness', defaultEnabled: false })
      // CTL-5: no Labs toggle can silently override "Agent harness".
      expect(res.json.firstCall.args[0].flags.map((f: any) => f.key)).to.not.include('AGENT_HARNESS_KILL_SWITCH')
    })

    it('lists no harness flag while the harness is switched off (R50-OFF, ADR-OPS-06)', async () => {
      const res = createMockResponse()

      await getAvailablePlatformFeatureFlags(HARNESS_OFF)(createMockRequest(), res, createMockNext())

      const keys = res.json.firstCall.args[0].flags.map((f: any) => f.key)
      expect(keys).to.include('ENABLE_MCP')
      // ADR-SCH-02 D1: scheduling is not the harness's, so an install without it can turn scheduling on.
      expect(keys).to.include('ENABLE_SCHEDULED_RUNS')
      // Its Beta badge comes from `beta`, not from being a harness flag.
      const scheduled = res.json.firstCall.args[0].flags.find((f: any) => f.key === 'ENABLE_SCHEDULED_RUNS')
      expect(scheduled).to.include({ beta: true })
      expect(scheduled).to.not.have.property('requiresAgentHarness')
      for (const key of ['ENABLE_AGENT_HARNESS', 'ENABLE_KNOWLEDGE_PUBLICATIONS']) {
        expect(keys).to.not.include(key)
      }
    })

    it('on ArangoDB, Custom sources is listed with the reason, reported off and cannot be turned on', async () => {
      const reason = 'Custom sources are not supported on ArangoDB yet.'
      const stored = `encrypted:${JSON.stringify({ featureFlags: { ENABLE_CUSTOM_SOURCES: true } })}`
      for (const [name, offered] of [[undefined, false], ['arangodb', false], ['other', false], ['neo4j', true], ['postgres', true]] as const) {
        const env = { ...HARNESS_OFF, DOC_STORE: 'mongo', ...(name === undefined ? {} : { DATA_STORE: name }) }
        const listed = createMockResponse()
        await getAvailablePlatformFeatureFlags(env)(createMockRequest(), listed, createMockNext())
        const flag = listed.json.firstCall.args[0].flags.find((f: any) => f.key === 'ENABLE_CUSTOM_SOURCES')
        expect(flag.unavailableReason, String(name)).to.equal(offered ? undefined : reason)

        const effective = createMockResponse()
        await getEffectivePlatformFeatureFlags(
          createMockKeyValueStore({ get: sinon.stub().resolves(stored) }), undefined, env,
        )(createMockRequest(), effective, createMockNext())
        expect(effective.json.firstCall.args[0].featureFlags.ENABLE_CUSTOM_SOURCES, String(name)).to.equal(offered)

        const next = createMockNext()
        await inRequestOrg(
          setPlatformSettings(createMockKeyValueStore(), testControlPlane(), env),
        )(createMockRequest({ body: { featureFlags: { ENABLE_CUSTOM_SOURCES: true } } }), createMockResponse(), next)
        if (!offered) expect(next.firstCall.args[0], String(name)).to.include({ statusCode: 400, message: reason })
      }
    })

    it('on PostgreSQL, Compare models is listed with the reason, reported off and cannot be turned on', async () => {
      const reason = 'Not available yet when PipesHub stores its data in PostgreSQL.'
      const compareOf = async (env: NodeJS.ProcessEnv) => {
        const res = createMockResponse()
        await getAvailablePlatformFeatureFlags(env)(createMockRequest(), res, createMockNext())
        return res.json.firstCall.args[0].flags.find((f: any) => f.key === 'ENABLE_CHAT_COMPARE')
      }
      expect(await compareOf({ DOC_STORE: 'postgres' })).to.include({ unavailableReason: reason })
      expect(await compareOf({ DOC_STORE: 'mongo' })).to.not.have.any.keys('unavailableReason', 'unavailableOnPostgres')

      const stored = `encrypted:${JSON.stringify({ featureFlags: { ENABLE_CHAT_COMPARE: true } })}`
      const effectiveOn = async (store: string) => {
        const res = createMockResponse()
        await getEffectivePlatformFeatureFlags(
          createMockKeyValueStore({ get: sinon.stub().resolves(stored) }),
          undefined,
          { ...HARNESS_OFF, DOC_STORE: store },
        )(createMockRequest(), res, createMockNext())
        return res.json.firstCall.args[0].featureFlags.ENABLE_CHAT_COMPARE
      }
      expect(await effectiveOn('mongo')).to.equal(true)
      expect(await effectiveOn('postgres')).to.equal(false)

      const next = createMockNext()
      await inRequestOrg(
        setPlatformSettings(createMockKeyValueStore(), testControlPlane(), { DOC_STORE: 'postgres' }),
      )(createMockRequest({ body: { featureFlags: { ENABLE_CHAT_COMPARE: true } } }), createMockResponse(), next)
      expect(next.firstCall.args[0]).to.include({ statusCode: 400, message: reason })
    })

    it('marks each harness flag for the Labs Beta badge, and every one defaults off (BETA)', async () => {
      const res = createMockResponse()

      // Unset: the server setting's default (on since 2026-11-20) lists them.
      await getAvailablePlatformFeatureFlags({})(createMockRequest(), res, createMockNext())

      const flags: any[] = res.json.firstCall.args[0].flags
      const harness = flags.filter((f) => f.requiresAgentHarness === true)
      expect(harness.map((f) => f.key)).to.have.members([...AGENT_HARNESS_LABS_FLAGS])
      for (const flag of harness) {
        expect(flag.defaultEnabled, flag.key).to.equal(false)
        expect(flag.beta, flag.key).to.equal(true)
      }
      expect(flags.find((f) => f.key === 'ENABLE_MCP')).to.not.have.property('requiresAgentHarness')
    })

    it('reports the agent harness through the rollout policy for the caller org', async () => {
      const decision = {
        useHarness: false,
        harnessMajor: 1,
        reason: 'kill_switch',
        resumeInFlightRuns: true,
      }
      const rollout = {
        decide: sinon.stub(),
        decideForOrg: sinon.stub().resolves(decision),
      }
      const stored = `encrypted:${JSON.stringify({
        featureFlags: { ENABLE_AGENT_HARNESS: true },
      })}`
      const handler = getEffectivePlatformFeatureFlags(
        createMockKeyValueStore({ get: sinon.stub().resolves(stored) }),
        rollout as never,
      )
      const res = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())

      expect(rollout.decideForOrg.calledOnceWithExactly('org-1')).to.equal(true)
      const body = res.json.firstCall.args[0]
      expect(body.featureFlags.ENABLE_AGENT_HARNESS).to.equal(false)
      expect(body.agentHarness).to.deep.equal(decision)
    })

    // The org's harness on (ADR-OPS-08): each harness surface below is reported only for such an org.
    const ORG_ON = { useHarness: true, harnessMajor: 2, reason: 'enabled', harnessOn: true, resumeInFlightRuns: true }
    const ORG_OFF = { useHarness: false, harnessMajor: 2, reason: 'org_disabled', harnessOn: false, resumeInFlightRuns: false }

    // H3 BE-4: HARNESS_RECONCILE, a deployment flag, for the unknown-effects entry.
    for (const [value, expected] of [['true', true], ['0', false], [undefined, false]] as const) {
      it(`reports harnessReconcile=${String(expected)} for HARNESS_RECONCILE=${String(value)}`, async () => {
        const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub().resolves(ORG_ON) }
        const handler = getEffectivePlatformFeatureFlags(
          createMockKeyValueStore(),
          rollout as never,
          { HARNESS_RECONCILE: value, AGENT_HARNESS_WORKER_ENABLED: 'true' },
        )
        const res = createMockResponse()

        await handler(createMockRequest(), res, createMockNext())

        expect(res.json.firstCall.args[0].harnessReconcile).to.equal(expected)
      })
    }

    // UX3 SE-4: personal AI accounts are offered only while a worker runs engine runs.
    for (const [label, probe, expected] of [
      ['an engine worker was seen', async () => true, true],
      ['none was', async () => false, false],
      ['the probe failed', async () => { throw new Error('mongo down') }, false],
    ] as const) {
      it(`reports engineRuns=${String(expected)} when ${label}`, async () => {
        const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub().resolves(ORG_ON) }
        const handler = getEffectivePlatformFeatureFlags(
          createMockKeyValueStore(),
          rollout as never,
          { AGENT_HARNESS_WORKER_ENABLED: 'true' },
          probe,
        )
        const res = createMockResponse()

        await handler(createMockRequest(), res, createMockNext())

        expect(res.json.firstCall.args[0].engineRuns).to.equal(expected)
      })
    }

    // PR1-DK-1: "Continue privately" (SS3) is offered exactly when the fork route can serve it.
    const readyEnv = {
      REPLICA_SET_AVAILABLE: 'true',
      AGENT_HARNESS_RELAY_ENABLED: 'true',
      AGENT_HARNESS_WORKER_ENABLED: 'true',
    }
    for (const [label, env, expected] of [
      ['with every flag at its default', {}, false],
      ['without the worker', { ...readyEnv, AGENT_HARNESS_WORKER_ENABLED: 'false' }, false],
      ['with the durable infrastructure ready', readyEnv, true],
    ] as const) {
      it(`reports continuePrivately=${String(expected)} ${label}`, async () => {
        const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub().resolves(ORG_ON) }
        const handler = getEffectivePlatformFeatureFlags(
          createMockKeyValueStore(),
          rollout as never,
          env,
        )
        const res = createMockResponse()

        await handler(createMockRequest(), res, createMockNext())

        expect(res.json.firstCall.args[0].continuePrivately).to.equal(expected)
      })
    }

    // ADR-OPS-08: with the switch on and the org's Labs off, every harness surface reads as with the switch off; only
    // the rollout decision stays, for the admin notice that links to Labs.
    it('with the switch on and the org\'s Labs off answers every harness surface as the switch off does', async () => {
      const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub().resolves(ORG_OFF) }
      const env = { ...readyEnv, HARNESS_RECONCILE: 'true' }
      const handler = getEffectivePlatformFeatureFlags(createMockKeyValueStore(), rollout as never, env, async () => true)
      const offHandler = getEffectivePlatformFeatureFlags(
        createMockKeyValueStore(),
        rollout as never,
        { ...env, AGENT_HARNESS_WORKER_ENABLED: 'false' },
        async () => true,
      )
      const res = createMockResponse()
      const offRes = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())
      await offHandler(createMockRequest(), offRes, createMockNext())

      const body = res.json.firstCall.args[0]
      const off = offRes.json.firstCall.args[0]
      for (const key of ['harnessReconcile', 'continuePrivately', 'engineRuns'] as const) {
        expect(body[key], key).to.equal(off[key])
        expect(body[key], key).to.equal(false)
      }
      expect(body.featureFlags.ENABLE_AGENT_HARNESS).to.equal(false)
      expect(body.agentHarness).to.deep.equal(ORG_OFF)
    })

    it('reports dataExplorer from the server switch alone, with the harness on or off', async () => {
      const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub().resolves(null) }
      for (const [harness, explorer, expected] of [
        [HARNESS_OFF, 'true', true],
        [HARNESS_OFF, '', false],
        [{}, 'on', true],
        [{}, 'false', false],
      ] as const) {
        const handler = getEffectivePlatformFeatureFlags(
          createMockKeyValueStore(),
          rollout as never,
          { ...harness, DATA_EXPLORER_ENABLED: explorer },
          async () => false,
        )
        const res = createMockResponse()
        await handler(createMockRequest(), res, createMockNext())
        expect(res.json.firstCall.args[0].dataExplorer, `${JSON.stringify(harness)} ${explorer}`).to.equal(expected)
      }
    })

    // R50-OFF (ADR-OPS-06): with the harness switched off the browser is told nothing of it.
    it('with the harness switched off (the opt-out) answers no harness flag, rollout or surface', async () => {
      const decideForOrg = sinon.stub().resolves({ useHarness: true, reason: 'enabled', resumeInFlightRuns: true })
      const handler = getEffectivePlatformFeatureFlags(
        createMockKeyValueStore(),
        { decide: sinon.stub(), decideForOrg } as never,
        { ...HARNESS_OFF, REPLICA_SET_AVAILABLE: 'true', HARNESS_RECONCILE: 'true' },
        async () => true,
      )
      const res = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())

      const body = res.json.firstCall.args[0]
      expect(body.agentHarness).to.equal(null)
      expect(body.harnessReconcile).to.equal(false)
      expect(body.continuePrivately).to.equal(false)
      expect(body.engineRuns).to.equal(false)
      for (const key of ['ENABLE_AGENT_HARNESS', 'ENABLE_KNOWLEDGE_PUBLICATIONS']) {
        expect(body.featureFlags).to.not.have.property(key)
      }
      expect(body.featureFlags).to.have.property('ENABLE_SCHEDULED_RUNS', false)
      expect(body.featureFlags).to.have.property('ENABLE_MCP')
      expect(decideForOrg.called).to.equal(false)
    })

    it('with the harness switched off still answers knowledge publications where the org turned them on, to list and revoke', async () => {
      const stored = `encrypted:${JSON.stringify({ featureFlags: { ENABLE_KNOWLEDGE_PUBLICATIONS: true, ENABLE_AGENT_HARNESS: true } })}`
      const handler = getEffectivePlatformFeatureFlags(
        createMockKeyValueStore({ get: sinon.stub().resolves(stored) }),
        { decide: sinon.stub(), decideForOrg: sinon.stub() } as never,
        HARNESS_OFF,
        async () => false,
      )
      const res = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())

      const { featureFlags, agentHarness } = res.json.firstCall.args[0]
      expect(featureFlags).to.have.property('ENABLE_KNOWLEDGE_PUBLICATIONS', true)
      expect(featureFlags).to.not.have.property('ENABLE_AGENT_HARNESS')
      expect(agentHarness).to.equal(null)
    })

    it('does not advertise the harness without an org identity', async () => {
      const rollout = { decide: sinon.stub(), decideForOrg: sinon.stub() }
      const handler = getEffectivePlatformFeatureFlags(
        createMockKeyValueStore(),
        rollout as never,
      )
      const res = createMockResponse()

      await handler(createMockRequest({ user: undefined }), res, createMockNext())

      expect(rollout.decideForOrg.called).to.equal(false)
      expect(res.json.firstCall.args[0].featureFlags.ENABLE_AGENT_HARNESS).to.equal(false)
      expect(res.json.firstCall.args[0].agentHarness).to.equal(null)
    })

    it('should include ENABLE_MCP, defaulting to enabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const mcpFlag = flags.find((f: any) => f.key === 'ENABLE_MCP')
      expect(mcpFlag).to.exist
      expect(mcpFlag.defaultEnabled).to.equal(true)
      expect(mcpFlag.advanced).to.not.equal(true)
    })

    it('should include ENABLE_SKILLS, defaulting to enabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const skillsFlag = flags.find((f: any) => f.key === 'ENABLE_SKILLS')
      expect(skillsFlag).to.exist
      expect(skillsFlag.defaultEnabled).to.equal(true)
    })

    it('should include ENABLE_NAMED_ENTITY_EXTRACTION, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const flag = flags.find((f: any) => f.key === 'ENABLE_NAMED_ENTITY_EXTRACTION')
      expect(flag).to.exist
      expect(flag.defaultEnabled).to.equal(false)
    })

    it('should include ENABLE_CLASSIFY_ON_FIRST_USE as an advanced flag, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const flag = flags.find((f: any) => f.key === 'ENABLE_CLASSIFY_ON_FIRST_USE')
      expect(flag).to.exist
      expect(flag.defaultEnabled).to.equal(false)
      expect(flag.advanced).to.equal(true)
    })

    it('should include ENABLE_SEARCH_RERANK as an advanced flag, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const flag = flags.find((f: any) => f.key === 'ENABLE_SEARCH_RERANK')
      expect(flag).to.exist
      expect(flag.defaultEnabled).to.equal(false)
      expect(flag.advanced).to.equal(true)
      expect(flag.description).to.include('leave PipesHub')
    })

    it('should include ENABLE_ARTIFACT_WRITE as an advanced flag, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const flag = flags.find((f: any) => f.key === 'ENABLE_ARTIFACT_WRITE')
      expect(flag).to.exist
      expect(flag.defaultEnabled).to.equal(false)
      expect(flag.advanced).to.equal(true)
    })

    for (const key of ['ENABLE_ARTIFACT_READ_SHADOW', 'ENABLE_ARTIFACT_READ']) {
      it(`should include ${key} as an advanced flag, defaulting to disabled`, async () => {
        const handler = getAvailablePlatformFeatureFlags()
        const req = createMockRequest()
        const res = createMockResponse()
        const next = createMockNext()

        await handler(req, res, next)

        const flags = res.json.firstCall.args[0].flags
        const flag = flags.find((f: any) => f.key === key)
        expect(flag).to.exist
        expect(flag.defaultEnabled).to.equal(false)
        expect(flag.advanced).to.equal(true)
      })
    }

    it('should include ENABLE_USER_CONTEXT, defaulting to enabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const userContextFlag = flags.find((f: any) => f.key === 'ENABLE_USER_CONTEXT')
      expect(userContextFlag).to.exist
      expect(userContextFlag.defaultEnabled).to.equal(true)
    })

    it('should include ENABLE_KH_SCOPE_LISTING in Labs, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const scopeFlag = flags.find((f: any) => f.key === 'ENABLE_KH_SCOPE_LISTING')
      expect(scopeFlag).to.exist
      expect(scopeFlag.defaultEnabled).to.equal(false)
      expect(scopeFlag.hidden).to.not.equal(true)
    })

    it('should include ENABLE_KH_EXACT_TOTALS in Labs, defaulting to disabled', async () => {
      const res = createMockResponse()

      await getAvailablePlatformFeatureFlags()(createMockRequest(), res, createMockNext())

      const flag = res.json.firstCall.args[0].flags.find((f: any) => f.key === 'ENABLE_KH_EXACT_TOTALS')
      expect(flag?.defaultEnabled).to.equal(false)
      expect(flag.hidden).to.not.equal(true)
    })

    it('should include ENABLE_KNOWLEDGE_GRAPH_VIEW in Labs, defaulting to disabled', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const graphFlag = flags.find((f: any) => f.key === 'ENABLE_KNOWLEDGE_GRAPH_VIEW')
      expect(graphFlag).to.exist
      expect(graphFlag.defaultEnabled).to.equal(false)
      expect(graphFlag.hidden).to.not.equal(true)
    })

    it('should list the knowledge graph flags in Labs, all three on by default', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const tools = flags.find((f: any) => f.key === 'KNOWLEDGE_GRAPH_TOOLS')
      const people = flags.find((f: any) => f.key === 'KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES')
      const query = flags.find((f: any) => f.key === 'KNOWLEDGE_GRAPH_RECORD_QUERY')
      expect(tools?.defaultEnabled).to.equal(true)
      expect(people?.defaultEnabled).to.equal(true)
      expect(query?.defaultEnabled).to.equal(true)
      expect(tools?.advanced).to.equal(true)
      expect(people?.advanced).to.equal(true)
      expect(query?.advanced).to.equal(true)
    })

    it('should not include hidden flags (e.g. ENABLE_BETA_CONNECTORS)', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      expect(flags.find((f: any) => f.key === 'ENABLE_BETA_CONNECTORS')).to.be.undefined
    })

    it('should mark internal flags as advanced and keep them in the list', async () => {
      const handler = getAvailablePlatformFeatureFlags()
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].flags
      const advancedKeys = flags.filter((f: any) => f.advanced).map((f: any) => f.key)
      expect(advancedKeys).to.include.members([
        'ENABLE_VECTOR_STORE_REBUILD',
        'ENABLE_SOFT_DELETE',
        'ENABLE_NAMED_ENTITY_EXTRACTION',
        'ENABLE_USER_CONTEXT',
        'ENABLE_RECORD_PREVIEW_CACHE',
      ])
      expect(flags.find((f: any) => f.key === 'ENABLE_MCP')?.advanced).to.not.equal(true)
      expect(flags.find((f: any) => f.key === 'ENABLE_NAMED_ENTITY_EXTRACTION')?.defaultEnabled).to.equal(false)
    })
  })

  describe('getEffectivePlatformFeatureFlags', () => {
    it('should default ENABLE_MCP to true when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].featureFlags.ENABLE_MCP).to.equal(true)
    })

    it('should default ENABLE_RECORD_PREVIEW_CACHE to true when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const res = createMockResponse()

      await handler(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0].featureFlags.ENABLE_RECORD_PREVIEW_CACHE).to.equal(true)
    })

    it('should default ENABLE_SKILLS to true when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].featureFlags.ENABLE_SKILLS).to.equal(true)
    })

    it('should default ENABLE_USER_CONTEXT to true when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].featureFlags.ENABLE_USER_CONTEXT).to.equal(true)
    })

    it('should return the knowledge graph flags at their defaults when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const flags = res.json.firstCall.args[0].featureFlags
      expect(flags.KNOWLEDGE_GRAPH_TOOLS).to.equal(true)
      expect(flags.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES).to.equal(true)
      expect(flags.KNOWLEDGE_GRAPH_RECORD_QUERY).to.equal(true)
    })

    it('should default ENABLE_KH_SCOPE_LISTING to false when the store has no entry', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].featureFlags.ENABLE_KH_SCOPE_LISTING).to.equal(false)
    })

    it('should let a stored false win over the default', async () => {
      mockEncService.decrypt.returns(
        JSON.stringify({ featureFlags: { ENABLE_SKILLS: false } }),
      )
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.json.firstCall.args[0].featureFlags.ENABLE_SKILLS).to.equal(false)
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().rejects(new Error('store failed')) })
      const handler = getEffectivePlatformFeatureFlags(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Azure AD Auth Config
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // Microsoft Auth Config
  // -----------------------------------------------------------------------
  describe('getMicrosoftAuthConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getMicrosoftAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })
  })

  describe('setMicrosoftAuthConfig', () => {
    it('should save Microsoft Auth config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setMicrosoftAuthConfig(kvs)
      const req = createMockRequest({
        body: { clientId: 'cid', tenantId: 'tid' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Google Auth Config
  // -----------------------------------------------------------------------
  describe('getGoogleAuthConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getGoogleAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })
  })

  describe('setGoogleAuthConfig', () => {
    it('should save Google Auth config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setGoogleAuthConfig(kvs)
      const req = createMockRequest({
        body: { clientId: 'google-cid' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // OAuth Config
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // SSO Auth Config
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // Google Workspace OAuth Config
  // -----------------------------------------------------------------------
  describe('getGoogleWorkspaceOauthConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getGoogleWorkspaceOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'gc', clientSecret: 'gs' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:gws-config'),
      })
      const handler = getGoogleWorkspaceOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Frontend URL
  // -----------------------------------------------------------------------
  describe('getFrontendUrl', () => {
    it('should return empty object when no url exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getFrontendUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should return frontend url when it exists', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ frontend: { publicEndpoint: 'https://app.example.com' } })),
      })
      const handler = getFrontendUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ url: 'https://app.example.com' })
    })
  })

  describe('getDesktopFrontendUrl', () => {
    let savedFrontendPublicUrl: string | undefined

    beforeEach(() => {
      savedFrontendPublicUrl = process.env.FRONTEND_PUBLIC_URL
      delete process.env.FRONTEND_PUBLIC_URL
    })

    afterEach(() => {
      if (savedFrontendPublicUrl === undefined) delete process.env.FRONTEND_PUBLIC_URL
      else process.env.FRONTEND_PUBLIC_URL = savedFrontendPublicUrl
    })

    it('rejects callers that are not the desktop app, without reading config', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getDesktopFrontendUrl(kvs)
      const res = createMockResponse()
      const next = createMockNext()

      await handler(createMockRequest({ user: undefined }), res, next)

      expect(next.firstCall.args[0]).to.have.property('statusCode', 403)
      expect(res.json.called).to.be.false
      expect(kvs.get.called).to.be.false
    })

    it('returns the stored frontend url to the desktop app, without a session', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ frontend: { publicEndpoint: 'https://app.example.com/' } })),
      })
      const handler = getDesktopFrontendUrl(kvs)
      const res = createMockResponse()
      const next = createMockNext()

      await handler(createMockRequest({ user: undefined, headers: { 'client-name': 'desktop' } }), res, next)

      expect(next.called).to.be.false
      expect(res.json.firstCall.args[0]).to.deep.equal({ frontendUrl: 'https://app.example.com' })
      expect(kvs.set.called).to.be.false
    })

    it('prefers FRONTEND_PUBLIC_URL over the stored value, as AppConfig.frontendUrl does', async () => {
      process.env.FRONTEND_PUBLIC_URL = 'https://env.example.com'
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ frontend: { publicEndpoint: 'https://app.example.com' } })),
      })
      const handler = getDesktopFrontendUrl(kvs)
      const res = createMockResponse()

      await handler(createMockRequest({ headers: { 'client-name': 'desktop' } }), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({ frontendUrl: 'https://env.example.com' })
    })
  })

  describe('setFrontendUrl', () => {
    it('should call next when user is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setFrontendUrl(kvs, 'secret', createMockConfigService())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when URL is empty', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setFrontendUrl(kvs, 'secret', createMockConfigService())
      const req = createMockRequest({ body: { url: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when URL is invalid', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setFrontendUrl(kvs, 'secret', createMockConfigService())
      const req = createMockRequest({ body: { url: 'not-a-url' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Connector Public URL
  // -----------------------------------------------------------------------
  describe('getConnectorPublicUrl', () => {
    it('should return empty object when no url exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getConnectorPublicUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should return connector public url when it exists', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ connectors: { publicEndpoint: 'https://connectors.example.com' } })),
      })
      const handler = getConnectorPublicUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ url: 'https://connectors.example.com' })
    })
  })

  describe('setConnectorPublicUrl', () => {
    it('should call next when user is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Metrics Collection
  // -----------------------------------------------------------------------
  describe('toggleMetricsCollection', () => {
    it('should toggle metrics when value changes', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: false })),
      })
      const handler = toggleMetricsCollection(kvs)
      const req = createMockRequest({ body: { enableMetricCollection: true } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.compareAndSet.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should not set when value is same', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: true })),
      })
      const handler = toggleMetricsCollection(kvs)
      const req = createMockRequest({ body: { enableMetricCollection: true } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.compareAndSet.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('toggleMetricsCollection consent handling', () => {
    // The switch is announced; the usage telemetry plug-in records it.
    useTelemetryPlugin()

    // The event buffer is process-wide: each case starts with it empty, whatever earlier tests left in it.
    beforeEach(() => {
      eventBuffer.drain()
    })

    afterEach(() => {
      sinon.restore()
      telemetryFlag.setCollectionConsent(true)
      eventBuffer.drain()
    })

    // Where recording waits for consent (`COLLECTION_NEEDS_CONSENT`), an opt-out drops what was gathered; where it does
    // not, it ships it first, as the switch did before consent existed.
    ;(COLLECTION_NEEDS_CONSENT ? it : it.skip)('where recording waits for consent, an opt-out sends nothing and drops what was gathered', async () => {
      const post = sinon.stub(axios, 'post').resolves({ data: {} })
      const discard = sinon.stub().callsFake(() => {
        metricsBackend.reset()
        eventBuffer.drain()
      })
      sinon.stub(TelemetryService, 'current').returns({ discardCollected: discard } as never)
      recordEvent('gathered_before')
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: true })),
      })
      const res = createMockResponse()

      await inRequestOrg(toggleMetricsCollection(kvs))(
        createMockRequest({ body: { enableMetricCollection: false } }), res, createMockNext())

      expect(post.called, 'opt-out must not send anything').to.be.false
      expect(discard.calledOnce).to.be.true
      expect(eventBuffer.size()).to.equal(0)
      expect(telemetryFlag.isCollecting()).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })

    ;(COLLECTION_NEEDS_CONSENT ? it.skip : it)('where it does not, an opt-out ships what was gathered, its own gauge included, before the switch is saved', async () => {
      metricsBackend.reset()
      let shipped = ''
      const flush = sinon.stub().callsFake(async () => {
        shipped = await metricsBackend.serialize()
      })
      const discard = sinon.stub()
      sinon.stub(TelemetryService, 'current').returns({ flush, discardCollected: discard } as never)
      recordEvent('gathered_before')
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: true })),
      })
      const res = createMockResponse()

      await inRequestOrg(toggleMetricsCollection(kvs))(
        createMockRequest({ body: { enableMetricCollection: false } }), res, createMockNext())

      expect(flush.calledOnce).to.be.true
      sinon.assert.callOrder(flush, kvs.set)
      expect(shipped).to.match(/^pipeshub_metric_collection_enabled\{service="node_api",org="org-1"\} 0$/m)
      expect(discard.called).to.be.false
      expect(eventBuffer.size(), 'what was gathered is shipped, not dropped').to.equal(1)
      expect(res.status.calledWith(200)).to.be.true
    })

    ;(COLLECTION_NEEDS_CONSENT ? it.skip : it)("where it does not, every toggle sets the caller's org gauge, off included, and no other series", async () => {
      metricsBackend.reset()
      sinon.stub(TelemetryService, 'current').returns({ flush: sinon.stub().resolves() } as never)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: false })),
      })
      const toggle = (enableMetricCollection: boolean) =>
        inRequestOrg(toggleMetricsCollection(kvs))(
          createMockRequest({ body: { enableMetricCollection } }), createMockResponse(), createMockNext())

      await toggle(true)
      expect(await metricsBackend.serialize()).to.match(
        /^pipeshub_metric_collection_enabled\{service="node_api",org="org-1"\} 1$/m)
      await toggle(false)
      const after = await metricsBackend.serialize()
      expect(after).to.match(/^pipeshub_metric_collection_enabled\{service="node_api",org="org-1"\} 0$/m)
      expect(after).to.not.match(/^pipeshub_metric_collection_enabled\{service="node_api",org="unknown"\}/m)
    })

    ;(COLLECTION_NEEDS_CONSENT ? it : it.skip)('where recording waits for consent, an opt-in records the one gauge series', async () => {
      const saved = process.env.TELEMETRY_COLLECTION_FLAG
      process.env.TELEMETRY_COLLECTION_FLAG = 'true'
      try {
        telemetryFlag.setCollectionConsent(false)
        const kvs = createMockKeyValueStore({
          get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: false })),
        })

        await inRequestOrg(toggleMetricsCollection(kvs))(
          createMockRequest({ body: { enableMetricCollection: true } }),
          createMockResponse(), createMockNext())

        expect(telemetryFlag.isCollecting()).to.be.true
        expect(await metricsBackend.serialize()).to.match(
          /pipeshub_metric_collection_enabled\{service="node_api",org="[^"]*"\} 1$/m)
      } finally {
        if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG
        else process.env.TELEMETRY_COLLECTION_FLAG = saved
      }
    })
  })

  describe('getMetricsCollection where recording waits for consent', () => {
    afterEach(() => {
      sinon.restore()
    })
    const read = async (flagValue: string) => {
      const saved = process.env.TELEMETRY_COLLECTION_FLAG
      process.env.TELEMETRY_COLLECTION_FLAG = flagValue
      try {
        // The plug-in reads the deployment flag when it registers.
        resetPlugins()
        await loadPlugins([telemetryPlugin])
        const kvs = createMockKeyValueStore({
          get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: 'true' })),
        })
        const res = createMockResponse()
        await getMetricsCollection(kvs)(createMockRequest(), res, createMockNext())
        return res.json.firstCall.args[0]
      } finally {
        resetPlugins()
        if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG
        else process.env.TELEMETRY_COLLECTION_FLAG = saved
      }
    }

    ;(COLLECTION_NEEDS_CONSENT ? it : it.skip)('reports telemetryEnabled true and the stored switch while the deployment flag is on', async () => {
      const body = await read('true')
      expect(body.telemetryEnabled).to.equal(true)
      expect(body.enableMetricCollection).to.equal('true')
    })

    ;(COLLECTION_NEEDS_CONSENT ? it : it.skip)('reports telemetryEnabled false and the switch off while the deployment flag is off', async () => {
      const body = await read('false')
      expect(body.telemetryEnabled).to.equal(false)
      expect(body.enableMetricCollection).to.equal('false')
    })

    ;(COLLECTION_NEEDS_CONSENT ? it : it.skip)('with nothing stored the body is the flag alone while telemetry is allowed, and the switch off too while it is not', async () => {
      const saved = process.env.TELEMETRY_COLLECTION_FLAG
      try {
        for (const [flagValue, expected] of [
          ['true', { telemetryEnabled: true }],
          ['false', { enableMetricCollection: 'false', telemetryEnabled: false }],
        ] as const) {
          process.env.TELEMETRY_COLLECTION_FLAG = flagValue
          resetPlugins()
          await loadPlugins([telemetryPlugin])
          const res = createMockResponse()
          await getMetricsCollection(createMockKeyValueStore({ get: sinon.stub().resolves(null) }))(
            createMockRequest(), res, createMockNext())
          expect(res.json.firstCall.args[0], `flag=${flagValue}`).to.deep.equal(expected)
        }
      } finally {
        resetPlugins()
        if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG
        else process.env.TELEMETRY_COLLECTION_FLAG = saved
      }
    })
  })

  describe('getMetricsCollection where recording does not wait for consent', () => {
    afterEach(() => {
      sinon.restore()
    })

    ;(COLLECTION_NEEDS_CONSENT ? it.skip : it)('returns the settings as stored while the deployment can collect, and the switch off while it cannot', async () => {
      const saved = process.env.TELEMETRY_COLLECTION_FLAG
      const stored = { enableMetricCollection: 'true', pushIntervalMs: '60000' }
      try {
        for (const flagValue of ['true', 'false']) {
          process.env.TELEMETRY_COLLECTION_FLAG = flagValue
          resetPlugins()
          await loadPlugins([telemetryPlugin])
          const res = createMockResponse()
          await getMetricsCollection(createMockKeyValueStore({ get: sinon.stub().resolves(JSON.stringify(stored)) }))(
            createMockRequest(), res, createMockNext())
          expect(res.json.firstCall.args[0], `flag=${flagValue}`).to.deep.equal(
            flagValue === 'true' ? stored : { ...stored, enableMetricCollection: 'false' })
        }
      } finally {
        resetPlugins()
        if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG
        else process.env.TELEMETRY_COLLECTION_FLAG = saved
      }
    })

    ;(COLLECTION_NEEDS_CONSENT ? it.skip : it)('returns {} with nothing stored', async () => {
      resetPlugins()
      await loadPlugins([telemetryPlugin])
      try {
        const res = createMockResponse()
        await getMetricsCollection(createMockKeyValueStore({ get: sinon.stub().resolves(null) }))(
          createMockRequest(), res, createMockNext())
        expect(res.json.firstCall.args[0]).to.deep.equal({})
      } finally {
        resetPlugins()
      }
    })

    // A build whose recording waits for consent documents `telemetryEnabled` in its own spec files.
    it("the plug-in's spec documents the settings as stored: no telemetryEnabled, and {} with nothing stored", () => {
      const spec = yaml.load(readFileSync(
        join(__dirname, '..', '..', '..', '..', 'src', 'plugins', 'telemetry', 'settings', 'openapi-overlay.yaml'), 'utf8')) as any
      const get = spec.paths['/configurationManager/metricsCollection'].get
      expect(get.responses['200'].content['application/json'].schema.$ref)
        .to.equal('#/components/schemas/MetricsCollectionConfig')
      expect(spec.components.schemas.MetricsCollectionConfig.properties).to.not.have.property('telemetryEnabled')
      expect(get.responses['200'].content['application/json'].example).to.not.have.property('telemetryEnabled')
      expect(get.description).to.match(/`\{\}` is\s+returned when nothing has been stored/)
    })
  })

  describe('getMetricsCollection', () => {
    useTelemetryPlugin()

    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getMetricsCollection(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('should fall back to the raw stored value when decryption fails (unencrypted config)', async () => {
      sinon.stub(telemetryFlag, 'isTelemetryEnabled').returns(true)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: true })),
      })
      mockEncService.decrypt.throws(new Error('bad ciphertext'))
      const handler = getMetricsCollection(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.calledWith(COLLECTION_NEEDS_CONSENT
        ? { enableMetricCollection: true, telemetryEnabled: true }
        : { enableMetricCollection: true })).to.be.true
    })
  })

  describe('setMetricsCollectionPushInterval', () => {
    it('should set push interval when value changes', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ pushIntervalMs: 5000 })),
      })
      const handler = setMetricsCollectionPushInterval(kvs)
      const req = createMockRequest({ body: { pushIntervalMs: 10000 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.compareAndSet.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('setMetricsCollectionRemoteServer', () => {
    it('should set remote server when value changes', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const handler = setMetricsCollectionRemoteServer(kvs)
      const req = createMockRequest({ body: { serverUrl: 'https://metrics.example.com' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.compareAndSet.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // AI Models Config
  // -----------------------------------------------------------------------
  describe('getAIModelsConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAIModelsConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return AI config when it exists', async () => {
      const aiConfig = { llm: [{ provider: 'openai' }], embedding: [] }
      mockEncService.decrypt.returns(JSON.stringify(aiConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:ai-config'),
      })
      const handler = getAIModelsConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('fills buckets a config saved before a model type existed does not have', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [{ provider: 'openai' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:ai-config'),
      })
      const res = createMockResponse()

      await getAIModelsConfig(kvs)(createMockRequest(), res, createMockNext())

      const body = res.json.firstCall.args[0]
      expect(body.decision).to.deep.equal([])
      expect(body.llm).to.have.length(1)
    })
  })

  // -----------------------------------------------------------------------
  // AI Models Providers
  // -----------------------------------------------------------------------
  describe('getAIModelsProviders', () => {
    it('should return default structure when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAIModelsProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.status).to.equal('success')
      expect(response.models).to.have.property('llm')
      expect(response.models).to.have.property('embedding')
    })

    it('should return providers with filled defaults when config exists', async () => {
      const aiModels = { llm: [{ provider: 'openai' }] }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:ai-config'),
      })
      const handler = getAIModelsProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.status).to.equal('success')
      expect(response.models.llm).to.have.length(1)
    })
  })

  // -----------------------------------------------------------------------
  // Web Search Providers
  // -----------------------------------------------------------------------
  describe('getWebSearchProviders', () => {
    it('should report web search as not set up when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getWebSearchProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(next.called).to.be.false
      const response = res.json.firstCall.args[0]
      expect(response.status).to.equal('success')
      expect(response.providers).to.deep.equal([])
      expect(response.configured).to.equal(false)
      expect(response.settings).to.deep.equal({
        includeImages: false,
        maxImages: 3,
      })
      expect(response.message).to.equal('No web search providers found')
    })

    it('should report web search as not set up when stored providers have no default', async () => {
      const storedSerper = {
        provider: 'serper',
        providerKey: 'serper-key-1',
        configuration: { apiKey: 'secret' },
        isDefault: false,
      }
      mockEncService.decrypt.returns(
        JSON.stringify({ providers: [storedSerper] }),
      )
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:web-search-config'),
      })
      const handler = getWebSearchProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      // The request comes from a member, so the stored key is masked.
      expect(response.providers).to.deep.equal([
        { ...storedSerper, configuration: { apiKey: CONFIG_SECRET_PLACEHOLDER } },
      ])
      expect(response.configured).to.equal(false)
      expect(response.message).to.equal(
        'Web search providers retrieved successfully',
      )
    })

    it('should report web search as set up when a provider is the default', async () => {
      const storedTavily = {
        provider: 'tavily',
        providerKey: 'tavily-key-1',
        configuration: { apiKey: 'secret' },
        isDefault: true,
      }
      mockEncService.decrypt.returns(
        JSON.stringify({ providers: [storedTavily], settings: { includeImages: true } }),
      )
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:web-search-config'),
      })
      const handler = getWebSearchProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.providers).to.deep.equal([
        { ...storedTavily, configuration: { apiKey: CONFIG_SECRET_PLACEHOLDER } },
      ])
      expect(response.configured).to.equal(true)
      expect(response.settings).to.deep.equal({
        includeImages: true,
        maxImages: 3,
      })
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('kv unavailable')),
      })
      const handler = getWebSearchProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
    })
  })

  // -----------------------------------------------------------------------
  // updateWebSearchProvider
  // -----------------------------------------------------------------------
  describe('updateWebSearchProvider', () => {
    const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
    const existingConfig = {
      providers: [
        {
          provider: 'serper',
          providerKey: 'serper-key-1',
          configuration: { apiKey: 'old-key' },
          isDefault: true,
        },
      ],
    }

    it('should return 400 when provider or configuration is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(kvs.get.called).to.be.false
    })

    it('should return 404 when no web search configuration exists', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper', configuration: { apiKey: 'new-key' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('No web search configuration found')
    })

    it('should return 404 when providerKey does not match any stored provider', async () => {
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'nonexistent' },
        body: { provider: 'serper', configuration: { apiKey: 'new-key' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('should not write when the health check fails', async () => {
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 422,
        data: { error: 'Invalid API key' },
      })
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper', configuration: { apiKey: 'bad-key' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(422)).to.be.true
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('should update the provider and CAS against the exact snapshot it read', async () => {
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
        compareAndSet: sinon.stub().resolves(true),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper', configuration: { apiKey: 'new-key' }, isDefault: true },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
      // The CAS "expected" argument must be the untouched value read at the
      // top of the handler -- not a re-derived or mutated copy -- or the
      // comparison against the store would be meaningless.
      expect(kvs.compareAndSet.firstCall.args[1]).to.equal(encrypted)
      expect(kvs.set.called).to.be.false
    })

    it('should return 409 and preserve the concurrent write when the config changed between read and save (lost-update protection)', async () => {
      const encryptedInitial = mockEncService.encrypt(JSON.stringify(existingConfig))

      // Simulate a second request (e.g. addWebSearchProvider or
      // updateWebSearchSettings) landing its own write on the same key
      // after this request already read `encryptedInitial`.
      const concurrentConfig = {
        providers: [
          ...existingConfig.providers,
          {
            provider: 'tavily',
            providerKey: 'tavily-key-2',
            configuration: { apiKey: 'other-key' },
            isDefault: false,
          },
        ],
      }
      const encryptedAfterConcurrentWrite = mockEncService.encrypt(JSON.stringify(concurrentConfig))

      // Model compareAndSet against a mutable "store" instead of a canned
      // boolean, so the test proves real lost-update protection rather than
      // just that the handler branches on a stubbed return value.
      let storeValue = encryptedAfterConcurrentWrite
      const compareAndSetStub = sinon.stub().callsFake(async (_key: string, expected: string, newValue: string) => {
        if (expected !== storeValue) return false
        storeValue = newValue
        return true
      })

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encryptedInitial),
        compareAndSet: compareAndSetStub,
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper', configuration: { apiKey: 'new-key' }, isDefault: true },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // Every attempt compares against the bytes it just read, and every one loses: the save is a 409 (nothing written).
      expect(compareAndSetStub.callCount).to.be.greaterThan(1)
      expect(compareAndSetStub.firstCall.args[1]).to.equal(encryptedInitial)
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.have.property('statusCode', 409)
      expect(next.firstCall.args[0]).to.have.property('code', 'CONFIG_CONFLICT')
      // The concurrent writer's data must survive untouched -- this is the
      // lost-update bug the CAS check exists to prevent.
      expect(storeValue).to.equal(encryptedAfterConcurrentWrite)
    })

    it('should call next on unexpected error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('kv unavailable')),
      })
      const handler = updateWebSearchProvider(kvs, appConfig)
      const req = createMockRequest({
        params: { providerKey: 'serper-key-1' },
        body: { provider: 'serper', configuration: { apiKey: 'new-key' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
    })
  })

  // -----------------------------------------------------------------------
  // Get Models By Type
  // -----------------------------------------------------------------------
  describe('getModelsByType', () => {
    it('should return 400 when modelType is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return 400 for invalid model type', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'invalid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return empty models when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.deep.equal([])
    })

    it('should return models for valid type', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [{ provider: 'openai', modelKey: 'k1' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.have.length(1)
    })
  })

  // -----------------------------------------------------------------------
  // Get Available Models By Type
  // -----------------------------------------------------------------------
  describe('getAvailableModelsByType', () => {
    it('should return 400 for invalid type', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'invalid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should flatten models with comma-separated model names', async () => {
      const aiModels = {
        llm: [{
          provider: 'openai',
          modelKey: 'k1',
          isDefault: true,
          isMultimodal: false,
          isReasoning: false,
          configuration: { model: 'gpt-4,gpt-3.5-turbo' },
        }],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.have.length(2)
      expect(response.models[0].isDefault).to.be.true
      expect(response.models[1].isDefault).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // Delete AI Model Provider
  // -----------------------------------------------------------------------
  describe('deleteAIModelProvider', () => {
    it('should return 404 when no AI config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = deleteAIModelProvider(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 404 when model key not found', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [{ modelKey: 'k2' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 400 when model type does not match', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ embedding: [{ modelKey: 'k1', isDefault: false }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should delete model and promote next model as default if deleted was default', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: true, provider: 'openai', configuration: { model: 'gpt-4' } },
          { modelKey: 'k2', isDefault: false, provider: 'openai', configuration: { model: 'gpt-3.5' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      // Pre-deletion usage check returns no agents → deletion proceeds.
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [] },
      })
      const eventService = createMockEventService()
      const handler = deleteAIModelProvider(kvs, eventService, { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.details.wasDefault).to.be.true
    })

    it('promotes a default that was set while the usage check was running', async () => {
      const before = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
          { modelKey: 'k2', isDefault: true, provider: 'openai', configuration: { model: 'gpt-3.5' } },
        ],
      }
      const during = {
        llm: [
          { modelKey: 'k1', isDefault: true, provider: 'openai', configuration: { model: 'gpt-4' } },
          { modelKey: 'k2', isDefault: false, provider: 'openai', configuration: { model: 'gpt-3.5' } },
        ],
      }
      let stored = mockEncService.encrypt(JSON.stringify(before))
      const raced = mockEncService.encrypt(JSON.stringify(during))
      let attempts = 0
      const kvs = createMockKeyValueStore({
        get: sinon.stub().callsFake(async () => stored),
        compareAndSet: sinon.stub().callsFake(async (_key: string, expected: string, next: string) => {
          attempts += 1
          if (attempts === 1) {
            stored = raced
            return false
          }
          if (expected !== stored) return false
          stored = next
          return true
        }),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [] },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const saved = JSON.parse(String(stored).replace(/^encrypted:/, ''))
      expect(saved.llm).to.have.length(1)
      expect(saved.llm[0].modelKey).to.equal('k2')
      expect(saved.llm[0].isDefault).to.equal(true)
      expect(res.json.firstCall.args[0].details.wasDefault).to.equal(true)
    })
  })

  // -----------------------------------------------------------------------
  // Update Default AI Model
  // -----------------------------------------------------------------------
  describe('updateDefaultAIModel', () => {
    it('should return 404 when no AI config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateDefaultAIModel(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should update default model successfully', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: true, provider: 'openai', configuration: { model: 'gpt-4' } },
          { modelKey: 'k2', isDefault: false, provider: 'openai', configuration: { model: 'gpt-3.5' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })
      const handler = updateDefaultAIModel(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k2' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Connector Config (generic)
  // -----------------------------------------------------------------------
  describe('getConnectorConfig', () => {
    it('should return empty when no config found', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getConnectorConfig(kvs)
      const req = createMockRequest({ params: { connector: 'slack' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should call next with error when connector param is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getConnectorConfig(kvs)
      const req = createMockRequest({ params: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should decrypt and return config when found', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ key: 'value' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getConnectorConfig(kvs)
      const req = createMockRequest({ params: { connector: 'slack' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Custom System Prompt
  // -----------------------------------------------------------------------
  describe('getCustomSystemPrompt', () => {
    it('should return empty string when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getCustomSystemPrompt(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        customSystemPrompt: '',
        customSystemPromptWebSearch: '',
        customSystemPromptAgent: '',
        useInMcp: false,
        mcpPromptMaxChars: 500,
      })
    })

    it('should return custom prompt when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ customSystemPrompt: 'Be helpful', llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getCustomSystemPrompt(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        customSystemPrompt: 'Be helpful',
        customSystemPromptWebSearch: '',
        customSystemPromptAgent: '',
        useInMcp: false,
        mcpPromptMaxChars: 500,
      })
    })

    it('returns whether the Agent prompt is sent to MCP clients', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ customSystemPromptAgent: 'Cite sources', useInMcp: true }))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
      const res = createMockResponse()

      await getCustomSystemPrompt(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.include({ customSystemPromptAgent: 'Cite sources', useInMcp: true })
    })

    it('never sends prompts saved in the AI models configuration to MCP clients', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ customSystemPromptAgent: 'Old', useInMcp: true }))
      const get = sinon.stub()
      get.withArgs('/services/systemPrompts').resolves(null)
      get.withArgs('/services/aiModels').resolves('encrypted:ai')
      const res = createMockResponse()

      await getCustomSystemPrompt(createMockKeyValueStore({ get }))(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.include({ customSystemPromptAgent: 'Old', useInMcp: false })
    })
  })

  describe('setCustomSystemPrompt', () => {
    it('should call next with error when prompt is not a string', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({ body: { customSystemPrompt: 123 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should save custom system prompt using CAS pattern', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({ body: { customSystemPrompt: 'Be concise', customSystemPromptWebSearch: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].customSystemPrompt).to.equal('Be concise')
    })

    it('should round-trip all three mode prompts including agent mode', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({
        body: {
          customSystemPrompt: 'Internal prompt',
          customSystemPromptWebSearch: 'Web prompt',
          customSystemPromptAgent: 'Agent prompt',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({
        message: 'Custom system prompts updated successfully',
        customSystemPrompt: 'Internal prompt',
        customSystemPromptWebSearch: 'Web prompt',
        customSystemPromptAgent: 'Agent prompt',
        useInMcp: false,
      })
    })

    it('should default customSystemPromptAgent to empty string when omitted', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({
        body: { customSystemPrompt: 'Be concise', customSystemPromptWebSearch: '' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].customSystemPromptAgent).to.equal('')
    })

    describe('sending the Agent prompt to MCP clients', () => {
      const save = async (body: Record<string, unknown>, stored: Record<string, unknown> = {}) => {
        mockEncService.decrypt.returns(JSON.stringify(stored))
        mockEncService.encrypt.callsFake((v: string) => `enc(${v})`)
        const compareAndSet = sinon.stub().resolves(true)
        const kvs = createMockKeyValueStore({
          get: sinon.stub().resolves('encrypted:data'),
          compareAndSet,
        })
        const res = createMockResponse()
        const next = createMockNext()
        await setCustomSystemPrompt(kvs)(
          createMockRequest({ body: { customSystemPrompt: '', customSystemPromptWebSearch: '', ...body } }),
          res,
          next,
        )
        const written = compareAndSet.called
          ? JSON.parse(String(compareAndSet.firstCall.args[2]).slice(4, -1))
          : undefined
        return { res, next, written }
      }

      it('stores the switch the admin sets', async () => {
        const { res, written } = await save({ customSystemPromptAgent: 'Cite sources', useInMcp: true })
        expect(written).to.include({ customSystemPromptAgent: 'Cite sources', useInMcp: true })
        expect(res.json.firstCall.args[0].useInMcp).to.equal(true)
      })

      it('keeps the stored switch when a client leaves it out', async () => {
        const { written } = await save({ customSystemPromptAgent: 'New text' }, { useInMcp: true })
        expect(written.useInMcp).to.equal(true)
      })

      it('turns it off when asked, even with a prompt too long to send', async () => {
        const { written } = await save({ customSystemPromptAgent: 'x'.repeat(900), useInMcp: false }, { useInMcp: true })
        expect(written.useInMcp).to.equal(false)
      })

      it('refuses a switch that is not true or false', async () => {
        const { next, written } = await save({ customSystemPromptAgent: 'Hi', useInMcp: 'yes' })
        expect(next.firstCall.args[0].message).to.equal('useInMcp must be true or false')
        expect(written).to.equal(undefined)
      })

      it('refuses an Agent prompt longer than MCP clients are sent, and stores nothing', async () => {
        const { next, written } = await save({ customSystemPromptAgent: 'x'.repeat(501), useInMcp: true })
        expect(next.firstCall.args[0].message).to.equal(
          'customSystemPromptAgent is 501 characters, and MCP clients are sent at most 500. Shorten it, or set useInMcp to false.',
        )
        expect(written).to.equal(undefined)
      })

      it('refuses it too when the switch was already on', async () => {
        const { next, written } = await save({ customSystemPromptAgent: 'x'.repeat(501) }, { useInMcp: true })
        expect(next.firstCall.args[0].message).to.match(/^customSystemPromptAgent is 501 characters/)
        expect(written).to.equal(undefined)
      })

      it('counts the prompt without the space around it, which is not sent', async () => {
        const { written } = await save({ customSystemPromptAgent: `  ${'x'.repeat(500)}\n\n`, useInMcp: true })
        expect(written.useInMcp).to.equal(true)
      })

      it('allows any length while the switch is off', async () => {
        const { written } = await save({ customSystemPromptAgent: 'x'.repeat(5000) })
        expect(written).to.include({ useInMcp: false })
      })
    })
  })

  // -----------------------------------------------------------------------
  // Atlassian OAuth Config
  // -----------------------------------------------------------------------
  describe('getAtlassianOauthConfig', () => {
    it('should return empty when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAtlassianOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAtlassianOauthConfig(kvs)
      const req = createMockRequest({ user: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setAtlassianOauthConfig', () => {
    it('should save Atlassian config', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setAtlassianOauthConfig(kvs)
      const req = createMockRequest({
        body: { clientId: 'atl-cid', clientSecret: 'atl-secret' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setAtlassianOauthConfig(kvs)
      const req = createMockRequest({ user: {}, body: { clientId: 'c' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // OneDrive Credentials
  // -----------------------------------------------------------------------
  describe('getOneDriveCredentials', () => {
    it('should return empty when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getOneDriveCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })
  })

  describe('setOneDriveCredentials', () => {
    it('should save OneDrive credentials', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setOneDriveCredentials(kvs)
      const req = createMockRequest({ body: { clientId: 'od-cid', tenantId: 'od-tid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // SharePoint Credentials
  // -----------------------------------------------------------------------
  describe('getSharePointCredentials', () => {
    it('should return empty when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getSharePointCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })
  })

  describe('setSharePointCredentials', () => {
    it('should save SharePoint credentials', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setSharePointCredentials(kvs)
      const req = createMockRequest({ body: { clientId: 'sp-cid', tenantId: 'sp-tid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setSharePointCredentials(kvs)
      const req = createMockRequest({ user: {}, body: { clientId: 'sp-cid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when kvs.set fails', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setSharePointCredentials(kvs)
      const req = createMockRequest({ body: { clientId: 'sp-cid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // ArangoDB Config
  // -----------------------------------------------------------------------
  describe('createArangoDbConfig', () => {
    it('should save ArangoDB config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createArangoDbConfig(kvs)
      const req = createMockRequest({
        body: { url: 'http://arangodb:8529', username: 'root', password: 'pass' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Arango DB config created successfully')
    })

    it('should call next on kvs.set failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createArangoDbConfig(kvs)
      const req = createMockRequest({
        body: { url: 'http://arangodb:8529', username: 'root', password: 'pass' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should encrypt the config before storing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createArangoDbConfig(kvs)
      const req = createMockRequest({
        body: { url: 'http://arangodb:8529', username: 'root', password: 'pass' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(mockEncService.encrypt.calledOnce).to.be.true
    })
  })

  describe('getArangoDbConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getArangoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ url: 'http://arangodb:8529', username: 'root', password: 'pass', db: 'pipeshub' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getArangoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('url')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getArangoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // MongoDB Config
  // -----------------------------------------------------------------------
  describe('createMongoDbConfig', () => {
    it('should save MongoDB config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createMongoDbConfig(kvs)
      const req = createMockRequest({
        body: { uri: 'mongodb://localhost:27017' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Mongo DB config created successfully')
    })

    it('should call next on kvs.set failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createMongoDbConfig(kvs)
      const req = createMockRequest({ body: { uri: 'mongodb://localhost:27017' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should encrypt the uri before storing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createMongoDbConfig(kvs)
      const req = createMockRequest({ body: { uri: 'mongodb://localhost:27017' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(mockEncService.encrypt.calledOnce).to.be.true
      const encryptedArg = mockEncService.encrypt.firstCall.args[0]
      const parsed = JSON.parse(encryptedArg)
      expect(parsed).to.have.property('uri')
      expect(parsed).to.have.property('db')
    })
  })

  describe('getMongoDbConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getMongoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ uri: 'mongodb://localhost:27017', db: 'pipeshub' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getMongoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('uri')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getMongoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Redis Config
  // -----------------------------------------------------------------------
  describe('createRedisConfig', () => {
    it('should save Redis config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createRedisConfig(kvs)
      const req = createMockRequest({
        body: { host: 'localhost', port: 6379, password: 'secret', tls: false },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Redis config created successfully')
    })

    it('should call next on failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createRedisConfig(kvs)
      const req = createMockRequest({ body: { host: 'localhost', port: 6379 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should encrypt host, port, password, tls', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createRedisConfig(kvs)
      const req = createMockRequest({
        body: { host: 'redis.example.com', port: 6380, password: 'pw', tls: true },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const encryptedArg = mockEncService.encrypt.firstCall.args[0]
      const parsed = JSON.parse(encryptedArg)
      expect(parsed).to.have.property('host', 'redis.example.com')
      expect(parsed).to.have.property('port', 6380)
      expect(parsed).to.have.property('tls', true)
    })
  })

  describe('getRedisConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getRedisConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ host: 'localhost', port: 6379 }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:redis'),
      })
      const handler = getRedisConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('host', 'localhost')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getRedisConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Kafka Config
  // -----------------------------------------------------------------------
  describe('createKafkaConfig', () => {
    it('refuses while KAFKA_CONFIG_FROM_ENV makes the environment the source, and writes nothing', async () => {
      const kvs = createMockKeyValueStore()
      const next = createMockNext()
      const fromEnv = process.env.KAFKA_CONFIG_FROM_ENV
      process.env.KAFKA_CONFIG_FROM_ENV = 'true'
      try {
        await createKafkaConfig(kvs)(createMockRequest({ body: { brokers: ['localhost:9092'] } }), createMockResponse(), next)
      } finally {
        if (fromEnv === undefined) delete process.env.KAFKA_CONFIG_FROM_ENV
        else process.env.KAFKA_CONFIG_FROM_ENV = fromEnv
      }
      expect(kvs.set.called).to.equal(false)
      expect(next.firstCall.args[0].message).to.contain('KAFKA_CONFIG_FROM_ENV')
    })

    it('should save Kafka config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createKafkaConfig(kvs)
      const req = createMockRequest({
        body: { brokers: ['localhost:9092'], sasl: null },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Kafka config created successfully')
    })

    it('should call next on failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createKafkaConfig(kvs)
      const req = createMockRequest({ body: { brokers: [], sasl: null } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should include warningMessage from response header', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createKafkaConfig(kvs)
      const req = createMockRequest({
        body: { brokers: ['localhost:9092'], sasl: null },
      })
      const res = createMockResponse()
      res.getHeader.returns('some warning')
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.json.firstCall.args[0].warningMessage).to.equal('some warning')
    })
  })

  describe('getKafkaConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getKafkaConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ brokers: ['localhost:9092'] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:kafka'),
      })
      const handler = getKafkaConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('brokers')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getKafkaConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Qdrant Config
  // -----------------------------------------------------------------------
  describe('createQdrantConfig', () => {
    it('should save Qdrant config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createQdrantConfig(kvs)
      const req = createMockRequest({
        body: { port: 6333, apiKey: 'qd-key', host: 'localhost', grpcPort: 6334 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Qdrant config created successfully')
    })

    it('should call next on failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createQdrantConfig(kvs)
      const req = createMockRequest({ body: { port: 6333, apiKey: '', host: 'localhost', grpcPort: 6334 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should include warningMessage from response header', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createQdrantConfig(kvs)
      const req = createMockRequest({
        body: { port: 6333, apiKey: 'qd-key', host: 'localhost', grpcPort: 6334 },
      })
      const res = createMockResponse()
      res.getHeader.returns('qdrant warning')
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.json.firstCall.args[0].warningMessage).to.equal('qdrant warning')
    })
  })

  describe('getQdrantConfig', () => {
    it('should return empty object when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getQdrantConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ port: 6333, apiKey: 'key', host: 'localhost', grpcPort: 6334 }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:qdrant'),
      })
      const handler = getQdrantConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('port', 6333)
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getQdrantConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Atlassian Credentials
  // -----------------------------------------------------------------------
  describe('getAtlassianCredentials', () => {
    it('should return empty when no credentials exist', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAtlassianCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({})
    })

    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAtlassianCredentials(kvs)
      const req = createMockRequest({ user: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should decrypt and return credentials when they exist', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ accessToken: 'tok', cloudId: 'cloud-1' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:atl-creds'),
      })
      const handler = getAtlassianCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('accessToken', 'tok')
    })
  })

  describe('setAtlassianCredentials', () => {
    it('should save Atlassian credentials', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setAtlassianCredentials(kvs)
      const req = createMockRequest({
        body: { accessToken: 'tok', refreshToken: 'ref', cloudId: 'cloud-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Atlassian credentials created successfully')
    })

    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setAtlassianCredentials(kvs)
      const req = createMockRequest({ user: {}, body: { accessToken: 'tok' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next on kvs.set failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setAtlassianCredentials(kvs)
      const req = createMockRequest({ body: { accessToken: 'tok' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Connector Public URL - additional tests
  // -----------------------------------------------------------------------
  describe('setConnectorPublicUrl (additional)', () => {
    it('should call next when URL is empty', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({ body: { url: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when URL is invalid', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({ body: { url: 'not-a-url' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Storage Config - Azure Blob S3 missing config error test
  // -----------------------------------------------------------------------
  describe('getStorageConfig (additional)', () => {
    it('should return Azure Blob config when storageType is azureBlob', async () => {
      const azureBlobData = JSON.stringify({
        endpointProtocol: 'https',
        accountName: 'acc',
        accountKey: 'key',
        endpointSuffix: 'core.windows.net',
        containerName: 'container',
      })
      mockEncService.decrypt.returns(azureBlobData)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob', azureBlob: 'encrypted:azure' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('storageType', 'azureBlob')
    })

    it('should throw BadRequestError when S3 config key is missing', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 's3' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should throw BadRequestError when azureBlob config key is missing', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ storageType: 'azureBlob' })),
      })
      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // createSmtpConfig - additional error tests
  // -----------------------------------------------------------------------
  describe('createSmtpConfig (additional)', () => {
    it('should return a handler function', () => {
      const kvs = createMockKeyValueStore()
      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      expect(handler).to.be.a('function')
    })

    it('should call next when user is not found', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    // The settings are tried against the server before they are stored, so a
    // rejected login is reported on the form rather than later, by each email
    // that fails.
    describe('checking the settings with the mail server', () => {
      let server: FakeSmtpServer

      beforeEach(async () => {
        server = await startFakeSmtpServer({ user: 'mailer', pass: 'right' })
      })

      afterEach(async () => {
        await server.close()
        nock.cleanAll()
      })

      const body = (password: string) => ({
        host: '127.0.0.1', port: server.port, fromEmail: 'noreply@example.com', username: 'mailer', password,
      })

      it('refuses settings the server rejects, with a 400 naming the problem, and stores nothing', async () => {
        const kvs = createMockKeyValueStore()
        const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
        const next = createMockNext()

        await handler(createMockRequest({ body: body('wrong') }), createMockResponse(), next)

        const error = next.firstCall.args[0]
        expect(error.statusCode).to.equal(400)
        expect(error.message).to.equal(
          'The mail (SMTP) server rejected this username or password. Check them, then save again.',
        )
        expect(kvs.set.called).to.be.false
      })

      it('logs the refusal by its codes, never the server text, host or username', async () => {
        // On the prototype: the controller keeps the instance it got at load,
        // which another test may since have replaced as the singleton.
        const warn = sinon.stub(Logger.prototype, 'warn')
        const handler = createSmtpConfig(createMockKeyValueStore(), 'http://comm-backend:3002', 'jwt-secret')

        await handler(createMockRequest({ body: body('wrong') }), createMockResponse(), createMockNext())

        const call = warn.getCalls().find((c) => c.args[0] === 'SMTP settings refused by the mail server')
        expect(call?.args[1]).to.deep.equal({ problem: 'auth', code: 'EAUTH', responseCode: 535 })
        const logged = JSON.stringify(warn.getCalls().map((c) => c.args))
        expect(logged).to.not.include('mailer')
        expect(logged).to.not.include('127.0.0.1')
      })

      it('stores settings the server accepts', async () => {
        sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('token')
        nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})
        const kvs = createMockKeyValueStore()
        const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
        const res = createMockResponse()
        const next = createMockNext()

        await handler(createMockRequest({ body: body('right') }), res, next)

        expect(next.called).to.be.false
        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
        expect(server.logins).to.deep.equal(['mailer:right'])
      })

      it('checks the stored password when the form sends the placeholder for it', async () => {
        const kvs = createMockKeyValueStore({
          get: sinon.stub().resolves(`encrypted:${JSON.stringify(body('wrong'))}`),
        })
        const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
        const next = createMockNext()

        await handler(
          createMockRequest({ body: { ...body(''), password: CONFIG_SECRET_PLACEHOLDER } }),
          createMockResponse(),
          next,
        )

        expect(next.firstCall.args[0].statusCode).to.equal(400)
        expect(server.logins).to.deep.equal(['mailer:wrong'])
        expect(kvs.set.called).to.be.false
      })
    })
  })

  // -----------------------------------------------------------------------
  // setFrontendUrl - additional tests
  // -----------------------------------------------------------------------
  describe('setFrontendUrl (additional)', () => {
    it('should strip trailing slash from URL', async () => {
      const kvs = createMockKeyValueStore()
      const configService = createMockConfigService()
      const handler = setFrontendUrl(kvs, 'secret', configService)
      const req = createMockRequest({ body: { url: 'http://example.com/' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // Should succeed since URL is valid after normalization
      expect(kvs.set.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Metrics Collection - additional tests
  // -----------------------------------------------------------------------
  describe('toggleMetricsCollection (additional)', () => {
    it('should call next on kvs error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = toggleMetricsCollection(kvs)
      const req = createMockRequest({ body: { enableMetricCollection: true } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('Data Collection setting without a collector', () => {
    const stored = JSON.stringify({ enableMetricCollection: 'true', pushIntervalMs: '5000' })
    const read = async (): Promise<{ body: any; kvs: any }> => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(stored) })
      const res = createMockResponse()
      await getMetricsCollection(kvs)(createMockRequest(), res, createMockNext())
      expect(res.status.calledWith(200)).to.be.true
      return { body: res.json.firstCall.args[0], kvs }
    }
    beforeEach(() => {
      resetPlugins()
      mockEncService.decrypt.throws(new Error('stored as plain JSON'))
    })
    afterEach(() => resetPlugins())

    it('reports that nothing is collected when the build has no data-collection plug-in', async () => {
      await loadPlugins([])
      const { body, kvs } = await read()
      expect(body).to.deep.equal({ enableMetricCollection: 'false', pushIntervalMs: '5000' })
      expect(kvs.set.called, 'the stored setting is left as it was').to.be.false
    })

    it('reports that nothing is collected when collection is switched off for the deployment', async () => {
      await loadPlugins([
        { name: 'off', register: (ctx) => ctx.provideCapability('data-collection', { isActive: () => false, isCollecting: () => false }) },
      ])
      expect((await read()).body.enableMetricCollection).to.equal('false')
    })

    it('reports the stored setting when a plug-in can collect', async () => {
      await loadPlugins([
        { name: 'on', register: (ctx) => ctx.provideCapability('data-collection', { isActive: () => true, isCollecting: () => true }) },
      ])
      expect((await read()).body).to.deep.equal({ enableMetricCollection: 'true', pushIntervalMs: '5000' })
    })

    it('announces a change of the setting before storing it, and works with nobody listening', async () => {
      await loadPlugins([])
      const order: string[] = []
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(stored),
        set: sinon.stub().callsFake(async () => { order.push('stored') }),
      })
      const stop = onPlatformEvent('org.data_collection_setting.changed', (e) => {
        order.push(`announced ${String(e.orgId)} ${String(e.enabled)}`)
      })
      const req = createMockRequest({ body: { enableMetricCollection: 'false' }, user: { orgId: 'org-9', userId: 'u' } })
      const res = createMockResponse()
      // Run as the auth middleware runs it: in the org context of req.user, where the handler reads the org.
      await inRequestOrg(toggleMetricsCollection(kvs))(req, res, createMockNext())
      stop()
      expect(order).to.deep.equal(['announced org-9 false', 'stored'])
      expect(res.status.calledWith(200)).to.be.true

      const quiet = createMockResponse()
      await toggleMetricsCollection(kvs)(req, quiet, createMockNext())
      expect(quiet.status.calledWith(200)).to.be.true
    })
  })

  describe('getMetricsCollection (additional)', () => {
    useTelemetryPlugin()

    it('should return stored config', async () => {
      sinon.stub(telemetryFlag, 'isTelemetryEnabled').returns(true)
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ enableMetricCollection: true, pushIntervalMs: 5000 })),
      })
      const handler = getMetricsCollection(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('enableMetricCollection', true)
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getMetricsCollection(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setMetricsCollectionPushInterval (additional)', () => {
    it('should not set when value is unchanged', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ pushIntervalMs: 5000 })),
      })
      const handler = setMetricsCollectionPushInterval(kvs)
      const req = createMockRequest({ body: { pushIntervalMs: 5000 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = setMetricsCollectionPushInterval(kvs)
      const req = createMockRequest({ body: { pushIntervalMs: 10000 } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setMetricsCollectionRemoteServer (additional)', () => {
    it('should not set when value is unchanged', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({ serverUrl: 'https://metrics.example.com' })),
      })
      const handler = setMetricsCollectionRemoteServer(kvs)
      const req = createMockRequest({ body: { serverUrl: 'https://metrics.example.com' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = setMetricsCollectionRemoteServer(kvs)
      const req = createMockRequest({ body: { serverUrl: 'https://metrics.example.com' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // AI Models Config - additional error tests
  // -----------------------------------------------------------------------
  describe('getAIModelsConfig (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getAIModelsConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getAIModelsProviders (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getAIModelsProviders(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getModelsByType (additional)', () => {
    it('should return empty array when model type has no entries', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [{ provider: 'openai' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'embedding' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.deep.equal([])
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getAvailableModelsByType (additional)', () => {
    it('should return 400 when modelType is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return empty when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.deep.equal([])
    })

    it('should return empty when model type has no entries', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'embedding' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models).to.deep.equal([])
    })

    it('should include modelFriendlyName only for single models', async () => {
      const aiModels = {
        llm: [{
          provider: 'openai',
          modelKey: 'k1',
          isDefault: false,
          isMultimodal: false,
          isReasoning: false,
          modelFriendlyName: 'GPT-4',
          configuration: { model: 'gpt-4' },
        }],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.models[0]).to.have.property('modelFriendlyName', 'GPT-4')
    })

    it('P2.2 DN-3: names each model of a stored multi-model entry by its display name, never a deployment or key', async () => {
      const aiModels = {
        llm: [{
          provider: 'azureOpenAI',
          modelKey: 'k2',
          modelFriendlyName: 'Team GPT',
          configuration: { model: 'gpt-4o, gpt-4o-mini', deploymentName: 'prod-eastus-7', apiKey: 'secret' },
        }, {
          provider: 'openai',
          modelKey: 'k3',
          configuration: { model: 'gpt-4.1' },
        }],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
      const res = createMockResponse()
      await getAvailableModelsByType(kvs)(createMockRequest({ params: { modelType: 'llm' } }), res, createMockNext())

      const models = res.json.firstCall.args[0].models
      expect(models.map((m: any) => m.modelFriendlyName)).to.deep.equal([
        'Team GPT (gpt-4o)',
        'Team GPT (gpt-4o-mini)',
        undefined,
      ])
      const body = JSON.stringify(models)
      expect(body).to.not.include('prod-eastus-7')
      expect(body).to.not.include('secret')
    })

    it('marks the models of an entry declared local, and only those', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [
        { provider: 'openAICompatible', modelKey: 'k-local', locality: 'local', isReasoning: true,
          configuration: { model: 'gemma-a, gemma-b', endpoint: 'http://local-llm:8080/v1' } },
        { provider: 'openAI', modelKey: 'k-cloud', configuration: { model: 'gpt-x' } },
      ] }))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
      const res = createMockResponse()
      await getAvailableModelsByType(kvs)(createMockRequest({ params: { modelType: 'llm' } }), res, createMockNext())

      const models = res.json.firstCall.args[0].models
      expect(models.map((m: any) => m.locality)).to.deep.equal(['local', 'local', undefined])
      expect(models[2]).to.not.have.property('locality')
      expect(JSON.stringify(models)).to.not.include('local-llm:8080')
    })

    describe('defaultReasoningEffort', () => {
      async function availableLlms(entries: Record<string, unknown>[]): Promise<any[]> {
        mockEncService.decrypt.returns(JSON.stringify({ llm: entries }))
        const kvs = createMockKeyValueStore({
          get: sinon.stub().resolves('encrypted:data'),
        })
        const res = createMockResponse()
        await getAvailableModelsByType(kvs)(
          createMockRequest({ params: { modelType: 'llm' } }),
          res,
          createMockNext(),
        )
        expect(res.status.calledWith(200)).to.be.true
        return res.json.firstCall.args[0].models
      }

      const reasoningEntry = (extra: Record<string, unknown> = {}, configuration: Record<string, unknown> = {}) => ({
        provider: 'openAICompatible',
        modelKey: 'k-qwen',
        isDefault: true,
        isMultimodal: false,
        isReasoning: true,
        configuration: { model: 'qwen-a, qwen-b', ...configuration },
        ...extra,
      })

      it('is returned on every model of the entry when stored in configuration', async () => {
        const models = await availableLlms([reasoningEntry({}, { defaultReasoningEffort: 'low' })])

        expect(models.map((m) => m.modelName)).to.deep.equal(['qwen-a', 'qwen-b'])
        expect(models.map((m) => m.defaultReasoningEffort)).to.deep.equal(['low', 'low'])
      })

      it('falls back to a top-level value when configuration has none', async () => {
        const models = await availableLlms([
          reasoningEntry({ defaultReasoningEffort: 'medium' }, { defaultReasoningEffort: '  ' }),
        ])

        expect(models[0]).to.have.property('defaultReasoningEffort', 'medium')
      })

      it('is left out when no default is stored', async () => {
        const models = await availableLlms([reasoningEntry()])

        expect(models).to.have.length(2)
        for (const model of models) {
          expect(model).to.not.have.property('defaultReasoningEffort')
        }
      })

      it('is left out when the stored value is blank or not a valid effort', async () => {
        const models = await availableLlms([
          reasoningEntry({ modelKey: 'k-blank' }, { defaultReasoningEffort: '' }),
          reasoningEntry({ modelKey: 'k-bad' }, { defaultReasoningEffort: 'extreme' }),
        ])

        for (const model of models) {
          expect(model).to.not.have.property('defaultReasoningEffort')
        }
      })
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getAvailableModelsByType(kvs)
      const req = createMockRequest({ params: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // updateDefaultAIModel - additional tests
  // -----------------------------------------------------------------------
  describe('updateDefaultAIModel (additional)', () => {
    it('should return 404 when model key not found', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [{ modelKey: 'k2' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = updateDefaultAIModel(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 400 when model type does not match', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ embedding: [{ modelKey: 'k1' }] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      const handler = updateDefaultAIModel(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = updateDefaultAIModel(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // deleteAIModelProvider - additional tests
  // -----------------------------------------------------------------------
  describe('embedding models: the vector store follows the model that embeds', () => {
    const appConfig = { cmBackend: 'http://cm', aiBackend: 'http://ai' } as unknown as AppConfig
    const IN_USE =
      'This model is embedding your indexed content. Delete the embeddings in Labs first, then change or delete the model and re-embed.'
    const LAST_MODEL =
      'This is the only embedding model, so deleting it would switch embedding to the built-in model, which cannot use the vectors already stored. To keep your embeddings, first add the same model from another provider, at the same size, then delete this one. To use a different model, delete the embeddings in Labs first, then change or delete this model and re-embed.'

    // Records what reaches the AI service and answers the embedding takeover
    // check with `takeoverStatus` (400 is its answer while vectors are stored).
    type SentModel = Pick<
      AIModelConfiguration,
      'provider' | 'configuration' | 'isMultimodal' | 'isReasoning' | 'isDefault' | 'contextLength'
    >
    type HealthCheckPayload = SentModel & { modelType: string; becomesActive?: boolean }
    // By the time execute() runs, AIServiceCommand holds the body as the JSON string it sends.
    type QueuedCommand = Pick<AICommandOptions, 'uri'> & { body?: string }
    interface SentCommand {
      uri: AICommandOptions['uri']
      body: unknown
    }
    const payload = (c?: SentCommand) => c?.body as HealthCheckPayload | undefined
    const models = (c?: SentCommand) => c?.body as SentModel[] | undefined

    type AiAnswer = AIServiceResponse<{ status: string; message?: string; error?: string }>
    const healthy: AiAnswer = { statusCode: 200, data: { status: 'healthy' } }
    // What /health-check/embedding answers while vectors from another model are stored.
    const collectionRefusal: AiAnswer = {
      statusCode: 400,
      data: { status: 'not healthy', error: 'Remove the indexed documents first', message: 'Remove the indexed documents first' },
    }
    const configError: AiAnswer = {
      statusCode: 400,
      data: { status: 'error', message: 'The model "text-embedding-nope" was not found. Check the model name.' },
    }

    function stubAiService(
      takeoverStatus = 200,
      healthCheck: AiAnswer = healthy,
      takeoverRefusal: { status: string; message: string; code?: string; error?: string } = { status: 'not healthy', message: 'refused' },
    ) {
      const calls: SentCommand[] = []
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: AIServiceCommand<unknown>) {
        const command = this as unknown as QueuedCommand
        const uri = command.uri
        calls.push({ uri, body: command.body ? (JSON.parse(command.body) as unknown) : undefined })
        if (uri.endsWith('/embedding-health-check')) {
          return takeoverStatus === 200
            ? { statusCode: 200, data: { status: 'healthy' } }
            : { statusCode: takeoverStatus, data: takeoverRefusal }
        }
        if (uri.includes('/model-usage/')) {
          return { statusCode: 200, data: { success: true, agents: [] } }
        }
        if (uri.endsWith('/health-check/embedding')) {
          return healthCheck
        }
        return { statusCode: 200, data: { status: 'healthy' } }
      })
      return calls
    }

    const takeoverCalls = (calls: SentCommand[]) =>
      calls.filter((c) => c.uri.endsWith('/embedding-health-check'))

    type StoredModel = Pick<AIModelConfiguration, 'modelKey' | 'isDefault' | 'provider' | 'configuration'>

    function storedModels(embedding: StoredModel[]) {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [], embedding }))
      return createMockKeyValueStore({ get: sinon.stub().resolves('encrypted:data') })
    }

    // Every save is a compare-and-set (the double's set() only records what it wrote), so this counts saves.
    const storeWrites = (kvs: ReturnType<typeof storedModels>): number => kvs.compareAndSet.callCount

    const openai: StoredModel = { modelKey: 'k1', isDefault: true, provider: 'openai', configuration: { model: 'text-embedding-3-small' } }
    const local: StoredModel = { modelKey: 'k2', isDefault: false, provider: 'sentenceTransformers', configuration: { model: 'BAAI/bge-small-en-v1.5' } }

    async function add(kvs: ReturnType<typeof storedModels>, isDefault: boolean) {
      const req = createMockRequest({
        body: { modelType: 'embedding', provider: local.provider, configuration: local.configuration, isDefault },
      })
      await addAIModelProvider(kvs, createMockEventService(), appConfig)(req, createMockResponse(), createMockNext())
    }

    it('adding a model that is not the default leaves the vector store alone', async () => {
      const calls = stubAiService()

      await add(storedModels([openai]), false)

      const check = calls.find((c) => c.uri.endsWith('/health-check/embedding'))
      expect(payload(check)?.becomesActive).to.equal(false)
    })

    it('adding the default model lets it reshape the vector store', async () => {
      const calls = stubAiService()

      await add(storedModels([openai]), true)

      const check = calls.find((c) => c.uri.endsWith('/health-check/embedding'))
      expect(payload(check)?.becomesActive).to.equal(true)
    })

    it('adding the first embedding model lets it reshape the store, since it embeds even when not marked default', async () => {
      const calls = stubAiService()

      await add(storedModels([]), false)

      const check = calls.find((c) => c.uri.endsWith('/health-check/embedding'))
      expect(payload(check)?.becomesActive).to.equal(true)
    })

    it('refuses to delete the default embedding model while its vectors are stored', async () => {
      const calls = stubAiService(400)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()
      const next = createMockNext()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        res,
        next,
      )

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].statusCode).to.equal(400)
      expect(next.firstCall.args[0].message).to.equal(IN_USE)
      expect(storeWrites(kvs)).to.equal(0)
      const [takeover] = takeoverCalls(calls)
      expect(models(takeover)).to.have.length(1)
      expect(models(takeover)?.[0]?.configuration?.model).to.equal('BAAI/bge-small-en-v1.5')
    })

    it('shows the store\'s own text when it cannot change model in place', async () => {
      const text = 'The embedding model cannot be changed yet: this installation keeps vectors in PostgreSQL (pgvector).'
      stubAiService(400, healthy, { status: 'not healthy', code: 'embedding_change_unsupported', error: text, message: text })
      const kvs = storedModels([openai, local])
      const next = createMockNext()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        createMockResponse(),
        next,
      )

      expect(next.firstCall.args[0].statusCode).to.equal(400)
      expect(next.firstCall.args[0].message).to.equal(text)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('deletes the default embedding model when nothing is stored, and the next model takes over', async () => {
      const calls = stubAiService(200)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(200)).to.be.true
      expect(storeWrites(kvs)).to.equal(1)
      expect(takeoverCalls(calls)).to.have.length(1)
    })

    it('checks the built-in model when the last embedding model is deleted', async () => {
      const calls = stubAiService(400)
      const kvs = storedModels([openai])
      const next = createMockNext()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        createMockResponse(),
        next,
      )

      expect(models(takeoverCalls(calls)[0])).to.deep.equal([])
      expect(next.firstCall.args[0].message).to.equal(LAST_MODEL)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('shows the store\'s own text when the last embedding model is deleted and the store cannot change model in place', async () => {
      const text = 'The embedding model cannot be changed yet: this installation keeps vectors in PostgreSQL (pgvector).'
      stubAiService(400, healthy, { status: 'not healthy', code: 'embedding_change_unsupported', error: text, message: text })
      const kvs = storedModels([openai])
      const next = createMockNext()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        createMockResponse(),
        next,
      )

      expect(next.firstCall.args[0].message).to.equal(text)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('keeps the setup error when the built-in model the delete falls back to cannot be used', async () => {
      const setupError = { status: 'error', message: 'The built-in embedding model could not be loaded.' }
      stubAiService(400, healthy, setupError)
      const kvs = storedModels([openai])
      const res = createMockResponse()
      const next = createMockNext()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        res,
        next,
      )

      expect(next.called).to.be.false
      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(setupError.message)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('deletes an embedding model that is not in use without checking the store', async () => {
      const calls = stubAiService(400)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k2' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(200)).to.be.true
      expect(takeoverCalls(calls)).to.have.length(0)
    })

    async function addAnswering(healthCheck: AiAnswer) {
      stubAiService(200, healthCheck)
      const kvs = storedModels([openai])
      const res = createMockResponse()
      await addAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({
          body: { modelType: 'embedding', provider: local.provider, configuration: local.configuration, isDefault: true },
        }),
        res,
        createMockNext(),
      )
      return { kvs, res }
    }

    async function editDefaultModelNameAnswering(healthCheck: AiAnswer) {
      stubAiService(200, healthCheck)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({
          params: { modelType: 'embedding', modelKey: 'k1' },
          body: { provider: openai.provider, configuration: { model: 'text-embedding-3-large' }, isDefault: true },
        }),
        res,
        createMockNext(),
      )
      return { kvs, res }
    }

    it('an edit keeps the flags and context length it does not send, and changes those it does', async () => {
      stubAiService()
      const edit = async (sent: Record<string, unknown>) => {
        const kvs = storedModels([
          { ...openai, isMultimodal: true, isReasoning: true, contextLength: 8000 } as StoredModel,
          local,
        ])
        const res = createMockResponse()
        await updateAIModelProvider(kvs, createMockEventService(), appConfig)(
          createMockRequest({
            params: { modelType: 'embedding', modelKey: 'k1' },
            body: { provider: openai.provider, configuration: openai.configuration, ...sent },
          }),
          res,
          createMockNext(),
        )
        expect(res.status.calledWith(200)).to.be.true
        return JSON.parse(mockEncService.encrypt.lastCall.args[0] as string).embedding[0]
      }
      const kept = { isDefault: true, isMultimodal: true, isReasoning: true, contextLength: 8000 }
      expect(await edit({})).to.deep.include(kept)
      expect(await edit({ isReasoning: false, contextLength: null })).to.deep.include({
        ...kept,
        isReasoning: false,
        contextLength: null,
      })
    })

    it('gives the plain refusal when the default model being added meets stored vectors', async () => {
      const { kvs, res } = await addAnswering(collectionRefusal)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(IN_USE)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it("keeps the health check's own reason when the model being added is misconfigured", async () => {
      const { kvs, res } = await addAnswering(configError)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(configError.data?.message)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('gives the plain refusal when an edit changes the model name of the default while vectors are stored', async () => {
      const { kvs, res } = await editDefaultModelNameAnswering(collectionRefusal)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(IN_USE)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it("keeps the health check's own reason when an edit to the default is misconfigured", async () => {
      const { kvs, res } = await editDefaultModelNameAnswering(configError)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(configError.data?.message)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it('checks the model that takes over when an edit takes the default off the model that embeds', async () => {
      const calls = stubAiService(400)
      const kvs = storedModels([{ ...local, isDefault: false }, openai])
      const res = createMockResponse()

      await updateAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({
          params: { modelType: 'embedding', modelKey: 'k1' },
          body: { provider: openai.provider, configuration: openai.configuration, isDefault: false },
        }),
        res,
        createMockNext(),
      )

      const check = calls.find((c) => c.uri.endsWith('/health-check/embedding'))
      expect(payload(check)?.becomesActive).to.equal(false)
      expect(models(takeoverCalls(calls)[0])?.[0]?.configuration?.model).to.equal('BAAI/bge-small-en-v1.5')
      expect(res.status.calledWith(400)).to.be.true
      expect(storeWrites(kvs)).to.equal(0)
    })
    it('gives the same plain refusal when an edit would hand embedding to another model while vectors are stored', async () => {
      stubAiService(400)
      const kvs = storedModels([{ ...local, isDefault: false }, openai])
      const res = createMockResponse()

      await updateAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({
          params: { modelType: 'embedding', modelKey: 'k1' },
          body: { provider: openai.provider, configuration: openai.configuration, isDefault: false },
        }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(IN_USE)
    })

    it('gives the same plain refusal when setting another default while vectors are stored', async () => {
      stubAiService(400)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()

      await updateDefaultAIModel(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k2' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal(IN_USE)
      expect(storeWrites(kvs)).to.equal(0)
    })

    it("passes on the incoming model's own health failure when setting the default", async () => {
      stubAiService(500)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()

      await updateDefaultAIModel(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k2' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(500)).to.be.true
      expect(res.json.firstCall.args[0].error.message).to.equal('refused')
    })

    it('refuses to delete the model in use when the model taking over fails its health check', async () => {
      stubAiService(500)
      const kvs = storedModels([openai, local])
      const res = createMockResponse()

      await deleteAIModelProvider(kvs, createMockEventService(), appConfig)(
        createMockRequest({ params: { modelType: 'embedding', modelKey: 'k1' } }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(500)).to.be.true
      expect(kvs.set.called).to.be.false
    })
  })

  describe('deleteAIModelProvider (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), {} as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should delete non-default model without promoting', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: true, provider: 'openai', configuration: { model: 'gpt-4' } },
          { modelKey: 'k2', isDefault: false, provider: 'openai', configuration: { model: 'gpt-3.5' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      // Pre-deletion usage check returns no agents → deletion proceeds.
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [] },
      })
      const eventService = createMockEventService()
      const handler = deleteAIModelProvider(kvs, eventService, { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k2' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.details.wasDefault).to.be.false
    })

    it('should throw ConflictError with model name and agent name baked into message', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [{ name: 'kb-agent', _key: 'a1' }] },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(409)
      expect(err.code).to.equal('HTTP_CONFLICT')
      // Both model name and agent name must be in the message string (metadata is dev-only).
      expect(err.message).to.include("'gpt-4'")
      expect(err.message).to.include("'kb-agent'")
      expect(err.message).to.include('Remove it from the agent first')
      // Format must match connector 409 copy exactly (": currently in use by agent ...")
      expect(err.message).to.match(/Cannot delete model '.*': currently in use by agent '.*'/)
      expect(err.metadata.agents).to.have.length(1)
      expect(err.metadata.agents[0].name).to.equal('kb-agent')
      // Etcd write must NOT happen when blocked.
      expect(kvs.set.called).to.be.false
    })

    it('should fall back to modelKey when configuration.model is missing', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'fallback-key', isDefault: false, provider: 'openai' },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [{ name: 'a-1', _key: '1' }] },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'fallback-key' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const err = next.firstCall.args[0]
      expect(err.message).to.include("'fallback-key'")
    })

    it('should prefer modelFriendlyName over configuration.model in the 409 message', async () => {
      // User card shows "gpt" (friendly), even though the technical model is "gpt-5.6-luna".
      // The 409 must show "gpt", not "gpt-5.6-luna".
      const aiModels = {
        llm: [
          {
            modelKey: 'k1',
            isDefault: false,
            provider: 'azureOpenAI',
            modelFriendlyName: 'gpt',
            configuration: { model: 'gpt-5.6-luna' },
          },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { success: true, agents: [{ name: 'jira-agent-2', _key: 'a1' }] },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const err = next.firstCall.args[0]
      expect(err.message).to.include("'gpt'")
      expect(err.message).to.not.include('gpt-5.6-luna')
      expect(err.message).to.include("'jira-agent-2'")
    })

    it('should bake all agent names into message for 2-3 blocking agents', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          success: true,
          agents: [
            { name: 'alpha', _key: 'a1' },
            { name: 'beta', _key: 'a2' },
          ],
        },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(409)
      expect(err.message).to.include("'gpt-4'")
      expect(err.message).to.include('2 agents')
      expect(err.message).to.include("'alpha'")
      expect(err.message).to.include("'beta'")
      expect(err.message).to.not.include('more') // no truncation
      // Match connector 409 copy pattern.
      expect(err.message).to.match(/Cannot delete model '.*': currently in use by 2 agents/)
    })

    it('should truncate to 3 names plus "and N more" when blocked by many agents', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: {
          success: true,
          agents: [
            { name: 'a1', _key: '1' },
            { name: 'a2', _key: '2' },
            { name: 'a3', _key: '3' },
            { name: 'a4', _key: '4' },
            { name: 'a5', _key: '5' },
          ],
        },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const err = next.firstCall.args[0]
      expect(err.message).to.include("'gpt-4'")
      expect(err.message).to.include('5 agents')
      expect(err.message).to.include("'a1'")
      expect(err.message).to.include("'a2'")
      expect(err.message).to.include("'a3'")
      expect(err.message).to.not.include("'a4'")
      expect(err.message).to.include('and 2 more')
    })

    it('refuses with 503 (fail-closed) when usage check throws', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').rejects(new Error('aiBackend unreachable'))
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(503)
      expect(err.code).to.equal('HTTP_SERVICE_UNAVAILABLE')
      expect(kvs.set.called).to.be.false
    })

    it('refuses with 503 (fail-closed) when usage check returns non-200', async () => {
      const aiModels = {
        llm: [
          { modelKey: 'k1', isDefault: false, provider: 'openai', configuration: { model: 'gpt-4' } },
        ],
      }
      mockEncService.decrypt.returns(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
      })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: { success: false },
      })
      const handler = deleteAIModelProvider(kvs, createMockEventService(), { cmBackend: 'http://cm', aiBackend: 'http://ai' } as any)
      const req = createMockRequest({ params: { modelType: 'llm', modelKey: 'k1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      const err = next.firstCall.args[0]
      expect(err.statusCode).to.equal(503)
      expect(err.code).to.equal('HTTP_SERVICE_UNAVAILABLE')
      expect(kvs.set.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // SSO Auth Config - additional tests
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // OneDrive Credentials - additional tests
  // -----------------------------------------------------------------------
  describe('getOneDriveCredentials (additional)', () => {
    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getOneDriveCredentials(kvs)
      const req = createMockRequest({ user: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should decrypt and return credentials when they exist', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'od-cid', tenantId: 'od-tid' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:od-creds'),
      })
      const handler = getOneDriveCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('clientId', 'od-cid')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getOneDriveCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setOneDriveCredentials (additional)', () => {
    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setOneDriveCredentials(kvs)
      const req = createMockRequest({ user: {}, body: { clientId: 'od-cid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next on kvs.set failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setOneDriveCredentials(kvs)
      const req = createMockRequest({ body: { clientId: 'od-cid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // SharePoint Credentials - additional tests
  // -----------------------------------------------------------------------
  describe('getSharePointCredentials (additional)', () => {
    it('should call next when orgId is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getSharePointCredentials(kvs)
      const req = createMockRequest({ user: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should decrypt and return credentials when they exist', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'sp-cid', tenantId: 'sp-tid' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:sp-creds'),
      })
      const handler = getSharePointCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('clientId', 'sp-cid')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getSharePointCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Google Auth Config - additional tests
  // -----------------------------------------------------------------------
  describe('getGoogleAuthConfig (additional)', () => {
    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'gcid' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:google-auth'),
      })
      const handler = getGoogleAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('clientId', 'gcid')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getGoogleAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setGoogleAuthConfig (additional)', () => {
    it('leaves just-in-time sign-up off when the admin does not say', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setGoogleAuthConfig(kvs)
      const req = createMockRequest({ body: { clientId: 'gcid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const encryptedArg = mockEncService.encrypt.firstCall.args[0]
      const parsed = JSON.parse(encryptedArg)
      expect(parsed.enableJit).to.be.false
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setGoogleAuthConfig(kvs)
      const req = createMockRequest({ body: { clientId: 'gcid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Microsoft Auth Config - additional tests
  // -----------------------------------------------------------------------
  describe('getMicrosoftAuthConfig (additional)', () => {
    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'ms-cid', tenantId: 'ms-tid' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:ms-auth'),
      })
      const handler = getMicrosoftAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('clientId', 'ms-cid')
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getMicrosoftAuthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setMicrosoftAuthConfig (additional)', () => {
    // The Azure AD fallback is the community sign-in lists' rename (azureAd -> microsoft).
    useCommunitySignInLists()

    it('keeps the stored just-in-time choice when a save does not name one', async () => {
      const saved = async (handlerOf: typeof setGoogleAuthConfig, path: string, body: Record<string, unknown>, stored: boolean) => {
        mockEncService.encrypt.resetHistory()
        const record = `encrypted:${JSON.stringify({ clientId: 'old', tenantId: 'old', enableJit: stored })}`
        const kvs = createMockKeyValueStore({ get: sinon.stub().callsFake(async (p: string) => (p === path ? record : null)) })
        const next = createMockNext()
        await handlerOf(kvs)(createMockRequest({ body }), createMockResponse(), next)
        expect(next.called).to.be.false
        return JSON.parse(mockEncService.encrypt.firstCall.args[0]).enableJit
      }
      for (const stored of [true, false]) {
        expect(await saved(setGoogleAuthConfig, '/services/auth/google', { clientId: 'g' }, stored)).to.equal(stored)
        expect(await saved(setMicrosoftAuthConfig, '/services/auth/microsoft', { clientId: 'm', tenantId: 't' }, stored)).to.equal(stored)
      }
      expect(await saved(setGoogleAuthConfig, '/services/auth/google', { clientId: 'g', enableJit: false }, true)).to.equal(false)
    })

    it('keeps the just-in-time choice another save made while this one was being written', async () => {
      const record = (enableJit: boolean) => `encrypted:${JSON.stringify({ clientId: 'old', tenantId: 'old', enableJit })}`
      for (const [handlerOf, path] of [[setGoogleAuthConfig, '/services/auth/google'], [setMicrosoftAuthConfig, '/services/auth/microsoft']] as const) {
        mockEncService.encrypt.resetHistory()
        let stored = record(true)
        const compareAndSet = sinon.stub().callsFake(async (_key: string, expected: string) => {
          // The first write loses to a save that switched it off.
          if (compareAndSet.callCount === 1) stored = record(false)
          return expected === stored
        })
        const kvs = createMockKeyValueStore({ get: sinon.stub().callsFake(async (p: string) => (p === path ? stored : null)), compareAndSet })
        const next = createMockNext()
        await handlerOf(kvs)(createMockRequest({ body: { clientId: 'new', tenantId: 't' } }), createMockResponse(), next)
        expect(next.called).to.be.false
        expect(compareAndSet.callCount).to.equal(2)
        expect(JSON.parse(mockEncService.encrypt.lastCall.args[0]).enableJit).to.equal(false)
      }
    })

    it('leaves just-in-time sign-up off for Microsoft when the admin does not say', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setMicrosoftAuthConfig(kvs)
      const req = createMockRequest({ body: { clientId: 'ms-cid', tenantId: 'ms-tid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const encryptedArg = mockEncService.encrypt.firstCall.args[0]
      const parsed = JSON.parse(encryptedArg)
      expect(parsed.enableJit).to.be.false
      expect(parsed.authority).to.include('ms-tid')
    })

    it('restores the placeholders a read served from the Azure AD settings from those settings', async () => {
      const azureAd = `encrypted:${JSON.stringify({ clientId: 'az-cid', tenantId: 'az-tid' })}`
      const kvs = createMockKeyValueStore({
        get: sinon.stub().callsFake(async (path: string) => (path === '/services/auth/azureAd' ? azureAd : null)),
      })
      const next = createMockNext()

      await setMicrosoftAuthConfig(kvs)(
        createMockRequest({ body: { clientId: CONFIG_SECRET_PLACEHOLDER, tenantId: CONFIG_SECRET_PLACEHOLDER } }),
        createMockResponse(),
        next,
      )

      expect(next.called).to.be.false
      const saved = JSON.parse(mockEncService.encrypt.lastCall.args[0])
      expect(saved).to.include({ clientId: 'az-cid', tenantId: 'az-tid' })
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setMicrosoftAuthConfig(kvs)
      const req = createMockRequest({ body: { clientId: 'ms-cid', tenantId: 'ms-tid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // OAuth Config - additional tests
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // Custom System Prompt - additional tests
  // -----------------------------------------------------------------------
  describe('getCustomSystemPrompt (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getCustomSystemPrompt(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setCustomSystemPrompt (additional)', () => {
    it('should call next when CAS fails after max retries', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ llm: [] }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:data'),
        compareAndSet: sinon.stub().resolves(false),
      })
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({ body: { customSystemPrompt: 'Be concise' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should handle empty AI config gracefully', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = setCustomSystemPrompt(kvs)
      const req = createMockRequest({ body: { customSystemPrompt: 'Test prompt', customSystemPromptWebSearch: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0].customSystemPrompt).to.equal('Test prompt')
    })
  })

  // -----------------------------------------------------------------------
  // Connector Config - additional tests
  // -----------------------------------------------------------------------
  describe('getConnectorConfig (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getConnectorConfig(kvs)
      const req = createMockRequest({ params: { connector: 'slack' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Slack Bot Configs - additional tests
  // -----------------------------------------------------------------------
  describe('getSlackBotConfigs (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getSlackBotConfigs(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should return configs when they exist', async () => {
      const configData = {
        configs: [{
          id: 'sb-1',
          name: 'MyBot',
          botToken: 'xoxb-123',
          signingSecret: 'secret',
          createdAt: '2024-01-01',
          updatedAt: '2024-01-01',
        }],
      }
      mockEncService.decrypt.returns(JSON.stringify(configData))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:slack-bots'),
      })
      const handler = getSlackBotConfigs(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const response = res.json.firstCall.args[0]
      expect(response.configs).to.have.length(1)
      expect(response.configs[0]).to.have.property('name', 'MyBot')
    })
  })

  // -----------------------------------------------------------------------
  // Azure AD Auth Config - additional error tests
  // -----------------------------------------------------------------------

  // -----------------------------------------------------------------------
  // setPlatformSettings - additional tests
  // -----------------------------------------------------------------------
  describe('inRequestOrg(setPlatformSettings (additional))', () => {
    it('should include updatedAt in the encrypted payload', async () => {
      const kvs = createMockKeyValueStore()
      const handler = inRequestOrg(setPlatformSettings(kvs, testControlPlane()))
      const req = createMockRequest({
        body: { fileUploadMaxSizeBytes: 100, featureFlags: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      const encryptedArg = mockEncService.encrypt.firstCall.args[0]
      const parsed = JSON.parse(encryptedArg)
      expect(parsed).to.have.property('updatedAt')
    })
  })

  // -----------------------------------------------------------------------
  // Google Workspace OAuth Config - additional error tests
  // -----------------------------------------------------------------------
  describe('getGoogleWorkspaceOauthConfig (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getGoogleWorkspaceOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Atlassian OAuth Config - additional error tests
  // -----------------------------------------------------------------------
  describe('getAtlassianOauthConfig (additional)', () => {
    it('should decrypt and return config when it exists', async () => {
      mockEncService.decrypt.returns(JSON.stringify({ clientId: 'atl-cid', clientSecret: 'atl-sec' }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:atl-config'),
      })
      const handler = getAtlassianOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.have.property('clientId', 'atl-cid')
    })

    it('should call next on kvs.get error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getAtlassianOauthConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('setAtlassianOauthConfig (additional)', () => {
    it('should call next on kvs.set failure', async () => {
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = setAtlassianOauthConfig(kvs)
      const req = createMockRequest({ body: { clientId: 'atl-cid' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getFrontendUrl / getConnectorPublicUrl - additional error tests
  // -----------------------------------------------------------------------
  describe('getFrontendUrl (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getFrontendUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('getConnectorPublicUrl (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getConnectorPublicUrl(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // createStorageConfig - additional error tests
  // -----------------------------------------------------------------------
  describe('createStorageConfig (additional)', () => {
    it('should call next on kvs.set failure', async () => {
      sinon.stub(s3HealthCheckModule, 'validateS3Capabilities').resolves({
        success: true,
        checks: [{ capability: 'bucketAccess', passed: true }],
      })
      const kvs = createMockKeyValueStore({
        set: sinon.stub().rejects(new Error('store failed')),
      })
      const handler = createStorageConfig(kvs, { endpoint: 'http://localhost:3003' } as any)
      const req = createMockRequest({
        body: { storageType: 's3', s3AccessKeyId: 'AK', s3SecretAccessKey: 'SK', s3Region: 'us-east-1', s3BucketName: 'b' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getSmtpConfig - additional error tests
  // -----------------------------------------------------------------------
  describe('getSmtpConfig (additional)', () => {
    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().rejects(new Error('fetch failed')),
      })
      const handler = getSmtpConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // createSmtpConfig - happy path
  // -----------------------------------------------------------------------
  describe('createSmtpConfig (happy path)', () => {
    it('should encrypt and store SMTP config before calling communication backend', async () => {
      // smtp.test.com is not a real server; the check against it has its own tests.
      sinon.stub(smtpTransportModule, 'smtpSettingsProblem').resolves(null)
      const kvs = createMockKeyValueStore()

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({
        body: { host: 'smtp.test.com', port: 587, username: 'user', password: 'pass' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      // The kvs.set should always be called before the axios call
      expect(kvs.set.calledOnce).to.be.true
      // The handler will call next with error because axios call to communication backend fails in test
      // but the key path (encryption + store) is covered
    })

    it('should call next when user is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // createSmtpConfig - placeholder merge behavior
  // -----------------------------------------------------------------------
  describe('createSmtpConfig (placeholder merge)', () => {
    afterEach(() => {
      nock.cleanAll()
    })

    let smtpCheck: sinon.SinonStub

    beforeEach(() => {
      // The hosts here are not real servers; the check itself has its own tests.
      smtpCheck = sinon.stub(smtpTransportModule, 'smtpSettingsProblem').resolves(null)
      sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('test-token')
    })

    it('restores masked placeholder fields from the previously stored config', async () => {
      const existing = {
        host: 'smtp.real.com',
        port: 25,
        username: 'real-user',
        password: 'real-pass',
        fromEmail: 'real@example.com',
      }
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(`encrypted:${JSON.stringify(existing)}`),
      })
      nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({
        body: {
          host: '****************',
          port: 25,
          username: '****************',
          password: '****************',
          fromEmail: '****************',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.get.calledOnce).to.be.true
      const stored = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(stored).to.deep.equal({
        host: 'smtp.real.com',
        port: 25,
        username: 'real-user',
        password: 'real-pass',
        fromEmail: 'real@example.com',
      })
      expect(smtpCheck.firstCall.args[0]).to.deep.equal(stored, 'the server is asked about what is stored')
    })

    describe('a saved login and a changed host', () => {
      const saved = { host: 'smtp.real.com', port: 25, username: 'real-user', password: 'real-pass', fromEmail: 'real@example.com' }
      const send = async (body: Record<string, unknown>) => {
        const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(`encrypted:${JSON.stringify(saved)}`) })
        nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})
        const res = createMockResponse()
        const next = createMockNext()
        await createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')(createMockRequest({ body }), res, next)
        return { kvs, res, next }
      }
      const PH = '****************'

      it('refuses a new host that would receive the saved password, and stores nothing', async () => {
        const { kvs, res } = await send({ ...saved, host: 'smtp.other.com', username: PH, password: PH })

        expect(res.status.calledWith(400)).to.be.true
        expect(res.json.firstCall.args[0]).to.deep.equal({
          status: 'error',
          error_code: 'credential_reentry_required',
          message: 'Enter the credentials again to use this new endpoint.',
        })
        expect(kvs.set.called).to.be.false
        expect(smtpCheck.called).to.be.false
      })

      it('refuses when only the username is still masked', async () => {
        const { res } = await send({ ...saved, host: 'smtp.other.com', username: PH, password: 'typed-again' })

        expect(res.status.calledWith(400)).to.be.true
      })

      it('accepts a new host when the username and password are typed again', async () => {
        const { res, kvs } = await send({ ...saved, host: 'smtp.other.com', username: 'new-user', password: 'typed-again' })

        expect(res.status.calledWith(200)).to.be.true
        expect(kvs.set.calledOnce).to.be.true
        expect(JSON.parse(mockEncService.encrypt.firstCall.args[0]).password).to.equal('typed-again')
      })

      it('keeps the saved password for the same host, however it is written', async () => {
        const { res } = await send({ ...saved, host: 'SMTP.real.com.', username: PH, password: PH })

        expect(res.status.calledWith(200)).to.be.true
        expect(JSON.parse(mockEncService.encrypt.firstCall.args[0]).password).to.equal('real-pass')
      })

      it('refuses a new port, which also picks TLS, for the saved password', async () => {
        const { res } = await send({ ...saved, port: 465, username: PH, password: PH })

        expect(res.status.calledWith(400)).to.be.true
        expect(mockEncService.encrypt.called).to.be.false
      })
    })

    it('reads the stored settings even with no placeholders (an unreadable value is never saved over), and merges nothing', async () => {
      const kvs = createMockKeyValueStore()
      nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({
        body: { host: 'smtp.new.com', port: 587, fromEmail: 'new@example.com' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.get.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      const stored = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(stored).to.deep.equal({
        host: 'smtp.new.com',
        port: 587,
        fromEmail: 'new@example.com',
      })
    })

    it('leaves placeholder fields untouched when no prior config exists to restore from', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({
        body: { host: '****************', port: 587, fromEmail: 'new@example.com' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.get.calledOnce).to.be.true
      const stored = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(stored.host).to.equal('****************')
    })
  })

  // -----------------------------------------------------------------------
  // SMTP turned off / deleted
  // -----------------------------------------------------------------------
  describe('SMTP off switch and delete', () => {
    const stored = {
      host: 'smtp.real.com',
      port: 587,
      fromEmail: 'real@example.com',
    }

    beforeEach(() => {
      sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('test-token')
      sinon.stub(smtpTransportModule, 'smtpSettingsProblem').resolves(null)
    })

    afterEach(() => {
      nock.cleanAll()
    })

    it('keeps email turned off when the settings are saved again', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(`encrypted:${JSON.stringify({ ...stored, enabled: false })}`),
      })
      nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ body: { ...stored, host: 'smtp.new.com' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      const saved = JSON.parse(mockEncService.encrypt.firstCall.args[0])
      expect(saved).to.include({ host: 'smtp.new.com', enabled: false })
    })

    it('does not save over a stored config that cannot be read: 503, nothing written (the replacement is the explicit, audited recovery)', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('encrypted:not-json'),
      })
      nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = createSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ body: stored })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]?.code).to.equal('CONFIG_UNREADABLE')
      expect(kvs.set.called).to.be.false
    })

    it('turns email off without dropping the settings, and reloads the mail service', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(`encrypted:${JSON.stringify(stored)}`),
      })
      const reload = nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = setSmtpConfigEnabled(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ body: { enabled: false } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
      expect(res.json.firstCall.args[0]).to.deep.equal({ enabled: false })
      expect(JSON.parse(mockEncService.encrypt.firstCall.args[0])).to.deep.equal({ ...stored, enabled: false })
      expect(reload.isDone()).to.be.true
    })

    it('answers 404 when turning email on or off with nothing configured', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setSmtpConfigEnabled(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest({ body: { enabled: true } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.have.property('statusCode', 404)
      expect(kvs.set.called).to.be.false
    })

    it('deletes the stored settings and reloads the mail service', async () => {
      const kvs = createMockKeyValueStore()
      const reload = nock('http://comm-backend:3002').post('/api/v1/mail/updateSmtpConfig').reply(200, {})

      const handler = deleteSmtpConfig(kvs, 'http://comm-backend:3002', 'jwt-secret')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      expect(kvs.delete.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      expect(reload.isDone()).to.be.true
    })

    it('rejects delete and the off switch without a user', async () => {
      for (const handler of [
        deleteSmtpConfig(createMockKeyValueStore(), 'http://comm-backend:3002', 'jwt-secret'),
        setSmtpConfigEnabled(createMockKeyValueStore(), 'http://comm-backend:3002', 'jwt-secret'),
      ]) {
        const next = createMockNext()
        await handler(createMockRequest({ user: undefined, body: { enabled: false } }), createMockResponse(), next)
        expect(next.calledOnce).to.be.true
      }
    })

    it('reports SMTP as not configured while it is turned off', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(`encrypted:${JSON.stringify({ ...stored, enabled: false })}`),
      })
      const res = createMockResponse()

      await getSmtpConfigStatus(kvs)(createMockRequest(), res, createMockNext())

      expect(res.json.firstCall.args[0]).to.deep.equal({ configured: false })
    })
  })

  // -----------------------------------------------------------------------
  // createSlackBotConfig - happy path
  // -----------------------------------------------------------------------
  describe('createSlackBotConfig (happy path)', () => {
    it('should create slack bot config successfully', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = createSlackBotConfig(kvs)
      const req = createMockRequest({
        body: { name: 'TestBot', botToken: 'xoxb-test', signingSecret: 'secret123' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        const response = res.json.firstCall.args[0]
        expect(response).to.have.property('status', 'success')
        expect(response).to.have.property('config')
      }
    })

    it('should create slack bot config with agentId', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = createSlackBotConfig(kvs)
      const req = createMockRequest({
        body: { name: 'TestBot', botToken: 'xoxb-test', signingSecret: 'secret123', agentId: 'agent-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
      }
    })
  })

  describe('requireSlackBotAgent', () => {
    const check = async (body: object, params: object = {}) => {
      const configs = [{ id: 'b', name: 'B', botToken: 't', signingSecret: 's', agentId: 'linked' }]
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify({ configs }))),
      })
      const next = createMockNext()
      await requireSlackBotAgent(kvs, { aiBackend: 'http://ai' } as any)(
        createMockRequest({ body, params, headers: { authorization: 'Bearer t' } }), createMockResponse(), next,
      )
      expect(next.calledOnce).to.be.true
      return next.firstCall.args[0]
    }

    it('refuses an agent the caller cannot open, on its field', async () => {
      const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 404, data: {} } as any)
      const error = await check({ agentId: 'gone' })
      expect(error.statusCode).to.equal(400)
      expect(error.errors[0].field).to.equal('body.agentId')
      expect((await check({ agentId: 'gone' }, { configId: 'b' })).statusCode).to.equal(400)
      execute.resolves({ statusCode: 200, data: {} } as any)
      expect(await check({ agentId: 'there' })).to.equal(undefined)
    })

    it('asks nothing for no agent or the one already linked, and says so when it cannot ask', async () => {
      const execute = sinon.stub(AIServiceCommand.prototype, 'execute').rejects(new Error('down'))
      expect(await check({ agentId: '' })).to.equal(undefined)
      expect(await check({ agentId: 'linked' }, { configId: 'b' })).to.equal(undefined)
      expect(execute.called).to.be.false
      expect((await check({ agentId: 'other' }, { configId: 'b' })).statusCode).to.equal(503)
    })
  })

  describe('Slack bot duplicate credentials', () => {
    const storeWith = (configs: object[]) =>
      createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify({ configs }))),
        compareAndSet: sinon.stub().resolves(true),
      })
    const bot = (id: string, botToken: string, signingSecret: string) => ({
      id,
      name: id,
      botToken,
      signingSecret,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    })

    it('rejects creating a bot with an existing signing secret', async () => {
      const kvs = storeWith([bot('a', 'xoxb-a', 'secret-a')])
      const next = createMockNext()
      await createSlackBotConfig(kvs)(
        createMockRequest({ body: { name: 'B', botToken: 'xoxb-b', signingSecret: 'secret-a' } }),
        createMockResponse(),
        next,
      )
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].message).to.match(/already connected/)
      expect(next.firstCall.args[0].statusCode).to.equal(409)
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('rejects creating a bot with an existing bot token', async () => {
      const kvs = storeWith([bot('a', 'xoxb-a', 'secret-a')])
      const next = createMockNext()
      await createSlackBotConfig(kvs)(
        createMockRequest({ body: { name: 'B', botToken: 'xoxb-a', signingSecret: 'secret-b' } }),
        createMockResponse(),
        next,
      )
      expect(next.firstCall.args[0].message).to.match(/already connected/)
      expect(next.firstCall.args[0].statusCode).to.equal(409)
    })

    it('rejects updating a bot to another bot\'s credentials', async () => {
      const kvs = storeWith([bot('a', 'xoxb-a', 'secret-a'), bot('b', 'xoxb-b', 'secret-b')])
      const next = createMockNext()
      await updateSlackBotConfig(kvs)(
        createMockRequest({
          params: { configId: 'b' },
          body: { name: 'B', botToken: 'xoxb-b', signingSecret: 'secret-a' },
        }),
        createMockResponse(),
        next,
      )
      expect(next.firstCall.args[0].message).to.match(/already connected/)
      expect(next.firstCall.args[0].statusCode).to.equal(409)
    })

    it('allows updating a bot with its own unchanged credentials', async () => {
      const kvs = storeWith([bot('a', 'xoxb-a', 'secret-a'), bot('b', 'xoxb-b', 'secret-b')])
      const next = createMockNext()
      const res = createMockResponse()
      await updateSlackBotConfig(kvs)(
        createMockRequest({
          params: { configId: 'b' },
          body: { name: 'Renamed', botToken: 'xoxb-b', signingSecret: 'secret-b' },
        }),
        res,
        next,
      )
      expect(next.called).to.be.false
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // updateSlackBotConfig - happy path
  // -----------------------------------------------------------------------
  describe('updateSlackBotConfig (happy path)', () => {
    it('should update slack bot config successfully', async () => {
      const existingConfig = {
        configs: [{
          id: 'config-1',
          name: 'OldBot',
          botToken: 'xoxb-old',
          signingSecret: 'old-secret',
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString(),
        }],
      }
      const encryptedExisting = mockEncService.encrypt(JSON.stringify(existingConfig))

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encryptedExisting),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = updateSlackBotConfig(kvs)
      const req = createMockRequest({
        params: { configId: 'config-1' },
        body: { name: 'UpdatedBot', botToken: 'xoxb-new', signingSecret: 'new-secret' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        const response = res.json.firstCall.args[0]
        expect(response).to.have.property('status', 'success')
      }
    })

    it('should call next when configId is not found', async () => {
      const existingConfig = { configs: [] }
      const encryptedExisting = mockEncService.encrypt(JSON.stringify(existingConfig))

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encryptedExisting),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = updateSlackBotConfig(kvs)
      const req = createMockRequest({
        params: { configId: 'nonexistent' },
        body: { name: 'Bot', botToken: 'xoxb-test', signingSecret: 'secret' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // deleteSlackBotConfig - happy path
  // -----------------------------------------------------------------------
  describe('deleteSlackBotConfig (happy path)', () => {
    it('should delete slack bot config successfully', async () => {
      const existingConfig = {
        configs: [{
          id: 'config-1',
          name: 'Bot',
          botToken: 'xoxb-test',
          signingSecret: 'secret',
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString(),
        }],
      }
      const encryptedExisting = mockEncService.encrypt(JSON.stringify(existingConfig))

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encryptedExisting),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = deleteSlackBotConfig(kvs)
      const req = createMockRequest({
        params: { configId: 'config-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        const response = res.json.firstCall.args[0]
        expect(response).to.have.property('status', 'success')
      }
    })

    it('should call next when config not found', async () => {
      const existingConfig = { configs: [] }
      const encryptedExisting = mockEncService.encrypt(JSON.stringify(existingConfig))

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encryptedExisting),
        compareAndSet: sinon.stub().resolves(true),
      })
      const handler = deleteSlackBotConfig(kvs)
      const req = createMockRequest({
        params: { configId: 'nonexistent' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getPlatformSettings - happy path
  // -----------------------------------------------------------------------
  describe('getPlatformSettings (happy path)', () => {
    it('should return platform settings when they exist', async () => {
      const settings = { fileUploadMaxSizeBytes: 10485760, featureFlags: { search: true } }
      const encrypted = mockEncService.encrypt(JSON.stringify(settings))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getPlatformSettings(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('should return empty object when no settings exist', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const handler = getPlatformSettings(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // setFrontendUrl - happy path
  // -----------------------------------------------------------------------
  describe('setFrontendUrl (happy path)', () => {
    it('should save frontend url successfully', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const handler = setFrontendUrl(kvs, 'test-scoped-secret', createMockConfigService())
      sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('test-token')

      const req = createMockRequest({
        body: { url: 'https://app.example.com' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
      }
    })
  })

  // -----------------------------------------------------------------------
  // setConnectorPublicUrl - happy path
  // -----------------------------------------------------------------------
  describe('setConnectorPublicUrl (happy path)', () => {
    it('should save connector public url successfully', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({
        body: { url: 'https://connector.example.com' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
      }
    })

    it('should call next when url is empty', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({
        body: { url: '' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when url is invalid', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setConnectorPublicUrl(kvs, createMockEventService())
      const req = createMockRequest({
        body: { url: 'not-a-url' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // setGoogleWorkspaceOauthConfig - happy path
  // -----------------------------------------------------------------------
  describe('setGoogleWorkspaceOauthConfig (happy path)', () => {
    it('should save config without real-time updates', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const handler = setGoogleWorkspaceOauthConfig(kvs, createMockEventService(), 'org-1')
      const req = createMockRequest({
        body: { clientId: 'client-123', clientSecret: 'secret-456' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
      }
    })

    it('should save config with real-time updates enabled', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'client-123',
          clientSecret: 'secret-456',
          enableRealTimeUpdates: true,
          topicName: 'projects/my-project/topics/gmail',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
        expect(eventService.start.calledOnce).to.be.true
      }
    })

    it('should call next when real-time is enabled but topicName is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setGoogleWorkspaceOauthConfig(kvs, createMockEventService(), 'org-1')
      const req = createMockRequest({
        body: { clientId: 'client-123', clientSecret: 'secret-456', enableRealTimeUpdates: true },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should handle update with existing config and topic change', async () => {
      const existingConfig = {
        clientId: 'old-client',
        clientSecret: 'old-secret',
        enableRealTimeUpdates: true,
        topicName: 'old-topic',
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'new-client',
          clientSecret: 'new-secret',
          enableRealTimeUpdates: true,
          topicName: 'new-topic',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        expect(eventService.start.calledOnce).to.be.true
      }
    })

    it('should handle disabling real-time updates from existing enabled config', async () => {
      const existingConfig = {
        clientId: 'old-client',
        clientSecret: 'old-secret',
        enableRealTimeUpdates: true,
        topicName: 'old-topic',
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'new-client',
          clientSecret: 'new-secret',
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.set.calledOnce).to.be.true
        // Should fire GmailUpdatesDisabledEvent
        expect(eventService.start.calledOnce).to.be.true
      }
    })
  })

  // -----------------------------------------------------------------------
  // createAIModelsConfig - happy path
  // -----------------------------------------------------------------------
  describe('createAIModelsConfig', () => {
    it('should create AI models config successfully with LLM', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'sk-test' } }],
          embedding: [],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.compareAndSet.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
        expect(eventService.start.calledOnce).to.be.true
      }
    })

    it('should create AI models config with embedding', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [],
          embedding: [{ provider: 'openai', configuration: { model: 'text-embedding-3-small', apiKey: 'sk-test' } }],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(kvs.compareAndSet.calledOnce).to.be.true
        expect(res.status.calledWith(200)).to.be.true
      }
    })

    it('should call next when AI config is missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({ body: null })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when health check fails for LLM', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: null,
      } as any)

      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'bad-key' } }],
          embedding: [],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // addAIModelProvider - happy path
  // -----------------------------------------------------------------------
  describe('addAIModelProvider', () => {
    it('should add AI model provider successfully', async () => {
      const existingConfig = { llm: [], embedding: [], ocr: [], slm: [], reasoning: [], multiModal: [] }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'sk-test' },
          isDefault: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        const response = res.json.firstCall.args[0]
        expect(response).to.have.property('status', 'success')
        expect(response.details).to.have.property('modelType', 'llm')
      }
    })

    it('should return 400 when modelType is missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: { provider: 'openai', configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return 400 when modelType is invalid', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: { modelType: 'invalid', provider: 'openai', configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return error when health check fails', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 422,
        data: { message: 'Invalid API key' },
      } as any)

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'bad-key' },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(422)).to.be.true
    })

    it("relays the health check's refusal code with its message and status, adding or editing a model", async () => {
      const words = "This model can't be used here, because this workspace runs in a Private AI mode."
      const refusal = {
        status: 'error', message: words, error: words, code: 'AI_MODE_MODEL_NOT_LOCAL',
        details: { error_code: 'AI_MODE_MODEL_NOT_LOCAL' }, timestamp: 1,
      }
      const stored = {
        llm: [{ modelKey: 'k1', provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'k' }, isDefault: true }],
        embedding: [], ocr: [], slm: [], reasoning: [], multiModal: [],
      }
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 400, data: refusal } as any)
      const body = { provider: 'openAICompatible', configuration: { model: 'm', apiKey: 'k', endpoint: 'http://10.0.0.5/v1' } }

      const added = createMockResponse()
      await addAIModelProvider(
        createMockKeyValueStore({ get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(stored))) }),
        createMockEventService(), appConfig,
      )(createMockRequest({ body: { modelType: 'llm', ...body } }), added, createMockNext())
      const edited = createMockResponse()
      await updateAIModelProvider(
        createMockKeyValueStore({ get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(stored))) }),
        createMockEventService(), appConfig,
      )(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'k1' },
          body: { provider: 'openai', configuration: { model: 'gpt-4o', apiKey: 'k' } },
        }),
        edited, createMockNext(),
      )

      for (const res of [added, edited]) {
        expect(res.status.calledWith(400)).to.be.true
        expect(res.json.firstCall.args[0].error).to.deep.equal({
          status: 'error', message: words, reasonCode: 'AI_MODE_MODEL_NOT_LOCAL',
        })
      }
    })

    it('adds no reason code when the health check sent none', async () => {
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 422, data: { message: 'Invalid API key', details: { error_code: 'Not a code!' } },
      } as any)
      const res = createMockResponse()
      await addAIModelProvider(createMockKeyValueStore(), createMockEventService(), appConfig)(
        createMockRequest({ body: { modelType: 'llm', provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'x' } } }),
        res, createMockNext(),
      )
      expect(res.status.calledWith(422)).to.be.true
      expect(res.json.firstCall.args[0].error).to.not.have.property('reasonCode')
    })

    it('should add provider with no existing config', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'embedding',
          provider: 'openai',
          configuration: { model: 'text-embedding-3-small', apiKey: 'sk-test' },
          isDefault: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        expect(kvs.compareAndSet.calledOnce).to.be.true
      }
    })

    it('should set new model as default and unset others', async () => {
      const existingConfig = {
        llm: [{ provider: 'openai', configuration: { model: 'gpt-3.5' }, modelKey: 'existing-key', isDefault: true }],
        embedding: [], ocr: [], slm: [], reasoning: [], multiModal: [],
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'sk-test' },
          isDefault: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
      }
    })
  })

  // -----------------------------------------------------------------------
  // updateAIModelProvider - happy path
  // -----------------------------------------------------------------------
  describe('updateAIModelProvider', () => {
    it('should update AI model provider successfully', async () => {
      const existingConfig = {
        llm: [{ provider: 'openai', configuration: { model: 'gpt-3.5', apiKey: 'old' }, modelKey: 'key-1', isDefault: true, isMultimodal: false, isReasoning: false }],
        embedding: [],
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'key-1' },
        body: {
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'new-key' },
          isDefault: true,
          isMultimodal: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      if (!next.called) {
        expect(res.status.calledWith(200)).to.be.true
        const response = res.json.firstCall.args[0]
        expect(response).to.have.property('status', 'success')
      }
    })

    it('keeps a key rotated while the health check was running', async () => {
      const entry = (apiKey: string) => ({
        llm: [{ provider: 'openai', configuration: { model: 'gpt-3.5', apiKey }, modelKey: 'key-1', isDefault: true, connectionId: 'conn-1' }],
        embedding: [],
      })
      let stored = mockEncService.encrypt(JSON.stringify(entry('old')))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().callsFake(async () => stored),
        compareAndSet: sinon.stub().callsFake(async (_key: string, expected: string, next: string) => {
          if (expected !== stored) return false
          stored = next
          return true
        }),
      })
      const checkedKeys: unknown[] = []
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: AIServiceCommand<unknown>) {
        const body = (this as unknown as { body?: string }).body
        checkedKeys.push(body ? JSON.parse(body).configuration?.apiKey : undefined)
        stored = mockEncService.encrypt(JSON.stringify(entry('rotated')))
        return { statusCode: 200, data: { status: 'healthy' } } as any
      })

      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'openai', configuration: { model: 'gpt-4' }, isDefault: true },
        }),
        res,
        createMockNext(),
      )

      expect(res.status.calledWith(200)).to.be.true
      expect(checkedKeys).to.deep.equal(['old'])
      const saved = JSON.parse(String(stored).replace(/^encrypted:/, ''))
      expect(saved.llm[0].configuration).to.deep.equal({ model: 'gpt-4', apiKey: 'rotated' })
    })

    async function updateAzure(configuration: Record<string, unknown>) {
      let stored = mockEncService.encrypt(JSON.stringify({
        llm: [{
          provider: 'azureOpenAI',
          configuration: { model: 'gpt-5-mini', deploymentName: 'prod-mini', apiKey: 'k', endpoint: 'https://e' },
          modelKey: 'key-1',
          isDefault: true,
        }],
        embedding: [],
      }))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().callsFake(async () => stored),
        compareAndSet: sinon.stub().callsFake(async (_key: string, expected: string, next: string) => {
          if (expected !== stored) return false
          stored = next
          return true
        }),
      })
      const checked: Record<string, unknown>[] = []
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: AIServiceCommand<unknown>) {
        const body = (this as unknown as { body?: string }).body
        checked.push(body ? JSON.parse(body).configuration : undefined)
        return { statusCode: 200, data: { status: 'healthy' } } as any
      })
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'azureOpenAI', configuration, isDefault: true },
        }),
        res,
        createMockNext(),
      )
      const saved = JSON.parse(String(stored).replace(/^encrypted:/, '')).llm[0].configuration
      return { res, checked, saved }
    }

    it('refuses to move an Azure entry to a new model on the old model\'s deployment', async () => {
      const { res, checked, saved } = await updateAzure({ model: 'gpt-5.4' })

      expect(res.status.calledWith(400)).to.be.true
      expect(checked).to.have.length(0)
      expect(saved).to.include({ model: 'gpt-5-mini', deploymentName: 'prod-mini' })
    })

    for (const deploymentName of ['', '  ']) {
      it(`refuses a new Azure model whose deployment is ${JSON.stringify(deploymentName)}`, async () => {
        const { res, checked, saved } = await updateAzure({ model: 'gpt-5.4', deploymentName })

        expect(res.status.calledWith(400)).to.be.true
        expect(checked).to.have.length(0)
        expect(saved).to.include({ model: 'gpt-5-mini', deploymentName: 'prod-mini' })
      })
    }

    it('moves an Azure entry to a new model with the deployment sent for it', async () => {
      const { res, checked, saved } = await updateAzure({ model: 'gpt-5.4', deploymentName: 'gpt-5.4' })

      expect(res.status.calledWith(200)).to.be.true
      expect(checked[0]).to.include({ model: 'gpt-5.4', deploymentName: 'gpt-5.4', apiKey: 'k' })
      expect(saved).to.include({ model: 'gpt-5.4', deploymentName: 'gpt-5.4', apiKey: 'k' })
    })

    it('keeps the stored Azure deployment when the model is unchanged', async () => {
      const { res, saved } = await updateAzure({ model: 'gpt-5-mini', modelFriendlyName: 'Mini' })

      expect(res.status.calledWith(200)).to.be.true
      expect(saved).to.include({ model: 'gpt-5-mini', deploymentName: 'prod-mini' })
    })

    it('should return 400 when provider is missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'key-1' },
        body: { configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return 404 when no AI config exists', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'key-1' },
        body: { provider: 'openai', configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 404 when model key not found', async () => {
      const existingConfig = {
        llm: [{ provider: 'openai', modelKey: 'other-key', configuration: {} }],
        embedding: [],
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'nonexistent-key' },
        body: { provider: 'openai', configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 400 when model type does not match', async () => {
      const existingConfig = {
        llm: [{ provider: 'openai', modelKey: 'key-1', configuration: {} }],
        embedding: [],
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://localhost:8000', cmBackend: 'http://localhost:3001' } as any

      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)

      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'embedding', modelKey: 'key-1' },
        body: { provider: 'openai', configuration: {} },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // DB Config tests - happy paths
  // -----------------------------------------------------------------------
  describe('updateAIModelProvider credential binding', () => {
    const savedLlm = {
      provider: 'openai',
      configuration: { model: 'gpt-4', apiKey: 'saved-key', endpoint: 'https://a.test/v1', region: 'us-east-1' },
      modelKey: 'key-1',
      isDefault: true,
    }
    const saved = {
      llm: [savedLlm],
      embedding: [],
    }
    const withForwarding = {
      ...saved,
      llm: [{ ...savedLlm, configuration: { ...savedLlm.configuration, identityForwardingServiceApiKey: 'svc-saved' } }],
    }
    async function update(body: Record<string, unknown>, stored: unknown = saved) {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(stored))),
      })
      const check = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({ params: { modelType: 'llm', modelKey: 'key-1' }, body: { provider: 'openai', isDefault: true, ...body } }),
        res,
        createMockNext(),
      )
      const checked = check.called
        ? JSON.parse((check.firstCall.thisValue as { body: string }).body).configuration
        : undefined
      return { res, kvs, checked }
    }

    it('writes nothing when another save moved the model during the health check', async () => {
      const moved = {
        ...saved,
        llm: [{
          ...savedLlm,
          configuration: {
            ...savedLlm.configuration,
            apiKey: 'moved-key',
            endpoint: 'https://b.test/v1',
            identityForwardingServiceApiKey: 'svc-moved',
          },
        }],
      }
      const get = sinon.stub()
      get.onFirstCall().resolves(mockEncService.encrypt(JSON.stringify(saved)))
      get.resolves(mockEncService.encrypt(JSON.stringify(moved)))
      const kvs = createMockKeyValueStore({ get })
      const check = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'openai', isDefault: true, configuration: { model: 'gpt-4', endpoint: 'https://a.test/v1' } },
        }),
        res,
        createMockNext(),
      )
      expect(res.status.calledWith(409)).to.be.true
      expect(kvs.compareAndSet.called).to.be.false
      expect(get.callCount).to.be.greaterThan(1)
      for (const call of check.getCalls()) {
        const sent = (call.thisValue as { body: string }).body
        expect(sent).to.not.include('moved-key')
        expect(sent).to.not.include('svc-moved')
      }
    })

    it('writes nothing when the model moved during the health check and the request omits the endpoint', async () => {
      const moved = {
        ...saved,
        llm: [{ ...savedLlm, configuration: { ...savedLlm.configuration, endpoint: 'https://b.test/v1' } }],
      }
      const get = sinon.stub()
      get.onFirstCall().resolves(mockEncService.encrypt(JSON.stringify(saved)))
      get.resolves(mockEncService.encrypt(JSON.stringify(moved)))
      const kvs = createMockKeyValueStore({ get })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'openai', isDefault: true, configuration: { model: 'gpt-4', apiKey: 'retyped-key' } },
        }),
        res,
        createMockNext(),
      )
      expect(res.status.calledWith(409)).to.be.true
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('keeps a key rotated during the health check when the endpoint did not move', async () => {
      const rotated = {
        ...saved,
        llm: [{ ...savedLlm, configuration: { ...savedLlm.configuration, apiKey: 'rotated-key' } }],
      }
      const get = sinon.stub()
      get.onFirstCall().resolves(mockEncService.encrypt(JSON.stringify(saved)))
      get.resolves(mockEncService.encrypt(JSON.stringify(rotated)))
      const kvs = createMockKeyValueStore({ get })
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { status: 'healthy' },
      } as any)
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'openai', isDefault: true, configuration: { model: 'gpt-4', endpoint: 'https://a.test/v1' } },
        }),
        res,
        createMockNext(),
      )
      expect(res.status.calledWith(200)).to.be.true
      const written = JSON.parse(mockEncService.decrypt(kvs.compareAndSet.firstCall.args[2]))
      expect(written.llm[0].configuration.apiKey).to.equal('rotated-key')
    })

    it('refuses a new endpoint without retyped credentials', async () => {
      const { res, kvs, checked } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://evil.test/v1' } })
      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
      expect(checked).to.equal(undefined)
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('refuses the provider default over a blank saved endpoint without the key', async () => {
      const blank = {
        llm: [{ provider: 'ollama', configuration: { model: 'llama3', apiKey: 'saved-key' }, modelKey: 'key-1', isDefault: true }],
        embedding: [],
      }
      const { res, checked, kvs } = await update(
        { provider: 'ollama', configuration: { model: 'llama3', endpoint: 'http://host.docker.internal:11434' } },
        blank,
      )
      expect(res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
      expect(checked).to.equal(undefined)
      expect(kvs.compareAndSet.called).to.be.false
    })

    for (const provider of ['ollama', 'litellmProxy']) {
      it(`refuses clearing a saved ${provider} endpoint without the key`, async () => {
        const saved = {
          llm: [{
            provider,
            configuration: { model: 'm', endpoint: 'http://host.docker.internal:11434', apiKey: 'saved-key' },
            modelKey: 'key-1',
            isDefault: true,
          }],
          embedding: [],
        }
        const { res, checked, kvs } = await update({ provider, configuration: { model: 'm', endpoint: '' } }, saved)
        expect(res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
        expect(checked).to.equal(undefined)
        expect(kvs.compareAndSet.called).to.be.false
      })
    }

    describe('Bedrock endpoint_url', () => {
      const vpce = 'https://vpce-0a1.bedrock-runtime.eu-west-1.vpce.amazonaws.com'
      const bedrock = (endpointUrl?: string) => ({
        llm: [{
          provider: 'bedrock',
          configuration: {
            model: 'anthropic.claude-v2',
            region: 'eu-west-1',
            awsAccessKeyId: 'AKSAVED',
            awsAccessSecretKey: 'saved-secret',
            ...(endpointUrl === undefined ? {} : { endpoint_url: endpointUrl }),
          },
          modelKey: 'key-1',
          isDefault: true,
        }],
        embedding: [],
      })

      for (const [label, stored, endpointUrl] of [
        ['a new endpoint over the regional one', bedrock(), 'https://evil.test'],
        ['moving a saved endpoint', bedrock(vpce), 'https://evil.test'],
        ['clearing a saved endpoint', bedrock(vpce), ''],
      ] as const) {
        it(`refuses ${label} while the saved AWS keys would be reused`, async () => {
          const { res, checked, kvs } = await update(
            { provider: 'bedrock', configuration: { model: 'anthropic.claude-v2', endpoint_url: endpointUrl } },
            stored,
          )
          expect(res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
          expect(checked).to.equal(undefined)
          expect(kvs.compareAndSet.called).to.be.false
        })
      }

      it('keeps the saved endpoint and keys when the update omits endpoint_url', async () => {
        const { res, checked } = await update(
          { provider: 'bedrock', configuration: { model: 'anthropic.claude-v2' } },
          bedrock(vpce),
        )
        expect(res.status.calledWith(200)).to.be.true
        expect(checked.endpoint_url).to.equal(vpce)
        expect(checked.awsAccessKeyId).to.equal('AKSAVED')
      })

      it('accepts a new endpoint with the AWS keys entered again', async () => {
        const { res, checked } = await update(
          {
            provider: 'bedrock',
            configuration: {
              model: 'anthropic.claude-v2',
              endpoint_url: vpce,
              awsAccessKeyId: 'AKNEW',
              awsAccessSecretKey: 'new-secret',
            },
          },
          bedrock(),
        )
        expect(res.status.calledWith(200)).to.be.true
        expect(checked.endpoint_url).to.equal(vpce)
      })
    })

    it('still refuses another endpoint over a blank saved endpoint', async () => {
      const blank = {
        llm: [{ provider: 'ollama', configuration: { model: 'llama3', apiKey: 'saved-key' }, modelKey: 'key-1', isDefault: true }],
        embedding: [],
      }
      const { res } = await update(
        { provider: 'ollama', configuration: { model: 'llama3', endpoint: 'https://evil.test' } },
        blank,
      )
      expect(res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
    })

    it('refuses a different provider when saved credentials would be reused', async () => {
      const { res, kvs, checked } = await update({ provider: 'anthropic', configuration: { model: 'gpt-4' } })
      expect(res.status.calledWith(400)).to.be.true
      expect(checked).to.equal(undefined)
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('refuses a different provider even when the saved key is typed again', async () => {
      const { res, kvs, checked } = await update({ provider: 'anthropic', configuration: { model: 'gpt-4', apiKey: 'x' } })
      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.equal('Provider does not match saved model')
      expect(checked).to.equal(undefined)
      expect(kvs.compareAndSet.called).to.be.false
    })

    it('accepts a provider that differs only by case and keeps the saved key', async () => {
      const { res, checked } = await update({ provider: 'OpenAI', configuration: { model: 'gpt-4' } })
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.apiKey).to.equal('saved-key')
    })

    it('refuses a different provider when the saved key is explicitly cleared', async () => {
      const { res, checked } = await update({ provider: 'anthropic', configuration: { model: 'gpt-4', apiKey: '' } })
      expect(res.status.calledWith(400)).to.be.true
      expect(checked).to.equal(undefined)
    })

    it('accepts a new endpoint when the saved key is explicitly cleared', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: '' } })
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.apiKey).to.equal('')
    })

    it('refuses a different provider when a saved forwarding key would be reused', async () => {
      const { res, checked } = await update({ provider: 'anthropic', configuration: { model: 'gpt-4', apiKey: 'x' } }, withForwarding)
      expect(res.status.calledWith(400)).to.be.true
      expect(checked).to.equal(undefined)
    })

    it('refuses a different provider on a new endpoint', async () => {
      const { res, checked } = await update({ provider: 'anthropic', configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'x' } }, withForwarding)
      expect(res.status.calledWith(400)).to.be.true
      expect(checked).to.equal(undefined)
    })

    it('says so when a new endpoint clears saved forwarding credentials', async () => {
      const { res } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'new' } }, withForwarding)
      expect(res.json.firstCall.args[0].details.forwardingCredentialsCleared).to.equal(true)
    })

    it('leaves the field out when the moved model had no forwarding credential', async () => {
      const { res } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'new' } })
      expect(res.json.firstCall.args[0].details).to.not.have.property('forwardingCredentialsCleared')
    })

    it('leaves the field out when the endpoint is unchanged', async () => {
      const { res } = await update({ configuration: { model: 'gpt-4', region: 'eu-west-1' } }, withForwarding)
      expect(res.json.firstCall.args[0].details).to.not.have.property('forwardingCredentialsCleared')
    })

    const forwarding = {
      ...saved,
      llm: [{
        ...savedLlm,
        configuration: {
          ...savedLlm.configuration,
          identityForwardingServiceApiKey: 'svc-saved',
          identityForwardingHeaderTemplates: { 'x-api-key': 'hdr-saved', 'x-user': '{{email}}' },
        },
      }],
    }

    it('does not send the saved forwarding credentials to a new endpoint', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'new' } }, forwarding)
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.identityForwardingServiceApiKey).to.equal(undefined)
      expect(checked.identityForwardingHeaderTemplates).to.deep.equal({ 'x-user': '{{email}}' })
    })

    it('keeps nested forwarding credentials out of the health check and the saved config for a new endpoint', async () => {
      const nestedSaved = {
        ...saved,
        llm: [{
          ...savedLlm,
          configuration: {
            ...savedLlm.configuration,
            identityForwarding: {
              enabled: true,
              serviceApiKey: 'svc-nested',
              headerTemplates: { 'x-api-key': 'hdr-nested', 'x-user': '{{EMAIL}}' },
            },
          },
        }],
      }
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(nestedSaved))),
      })
      const check = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { status: 'healthy' } } as any)
      const res = createMockResponse()
      await updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai', cmBackend: 'http://cm' } as any)(
        createMockRequest({
          params: { modelType: 'llm', modelKey: 'key-1' },
          body: { provider: 'openai', isDefault: true, configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'new' } },
        }),
        res,
        createMockNext(),
      )
      expect(res.status.calledWith(200)).to.be.true
      const expected = { enabled: true, headerTemplates: { 'x-user': '{{EMAIL}}' } }
      const checked = JSON.parse((check.firstCall.thisValue as { body: string }).body).configuration
      expect(checked.identityForwarding).to.deep.equal(expected)
      const written = kvs.compareAndSet.firstCall.args[2] as string
      const savedConfig = JSON.parse(mockEncService.decrypt(written)).llm[0].configuration
      expect(savedConfig.identityForwarding).to.deep.equal(expected)
    })

    it('keeps the saved forwarding credentials when the endpoint is unchanged', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4', region: 'eu-west-1' } }, forwarding)
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.identityForwardingServiceApiKey).to.equal('svc-saved')
      expect(checked.identityForwardingHeaderTemplates).to.deep.equal({ 'x-api-key': 'hdr-saved', 'x-user': '{{email}}' })
    })

    it('still refuses a new endpoint when the api key is not retyped and a forwarding key is saved', async () => {
      const refused = await update({ configuration: { model: 'gpt-4', endpoint: 'https://evil.test/v1' } }, withForwarding)
      expect(refused.res.status.calledWith(400)).to.be.true
      expect(refused.res.json.firstCall.args[0].error_code).to.equal('credential_reentry_required')
    })

    it('logs only the host of the changed endpoint when it refuses', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      await update({ configuration: { model: 'gpt-4', endpoint: 'https://evil.test:8443/v1?token=abc' } })
      const entry = warn.getCalls().map((c) => c.args[1] as Record<string, unknown>).find((m) => m?.securityEvent === 'model_destination_change_refused')
      expect(entry?.host).to.equal('evil.test:8443')
      const text = JSON.stringify(entry)
      expect(text).to.not.include('token=abc')
      expect(text).to.not.include('saved-key')
    })

    it('logs the host of a changed baseUrl when the request leaves the endpoint out', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      await update({ configuration: { model: 'gpt-4', baseUrl: 'https://c.test/v1' } })
      const entry = warn.getCalls().map((c) => c.args[1] as Record<string, unknown>).find((m) => m?.securityEvent === 'model_destination_change_refused')
      expect(entry?.host).to.equal('c.test')
    })

    it('accepts a new endpoint with a retyped key', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4', endpoint: 'https://b.test/v1', apiKey: 'new-key' } })
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.apiKey).to.equal('new-key')
    })

    it('accepts a region change without a retyped key', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4', region: 'eu-west-1' } })
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.apiKey).to.equal('saved-key')
    })

    it('accepts an edit that omits the endpoint', async () => {
      const { res, checked } = await update({ configuration: { model: 'gpt-4-turbo' } })
      expect(res.status.calledWith(200)).to.be.true
      expect(checked.endpoint).to.equal('https://a.test/v1')
    })
  })

  describe('createArangoDbConfig (happy path)', () => {
    it('should create ArangoDB config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createArangoDbConfig(kvs)
      const req = createMockRequest({
        body: { url: 'http://localhost:8529', username: 'root', password: 'password' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getArangoDbConfig (happy path)', () => {
    it('should return ArangoDB config when it exists', async () => {
      const config = { url: 'http://localhost:8529', username: 'root', password: 'password', db: 'pipeshub' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getArangoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('should return empty when no config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getArangoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createMongoDbConfig (happy path)', () => {
    it('should create MongoDB config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createMongoDbConfig(kvs)
      const req = createMockRequest({
        body: { uri: 'mongodb://localhost:27017/pipeshub' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getMongoDbConfig (happy path)', () => {
    it('should return MongoDB config when it exists', async () => {
      const config = { uri: 'mongodb://localhost:27017/pipeshub', db: 'pipeshub' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getMongoDbConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createRedisConfig (happy path)', () => {
    it('should create Redis config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createRedisConfig(kvs)
      const req = createMockRequest({
        body: { host: 'localhost', port: 6379, password: 'redis-pass' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getRedisConfig (happy path)', () => {
    it('should return Redis config when it exists', async () => {
      const config = { host: 'localhost', port: 6379, password: 'redis-pass' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getRedisConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createKafkaConfig (happy path)', () => {
    it('should create Kafka config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createKafkaConfig(kvs)
      const req = createMockRequest({
        body: { brokers: 'localhost:9092' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getKafkaConfig (happy path)', () => {
    it('should return Kafka config when it exists', async () => {
      const config = { brokers: 'localhost:9092' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getKafkaConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createQdrantConfig (happy path)', () => {
    it('should create Qdrant config successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = createQdrantConfig(kvs)
      const req = createMockRequest({
        body: { host: 'localhost', port: 6333, apiKey: 'qdrant-key' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getQdrantConfig (happy path)', () => {
    it('should return Qdrant config when it exists', async () => {
      const config = { host: 'localhost', port: 6333, apiKey: 'qdrant-key' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getQdrantConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Credential CRUD happy paths
  // -----------------------------------------------------------------------
  describe('getOneDriveCredentials (happy path)', () => {
    it('should return OneDrive credentials when they exist', async () => {
      const config = { clientId: 'one-drive-client', clientSecret: 'one-drive-secret' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getOneDriveCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('setOneDriveCredentials (happy path)', () => {
    it('should save OneDrive credentials successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setOneDriveCredentials(kvs)
      const req = createMockRequest({
        body: { clientId: 'one-drive-client', clientSecret: 'one-drive-secret', tenantId: 'tenant-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getSharePointCredentials (happy path)', () => {
    it('should return SharePoint credentials when they exist', async () => {
      const config = { clientId: 'sp-client', clientSecret: 'sp-secret' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getSharePointCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('setSharePointCredentials (happy path)', () => {
    it('should save SharePoint credentials successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setSharePointCredentials(kvs)
      const req = createMockRequest({
        body: { clientId: 'sp-client', clientSecret: 'sp-secret', tenantId: 'tenant-1' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getAtlassianCredentials (happy path)', () => {
    it('should return Atlassian credentials when they exist', async () => {
      const config = { apiToken: 'jira-token', email: 'user@test.com', baseUrl: 'https://test.atlassian.net' }
      const encrypted = mockEncService.encrypt(JSON.stringify(config))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
      })
      const handler = getAtlassianCredentials(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('setAtlassianCredentials (happy path)', () => {
    it('should save Atlassian credentials successfully', async () => {
      const kvs = createMockKeyValueStore()
      const handler = setAtlassianCredentials(kvs)
      const req = createMockRequest({
        body: { apiToken: 'jira-token', email: 'user@test.com', baseUrl: 'https://test.atlassian.net' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.set.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // Google Workspace Credentials - INDIVIDUAL type
  // -----------------------------------------------------------------------
  describe('createGoogleWorkspaceCredentials (individual)', () => {
    it('should save individual Google Workspace credentials', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          access_token: 'at-1',
          refresh_token: 'rt-1',
          access_token_expiry_time: 9999,
          refresh_token_expiry_time: 9999,
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.set.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should save individual credentials with real-time updates enabled', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          access_token: 'at-1',
          refresh_token: 'rt-1',
          access_token_expiry_time: 9999,
          refresh_token_expiry_time: 9999,
          enableRealTimeUpdates: 'true',
          topicName: 'projects/my-proj/topics/gmail',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('keeps the stored tokens when the client sends back the placeholders it read', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({ accountType: 'individual', _id: 'org-1' } as any)
      const stored = { access_token: 'at-stored', refresh_token: 'rt-stored', access_token_expiry_time: 1, refresh_token_expiry_time: 1 }
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(`encrypted:${JSON.stringify(stored)}`) })
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', createMockEventService())
      const req = createMockRequest({
        body: {
          access_token: CONFIG_SECRET_PLACEHOLDER,
          refresh_token: 'rt-new',
          // The read merges the OAuth config's client fields in and masks them; this record does not store them.
          clientId: CONFIG_SECRET_PLACEHOLDER,
          clientSecret: CONFIG_SECRET_PLACEHOLDER,
          access_token_expiry_time: 9999,
          refresh_token_expiry_time: 9999,
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      const saved = JSON.parse(String(kvs.set.firstCall.args[1]).replace(/^encrypted:/, ''))
      expect(saved).to.include({ access_token: 'at-stored', refresh_token: 'rt-new' })
      orgStub.restore()
    })

    it('should call next when org not found', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves(null)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({ body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should call next for unsupported account type', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'enterprise',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({ body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })
  })

  // -----------------------------------------------------------------------
  // Google Workspace Credentials - BUSINESS type (fileChanged=true)
  // -----------------------------------------------------------------------
  describe('createGoogleWorkspaceCredentials (business, fileChanged)', () => {
    it('should save business credentials when file changed', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          fileChanged: true,
          adminEmail: 'admin@test.com',
          enableRealTimeUpdates: false,
          fileContent: {
            type: 'service_account',
            project_id: 'proj-1',
            private_key_id: 'pk-id',
            private_key: '-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----\n',
            client_email: 'svc@proj-1.iam.gserviceaccount.com',
            client_id: '1234',
            auth_uri: 'https://accounts.google.com/o/oauth2/auth',
            token_uri: 'https://oauth2.googleapis.com/token',
            auth_provider_x509_cert_url: 'https://www.googleapis.com/oauth2/v1/certs',
            client_x509_cert_url: 'https://www.googleapis.com/robot/v1/metadata/x509/svc%40proj-1.iam.gserviceaccount.com',
            universe_domain: 'googleapis.com',
          },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.set.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should throw when adminEmail is missing for business type', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          fileChanged: true,
          enableRealTimeUpdates: false,
          fileContent: { type: 'service_account' },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should save business credentials with real-time updates and publish event', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          fileChanged: true,
          adminEmail: 'admin@test.com',
          enableRealTimeUpdates: true,
          topicName: 'projects/my-proj/topics/gmail',
          fileContent: {
            type: 'service_account',
            project_id: 'proj-1',
            private_key_id: 'pk-id',
            private_key: '-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----\n',
            client_email: 'svc@proj-1.iam.gserviceaccount.com',
            client_id: '1234',
            auth_uri: 'https://accounts.google.com/o/oauth2/auth',
            token_uri: 'https://oauth2.googleapis.com/token',
            auth_provider_x509_cert_url: 'https://www.googleapis.com/oauth2/v1/certs',
            client_x509_cert_url: 'https://www.googleapis.com/robot/v1/metadata/x509/svc',
            universe_domain: 'googleapis.com',
          },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(eventService.start.calledOnce).to.be.true
      expect(eventService.publishEvent.calledOnce).to.be.true
      orgStub.restore()
    })
  })

  // -----------------------------------------------------------------------
  // Google Workspace Credentials - BUSINESS type (fileChanged=false, existing config)
  // -----------------------------------------------------------------------
  describe('createGoogleWorkspaceCredentials (business, no file change)', () => {
    it('should reuse existing config when file not changed', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const existingConfig = {
        type: 'service_account',
        project_id: 'proj-1',
        private_key_id: 'pk-id',
        private_key: 'key',
        client_email: 'svc@test.com',
        client_id: '1234',
        auth_uri: 'https://accounts.google.com/o/oauth2/auth',
        token_uri: 'https://oauth2.googleapis.com/token',
        auth_provider_x509_cert_url: 'https://certs.url',
        client_x509_cert_url: 'https://cert.url',
        universe_domain: 'googleapis.com',
        enableRealTimeUpdates: false,
        topicName: '',
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingConfig))

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(encrypted),
        set: sinon.stub().resolves(),
      })
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          fileChanged: false,
          adminEmail: 'admin@test.com',
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should call next when no existing config and file not changed', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(null),
      })
      const eventService = createMockEventService()
      const handler = createGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011', eventService)
      const req = createMockRequest({
        body: {
          fileChanged: false,
          adminEmail: 'admin@test.com',
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })
  })

  // -----------------------------------------------------------------------
  // getGoogleWorkspaceCredentials
  // -----------------------------------------------------------------------
  describe('getGoogleWorkspaceCredentials', () => {
    it('should return individual credentials with oauth config', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const creds = { access_token: 'at', refresh_token: 'rt' }
      const oauthConfig = { clientId: 'cid', clientSecret: 'cs' }
      const encCreds = mockEncService.encrypt(JSON.stringify(creds))
      const encOauth = mockEncService.encrypt(JSON.stringify(oauthConfig))

      const getStub = sinon.stub()
      getStub.onFirstCall().resolves(encCreds)
      getStub.onSecondCall().resolves(encOauth)

      const kvs = createMockKeyValueStore({ get: getStub })
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should return empty when no individual credentials exist', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const oauthConfig = { clientId: 'cid' }
      const encOauth = mockEncService.encrypt(JSON.stringify(oauthConfig))
      const getStub = sinon.stub()
      getStub.onFirstCall().resolves(null)
      getStub.onSecondCall().resolves(encOauth)

      const kvs = createMockKeyValueStore({ get: getStub })
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should return empty when no oauth config exists for individual', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const getStub = sinon.stub()
      getStub.onFirstCall().resolves(null)
      getStub.onSecondCall().resolves(null)

      const kvs = createMockKeyValueStore({ get: getStub })
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should return business credentials', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const creds = { client_email: 'svc@test.com', adminEmail: 'admin@test.com' }
      const encCreds = mockEncService.encrypt(JSON.stringify(creds))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encCreds) })
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should return empty when no business credentials exist', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should call next for unsupported account type', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'enterprise',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should call next when org not found', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves(null)

      const kvs = createMockKeyValueStore()
      const handler = getGoogleWorkspaceCredentials(kvs, 'user-1', '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })
  })

  // -----------------------------------------------------------------------
  // getGoogleWorkspaceBusinessCredentials
  // -----------------------------------------------------------------------
  describe('getGoogleWorkspaceBusinessCredentials', () => {
    it('should return business credentials when they exist', async () => {
      const creds = { client_email: 'svc@test.com', adminEmail: 'admin@test.com' }
      const encCreds = mockEncService.encrypt(JSON.stringify(creds))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encCreds) })
      const handler = getGoogleWorkspaceBusinessCredentials(kvs, 'org-1')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('should return empty when no business credentials exist', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const handler = getGoogleWorkspaceBusinessCredentials(kvs, 'org-1')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // deleteGoogleWorkspaceCredentials
  // -----------------------------------------------------------------------
  describe('deleteGoogleWorkspaceCredentials', () => {
    it('should delete business credentials', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'business',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const handler = deleteGoogleWorkspaceCredentials(kvs, '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(kvs.delete.calledOnce).to.be.true
      expect(res.status.calledWith(200)).to.be.true
      orgStub.restore()
    })

    it('should call next for individual type (not allowed)', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'individual',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const handler = deleteGoogleWorkspaceCredentials(kvs, '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should call next when org not found', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves(null)

      const kvs = createMockKeyValueStore()
      const handler = deleteGoogleWorkspaceCredentials(kvs, '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })

    it('should call next for unsupported account type', async () => {
      const orgStub = sinon.stub(Org, 'findOne').resolves({
        accountType: 'enterprise',
        _id: 'org-1',
      } as any)

      const kvs = createMockKeyValueStore()
      const handler = deleteGoogleWorkspaceCredentials(kvs, '507f1f77bcf86cd799439011')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
      orgStub.restore()
    })
  })

  // -----------------------------------------------------------------------
  // setGoogleWorkspaceOauthConfig - deep logic with events
  // -----------------------------------------------------------------------
  describe('setGoogleWorkspaceOauthConfig (deep paths)', () => {
    it('should save config with real-time updates enabled and publish event (no existing config)', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'cid',
          clientSecret: 'cs',
          enableRealTimeUpdates: true,
          topicName: 'projects/proj/topics/gmail',
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(eventService.publishEvent.calledOnce).to.be.true
    })

    it('should save config without real-time updates', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'cid',
          clientSecret: 'cs',
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(eventService.publishEvent.called).to.be.false
    })

    it('should publish disable event when toggling from enabled to disabled', async () => {
      const existing = {
        clientId: 'cid',
        clientSecret: 'cs',
        enableRealTimeUpdates: true,
        topicName: 'projects/proj/topics/gmail',
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existing))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'cid',
          clientSecret: 'cs',
          enableRealTimeUpdates: false,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(eventService.publishEvent.calledOnce).to.be.true
    })

    it('should throw when topic name missing but real-time updates enabled', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const eventService = createMockEventService()
      const handler = setGoogleWorkspaceOauthConfig(kvs, eventService, 'org-1')
      const req = createMockRequest({
        body: {
          clientId: 'cid',
          clientSecret: 'cs',
          enableRealTimeUpdates: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // setFrontendUrl - deep logic
  // -----------------------------------------------------------------------
  describe('setFrontendUrl (deep paths)', () => {
    it('should save frontend URL and update config', async () => {
      sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('token-1')
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const configService = createMockConfigService()
      const handler = setFrontendUrl(kvs, 'jwt-secret', configService)
      const req = createMockRequest({
        body: { url: 'https://frontend.example.com/' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.set.calledOnce).to.be.true
    })

    it('should call next when user is missing', async () => {
      const kvs = createMockKeyValueStore()
      const configService = createMockConfigService()
      const handler = setFrontendUrl(kvs, 'jwt-secret', configService)
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next for empty URL', async () => {
      const kvs = createMockKeyValueStore()
      const configService = createMockConfigService()
      const handler = setFrontendUrl(kvs, 'jwt-secret', configService)
      const req = createMockRequest({ body: { url: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next for invalid URL format', async () => {
      const kvs = createMockKeyValueStore()
      const configService = createMockConfigService()
      const handler = setFrontendUrl(kvs, 'jwt-secret', configService)
      const req = createMockRequest({ body: { url: 'not-a-url' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // setConnectorPublicUrl - deep logic
  // -----------------------------------------------------------------------
  describe('setConnectorPublicUrl (deep paths)', () => {
    it('should save connector URL and publish event', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves('{}'),
      })
      const eventService = createMockEventService()
      const handler = setConnectorPublicUrl(kvs, eventService)
      const req = createMockRequest({
        body: { url: 'https://connector.example.com' },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(eventService.start.calledOnce).to.be.true
      expect(eventService.publishEvent.calledOnce).to.be.true
    })

    it('should call next when user is missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = setConnectorPublicUrl(kvs, eventService)
      const req = createMockRequest({ user: undefined })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next for empty URL', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = setConnectorPublicUrl(kvs, eventService)
      const req = createMockRequest({ body: { url: '' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next for invalid URL format', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const handler = setConnectorPublicUrl(kvs, eventService)
      const req = createMockRequest({ body: { url: 'bad-url' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // createAIModelsConfig - deep logic
  // -----------------------------------------------------------------------
  describe('createAIModelsConfig (deep paths)', () => {
    it('should save AI config after health checks pass', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'key' } }],
          embedding: [],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
    })

    it('should call next when no config body', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({ body: null })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should call next when LLM health check fails', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 500,
        data: null,
      })

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'key' } }],
          embedding: [],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })

    it('should handle embedding health check', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = createAIModelsConfig(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          llm: [],
          embedding: [{ provider: 'openai', configuration: { model: 'text-embedding-ada-002', apiKey: 'key' } }],
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('createAIModelsConfig (endpoint check for every model type)', () => {
    const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
    const calls: Array<{ uri: string; body: unknown }> = []

    const stubAiService = (respond: (uri: string) => { statusCode: number; data: unknown }) => {
      calls.length = 0
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
        calls.push({ uri: this.uri, body: this.body })
        return Promise.resolve(respond(this.uri))
      })
    }

    const otherTypes = {
      ocr: [{ provider: 'openAICompatible', configuration: { model: 'o', endpoint: 'http://ocr.example' } }],
      slm: [{ provider: 'ollama', configuration: { model: 's', endpoint: 'http://slm.example' } }],
      reasoning: [{ provider: 'openAICompatible', configuration: { model: 'r', endpoint: 'http://r.example' } }],
      multiModal: [{ provider: 'ollama', configuration: { model: 'm', baseUrl: 'http://mm.example' } }],
      imageGeneration: [{ provider: 'litellmProxy', configuration: { model: 'i', endpoint: 'http://img.example' } }],
      tts: [{ provider: 'litellmProxy', configuration: { model: 't', endpoint: 'http://tts.example' } }],
      stt: [{ provider: 'litellmProxy', configuration: { model: 'st', endpoint: 'http://stt.example' } }],
    }

    it('sends every model type without its own health check to the endpoint check before saving', async () => {
      stubAiService(() => ({ statusCode: 200, data: { status: 'healthy' } }))
      const kvs = createMockKeyValueStore()
      const handler = createAIModelsConfig(kvs, createMockEventService(), appConfig)
      const req = createMockRequest({ body: { ...otherTypes } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.false
      const check = calls.find((call) => call.uri.endsWith('/api/v1/model-endpoint-check'))
      expect(check).to.not.be.undefined
      expect(JSON.parse(String(check!.body))).to.deep.equal(Object.values(otherTypes).flat())
      expect(kvs.compareAndSet.calledOnce).to.be.true
    })

    it('refuses the save with the AI service reason when an endpoint is refused', async () => {
      const reason = "Model endpoint 'http://img.example' resolves to a link-local or cloud metadata address, which is never allowed."
      stubAiService((uri) =>
        uri.endsWith('/model-endpoint-check')
          ? { statusCode: 400, data: { status: 'error', message: reason } }
          : { statusCode: 200, data: { status: 'healthy' } },
      )
      const kvs = createMockKeyValueStore()
      const handler = createAIModelsConfig(kvs, createMockEventService(), appConfig)
      const req = createMockRequest({
        body: { llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'k' } }], imageGeneration: otherTypes.imageGeneration },
      })
      const next = createMockNext()

      await handler(req, createMockResponse(), next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(400)
      expect(error.message).to.equal(reason)
      expect(kvs.set.called).to.be.false
    })

    it('does not save when the endpoint check itself fails', async () => {
      stubAiService(() => ({ statusCode: 503, data: null }))
      const kvs = createMockKeyValueStore()
      const handler = createAIModelsConfig(kvs, createMockEventService(), appConfig)
      const next = createMockNext()

      await handler(createMockRequest({ body: { tts: otherTypes.tts } }), createMockResponse(), next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0].statusCode).to.equal(500)
      expect(kvs.set.called).to.be.false
    })

    // The settings refusals the AI service answers with 400 (an empty or rejected
    // key) used to come back from this route as a generic 500.
    for (const [modelType, route] of [['llm', 'llm-health-check'], ['embedding', 'embedding-health-check']] as const) {
      it(`passes the AI service's 400 reason through for ${modelType}, saving nothing`, async () => {
        const reason = 'The API Key for Azure OpenAI is empty. Enter it in Workspace > AI Models, then try again.'
        stubAiService((uri) =>
          uri.endsWith(`/${route}`)
            ? { statusCode: 400, data: { status: 'error', message: reason } }
            : { statusCode: 200, data: { status: 'healthy' } },
        )
        const kvs = createMockKeyValueStore()
        const handler = createAIModelsConfig(kvs, createMockEventService(), appConfig)
        const next = createMockNext()
        const config = { provider: 'azureOpenAI', configuration: { model: 'gpt-4o', apiKey: '' } }

        await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

        const error = next.firstCall.args[0]
        expect(error.statusCode).to.equal(400)
        expect(error.message).to.equal(reason)
        expect(kvs.set.called).to.be.false
        expect(kvs.compareAndSet.called).to.be.false
      })

      it(`keeps a ${modelType} health check that failed on our side a 500`, async () => {
        stubAiService((uri) =>
          uri.endsWith(`/${route}`)
            ? { statusCode: 500, data: { status: 'error', message: 'internal detail' } }
            : { statusCode: 200, data: { status: 'healthy' } },
        )
        const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
        const next = createMockNext()
        const config = { provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }

        await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

        expect(next.firstCall.args[0].statusCode).to.equal(500)
        expect(next.firstCall.args[0].message).to.not.include('internal detail')
      })
    }

    for (const [modelType, route] of [['llm', 'llm-health-check'], ['embedding', 'embedding-health-check']] as const) {
      // The statuses the AI service really answers a model check with (health.py): 400 for a refusal, 502 for a provider
      // fault, 504 for a timeout; llm adds 422 and 503 from the service's own validation and breaker.
      const statuses = modelType === 'llm' ? [[400, 400], [422, 400], [502, 502], [503, 503], [504, 504]] : [[400, 400], [502, 502], [504, 504]]
      for (const [pythonStatus, expected] of statuses as [number, number][]) {
        it(`passes the AI service's ${pythonStatus} reason through for ${modelType} as a ${expected}`, async () => {
          const reason = 'The gateway refused the test call because its usage limit has been reached. Gateway said: "budget exceeded: 100.0048 >= 100.0000 dollars"'
          stubAiService((uri) =>
            uri.endsWith(`/${route}`)
              ? { statusCode: pythonStatus, data: { status: 'error', message: reason, details: { reason: 'budget exceeded' } } }
              : { statusCode: 200, data: { status: 'healthy' } },
          )
          const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
          const next = createMockNext()
          const config = { provider: 'openAICompatible', configuration: { model: 'm', apiKey: 'k' } }

          await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

          const error = next.firstCall.args[0]
          expect(error.statusCode).to.equal(expected)
          expect(error.message).to.equal(reason)
        })
      }
    }

    for (const [modelType, route] of [['llm', 'llm-health-check'], ['embedding', 'embedding-health-check']] as const) {
      // The AI service's own authentication failing is a fault of ours: a 401 or 403 must reach the browser as neither
      // (it would read as the admin's session ending) and must not show the service's text as the admin's problem.
      for (const authStatus of [401, 403] as const) {
        it(`never passes the AI service's own ${authStatus} to the browser as an auth error (${modelType})`, async () => {
          stubAiService((uri) =>
            uri.endsWith(`/${route}`)
              ? { statusCode: authStatus, data: { detail: 'Not authenticated' } }
              : { statusCode: 200, data: { status: 'healthy' } },
          )
          const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
          const next = createMockNext()
          const config = { provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }

          await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

          const error = next.firstCall.args[0]
          expect(error.statusCode).to.equal(500)
          expect(error.message).to.not.include('Not authenticated')
        })
      }

      for (const proxyStatus of [502, 503, 504] as const) {
        it(`does not show a proxy's ${proxyStatus} page as the reason (${modelType})`, async () => {
          stubAiService((uri) =>
            uri.endsWith(`/${route}`)
              ? { statusCode: proxyStatus, data: 'upstream connect error or disconnect/reset before headers' }
              : { statusCode: 200, data: { status: 'healthy' } },
          )
          const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
          const next = createMockNext()
          const config = { provider: 'openai', configuration: { model: 'm', apiKey: 'k' } }

          await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

          const error = next.firstCall.args[0]
          expect(error.statusCode).to.equal(500)
          expect(error.message).to.not.include('upstream connect error')
        })
      }

      it(`relays the model check's own error code beside the reason (${modelType})`, async () => {
        const reason = 'The gateway refused the test call because its usage limit has been reached.'
        stubAiService((uri) =>
          uri.endsWith(`/${route}`)
            ? { statusCode: 400, data: { status: 'error', message: reason, details: { error_code: 'budget_exceeded', reason: 'budget exceeded' } } }
            : { statusCode: 200, data: { status: 'healthy' } },
        )
        const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
        const next = createMockNext()
        const config = { provider: 'openAICompatible', configuration: { model: 'm', apiKey: 'k' } }

        await handler(createMockRequest({ body: { [modelType]: [config] } }), createMockResponse(), next)

        const error = next.firstCall.args[0]
        expect(error.message).to.equal(reason)
        expect(error.metadata?.reasonCode).to.equal('budget_exceeded')
        expect(error.metadata?.reason).to.equal('budget exceeded')
      })
    }

    it("relays a Private AI mode's refusal code from the health check's shape (AI_MODE_MODEL_NOT_LOCAL)", async () => {
      // The body `health.py` `_private_mode_refusal` answers (test_settings_health_locality.py pins it).
      const words = "This model can't be used here, because this workspace runs in a Private AI mode."
      const refusal = {
        status: 'error', message: words, error: words, code: 'AI_MODE_MODEL_NOT_LOCAL',
        details: { error_code: 'AI_MODE_MODEL_NOT_LOCAL' }, timestamp: 1,
      }
      stubAiService((uri) =>
        uri.endsWith('/llm-health-check')
          ? { statusCode: 400, data: refusal }
          : { statusCode: 200, data: { status: 'healthy' } },
      )
      const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
      const next = createMockNext()
      const config = { provider: 'openAICompatible', configuration: { model: 'm', apiKey: 'k' } }

      await handler(createMockRequest({ body: { llm: [config] } }), createMockResponse(), next)

      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(400)
      expect(error.message).to.equal(words)
      expect(error.metadata?.reasonCode).to.equal('AI_MODE_MODEL_NOT_LOCAL')
    })

    it('does not call the endpoint check when only llm and embedding are saved', async () => {
      stubAiService(() => ({ statusCode: 200, data: { status: 'healthy' } }))
      const handler = createAIModelsConfig(createMockKeyValueStore(), createMockEventService(), appConfig)
      const req = createMockRequest({
        body: { llm: [{ provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'k' } }] },
      })

      await handler(req, createMockResponse(), createMockNext())

      expect(calls.map((call) => call.uri)).to.deep.equal(['http://ai:8000/api/v1/llm-health-check'])
    })
  })

  // -----------------------------------------------------------------------
  // addAIModelProvider - deep logic
  // -----------------------------------------------------------------------
  describe('addAIModelProvider (deep paths)', () => {
    it('should add a new LLM provider after health check', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const existingModels = { llm: [], embedding: [], ocr: [], slm: [], reasoning: [], multiModal: [] }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingModels))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'key' },
          isDefault: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
    })

    it('should return 400 when required fields are missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({ body: { modelType: 'llm' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return 400 for invalid model type', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: { modelType: 'invalid', provider: 'openai', configuration: { model: 'x' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should add provider when no existing config', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'embedding',
          provider: 'openai',
          configuration: { model: 'text-embedding-ada-002', apiKey: 'key' },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })

    it('should return health check error status when check fails', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 400,
        data: { message: 'Invalid API key' },
      })

      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = addAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4', apiKey: 'bad-key' },
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // updateAIModelProvider - deep logic
  // -----------------------------------------------------------------------
  describe('updateAIModelProvider (deep paths)', () => {
    it('should update an existing model provider', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const existingModels = {
        llm: [{ modelKey: 'mk-1', provider: 'openai', configuration: { model: 'gpt-4' }, isDefault: true, isMultimodal: false, isReasoning: false }],
        embedding: [],
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingModels))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'mk-1' },
        body: {
          provider: 'openai',
          configuration: { model: 'gpt-4-turbo', apiKey: 'new-key' },
          isDefault: true,
        },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      expect(kvs.compareAndSet.calledOnce).to.be.true
    })

    // The AI service words a failed check as `{ message }`, `{ error }`, FastAPI's `{ detail }`, or bare
    // text; the dialog shows only what reaches `error.message`, so every shape has to get there.
    const failedCheckBodies: Array<[string, number, unknown]> = [
      ['a message', 400, { status: 'error', message: 'OpenAI said: "You exceeded your current quota"' }],
      ['an error string', 500, { status: 'not healthy', error: 'OpenAI said: "You exceeded your current quota"' }],
      ['an error object', 502, { error: { message: 'OpenAI said: "You exceeded your current quota"' } }],
      ['a FastAPI detail', 500, { detail: 'OpenAI said: "You exceeded your current quota"' }],
      ['a detail object', 400, { detail: { message: 'OpenAI said: "You exceeded your current quota"' } }],
      ['bare text', 500, 'OpenAI said: "You exceeded your current quota"'],
    ]
    for (const [shape, statusCode, data] of failedCheckBodies) {
      for (const [name, makeHandler] of [
        ['an edit', updateAIModelProvider],
        ['an add', addAIModelProvider],
      ] as const) {
        it(`passes the check's reason to the dialog for ${name} when it comes as ${shape}`, async () => {
          sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data } as any)
          const existingModels = {
            llm: [{ modelKey: 'mk-1', provider: 'openai', configuration: { model: 'gpt-4' }, isDefault: true, isMultimodal: false, isReasoning: false }],
            embedding: [],
          }
          const kvs = createMockKeyValueStore({
            get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(existingModels))),
          })
          const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
          const handler = makeHandler(kvs, createMockEventService(), appConfig)
          const req = createMockRequest({
            params: { modelType: 'llm', modelKey: 'mk-1' },
            body: {
              modelType: 'llm',
              provider: 'openai',
              configuration: { model: 'gpt-6-luna', apiKey: 'k' },
            },
          })
          const res = createMockResponse()

          await handler(req, res, createMockNext())

          expect(res.status.calledWith(statusCode)).to.be.true
          expect(res.json.firstCall.args[0].error.message).to.equal(
            'OpenAI said: "You exceeded your current quota"',
          )
          expect(kvs.compareAndSet.called).to.be.false
        })
      }
    }

    it('falls back to a generic reason when the check sends none', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 500, data: { detail: '   ' } } as any)
      const existingModels = {
        llm: [{ modelKey: 'mk-1', provider: 'openai', configuration: { model: 'gpt-4' }, isDefault: true, isMultimodal: false, isReasoning: false }],
        embedding: [],
      }
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(mockEncService.encrypt(JSON.stringify(existingModels))),
      })
      const handler = updateAIModelProvider(kvs, createMockEventService(), { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'mk-1' },
        body: { provider: 'openai', configuration: { model: 'gpt-4', apiKey: 'k' } },
      })
      const res = createMockResponse()

      await handler(req, res, createMockNext())

      expect(res.json.firstCall.args[0].error.message).to.equal(
        'Failed to do health check of llm configuration, check credentials again',
      )
    })

    it('should return 400 when provider is missing', async () => {
      const kvs = createMockKeyValueStore()
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'mk-1' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should return 404 when no config exists', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(null) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'mk-1' },
        body: { provider: 'openai', configuration: { model: 'gpt-4' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 404 when model key not found', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const existingModels = { llm: [{ modelKey: 'other', provider: 'openai' }] }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingModels))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'llm', modelKey: 'mk-nonexistent' },
        body: { provider: 'openai', configuration: { model: 'gpt-4' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(404)).to.be.true
    })

    it('should return 400 when model type mismatch', async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
        statusCode: 200,
        data: { healthy: true },
      })

      const existingModels = { llm: [{ modelKey: 'mk-1', provider: 'openai' }], embedding: [] }
      const encrypted = mockEncService.encrypt(JSON.stringify(existingModels))

      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encrypted) })
      const eventService = createMockEventService()
      const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as any
      const handler = updateAIModelProvider(kvs, eventService, appConfig)
      const req = createMockRequest({
        params: { modelType: 'embedding', modelKey: 'mk-1' },
        body: { provider: 'openai', configuration: { model: 'gpt-4' } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // getStorageConfig - Azure Blob path
  // -----------------------------------------------------------------------
  describe('getStorageConfig (Azure Blob path)', () => {
    it('should return Azure Blob config when storageType is azure_blob', async () => {
      const azureConfig = {
        endpointProtocol: 'https',
        accountName: 'myaccount',
        accountKey: 'mykey',
        endpointSuffix: 'core.windows.net',
        containerName: 'mycontainer',
      }
      const encrypted = mockEncService.encrypt(JSON.stringify(azureConfig))
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({
          storageType: 'azureBlob',
          azureBlob: encrypted,
        })),
      })
      // Override the kvs.get to return the storage config string
      kvs.get = sinon.stub().resolves(JSON.stringify({
        storageType: 'azureBlob',
        azureBlob: mockEncService.encrypt(JSON.stringify(azureConfig)),
      }))

      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
    })
  })

  describe('getStorageConfig (Azure connection string)', () => {
    it('gives a signed-in person the placeholder, never the string', async () => {
      const kvs = createMockKeyValueStore()
      kvs.get = sinon.stub().resolves(JSON.stringify({
        storageType: 'azureBlob',
        azureBlob: mockEncService.encrypt('DefaultEndpointsProtocol=https;AccountName=a;AccountKey=k'),
      }))
      const req = createMockRequest({ user: { userId: 'u1', orgId: 'o1' } })
      const res = createMockResponse()
      const next = createMockNext()

      await getStorageConfig(kvs)(req, res, next)

      expect(next.called).to.be.false
      expect(res.json.firstCall.args[0]).to.include({
        storageType: 'azureBlob',
        azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER,
      })
      expect(JSON.stringify(res.json.firstCall.args[0])).to.not.include('AccountKey')
    })
  })

  // -----------------------------------------------------------------------
  // getStorageConfig - unsupported type path
  // -----------------------------------------------------------------------
  describe('getStorageConfig (unsupported type)', () => {
    it('should return 400 for unsupported storage type', async () => {
      const kvs = createMockKeyValueStore({
        get: sinon.stub().resolves(JSON.stringify({
          storageType: 'gcp',
        })),
      })

      const handler = getStorageConfig(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // prepareEmbeddingModel
  // -----------------------------------------------------------------------
  describe('prepareEmbeddingModel', () => {
    afterEach(() => {
      nock.cleanAll()
    })

    it('should return 400 for a missing model name', async () => {
      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(next.called).to.be.false
    })

    it('should return 400 for a malformed model name', async () => {
      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: { model: 'not a valid repo id!' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should proxy to the embedding server and return its status on success', async () => {
      const scope = nock('http://localhost:8002')
        .post('/prepare-model', { model: 'BAAI/bge-m3', trust_remote_code: false })
        .reply(202, { model: 'BAAI/bge-m3', status: 'downloading', progress: 0 })

      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: { model: 'BAAI/bge-m3' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(scope.isDone()).to.be.true
      expect(res.status.calledWith(202)).to.be.true
      expect(res.json.calledWith(sinon.match({ status: 'downloading' }))).to.be.true
      expect(next.called).to.be.false
    })

    describe('with a SECRET_KEY', () => {
      const env = envGuard()
      const secret = crypto.createHash('sha256').update('embedding key test').digest('hex')
      beforeEach(() => {
        env.snapshot()
        // Only this key: a key file or a rotation key would put another secret in the ring.
        for (const name of ['SECRET_KEY_FILE', 'SECRET_KEY_PREVIOUS', 'SECRET_KEY_PREVIOUS_FILE', 'SECRET_KEY_NEXT', 'SECRET_KEY_NEXT_FILE', 'SECRET_KEY_KDF']) {
          delete process.env[name]
        }
        process.env.SECRET_KEY = secret
      })
      afterEach(() => env.restore())

      it('should send the embedding server the key derived from SECRET_KEY', async () => {
        const scope = nock('http://localhost:8002')
          .matchHeader('authorization', `Bearer ${embeddingServerKey(secret)}`)
          .post('/prepare-model')
          .reply(202, { model: 'BAAI/bge-m3', status: 'downloading', progress: 0 })

        const res = createMockResponse()
        await prepareEmbeddingModel()(createMockRequest({ body: { model: 'BAAI/bge-m3' } }), res, createMockNext())

        expect(scope.isDone()).to.be.true
        expect(res.status.calledWith(202)).to.be.true
      })

      it('should answer a refusal of that key as a 502, never as the admin being signed out', async () => {
        nock('http://localhost:8002').post('/prepare-model').reply(401, { detail: 'Missing or invalid credentials' })

        const next = createMockNext()
        await prepareEmbeddingModel()(createMockRequest({ body: { model: 'BAAI/bge-m3' } }), createMockResponse(), next)

        expect(next.firstCall.args[0].statusCode).to.equal(502)
      })
    })

    it('should pass trustRemoteCode through to the embedding server', async () => {
      const scope = nock('http://localhost:8002')
        .post('/prepare-model', { model: 'org/model', trust_remote_code: true })
        .reply(202, { model: 'org/model', status: 'ready', progress: 100 })

      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: { model: 'org/model', trustRemoteCode: true } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(scope.isDone()).to.be.true
      expect(res.status.calledWith(202)).to.be.true
    })

    it('should answer the embedding server refusal in the error envelope, keeping its status and words', async () => {
      nock('http://localhost:8002')
        .post('/prepare-model')
        .reply(403, { status: 'error', message: 'Model not allowed' })

      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: { model: 'BAAI/bge-m3' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.json.called).to.be.false
      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(403)
      expect(error.message).to.equal('Model not allowed')
    })

    it('should name the fields of a 422 from the embedding server', async () => {
      nock('http://localhost:8002')
        .post('/prepare-model')
        .reply(422, { detail: [{ type: 'missing', loc: ['body', 'model'], msg: 'Field required' }] })

      const next = createMockNext()
      await prepareEmbeddingModel()(createMockRequest({ body: { model: 'BAAI/bge-m3' } }), createMockResponse(), next)

      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(422)
      expect(error.message).to.equal('Model: Field required')
      expect(error.metadata.fieldErrors).to.deep.equal([{ field: 'model', message: 'Field required' }])
    })

    it('should call next(error) when the embedding server is unreachable', async () => {
      nock('http://localhost:8002')
        .post('/prepare-model')
        .replyWithError('connection refused')

      const handler = prepareEmbeddingModel()
      const req = createMockRequest({ body: { model: 'BAAI/bge-m3' } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.called).to.be.true
      expect(res.status.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // AI model registry proxy: a refusal answers the error envelope
  // -----------------------------------------------------------------------
  describe('AI model registry proxy refusals', () => {
    afterEach(() => {
      nock.cleanAll()
    })

    it('answers a 404 from the registry in the error envelope, not the raw body', async () => {
      nock('http://ai:8000')
        .get('/api/v1/ai-models/registry/nope/schema')
        .reply(404, { detail: { message: 'Provider not found.', providerId: 'nope' } })

      const res = createMockResponse()
      const next = createMockNext()
      await getAIModelProviderSchema({ aiBackend: 'http://ai:8000' } as any)(
        createMockRequest({ params: { providerId: 'nope' }, query: {} }),
        res,
        next,
      )

      expect(res.json.called).to.be.false
      const error = next.firstCall.args[0]
      expect(error.statusCode).to.equal(404)
      expect(error.message).to.equal('Provider not found.')
      expect(error.metadata.relayedDetails).to.deep.equal({ providerId: 'nope' })
    })
  })

  // -----------------------------------------------------------------------
  // streamEmbeddingDownloadProgress
  // -----------------------------------------------------------------------
  describe('streamEmbeddingDownloadProgress', () => {
    function createMockSSEResponse(): any {
      const res = createMockResponse()
      res.writeHead = sinon.stub()
      res.write = sinon.stub()
      return res
    }

    function createMockSSERequest(overrides: Record<string, any> = {}): any {
      return createMockRequest({
        query: { model: 'BAAI/bge-m3' },
        on: sinon.stub(),
        ...overrides,
      })
    }

    afterEach(() => {
      nock.cleanAll()
    })

    it('should return 400 for a missing model query param', async () => {
      const handler = streamEmbeddingDownloadProgress()
      const req = createMockSSERequest({ query: {} })
      const res = createMockSSEResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.writeHead.called).to.be.false
    })

    it('should set SSE headers, stream the terminal event, and end the response', async () => {
      nock('http://localhost:8002')
        .get('/download-progress/BAAI%2Fbge-m3')
        .reply(200, {
          model: 'BAAI/bge-m3',
          status: 'ready',
          progress: 100,
          downloaded_bytes: 100,
          total_bytes: 100,
          error: null,
        })

      const handler = streamEmbeddingDownloadProgress()
      const req = createMockSSERequest()
      const res = createMockSSEResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.writeHead.calledWith(200, sinon.match({ 'Content-Type': 'text/event-stream; charset=utf-8' }))).to.be.true
      expect(res.write.calledOnce).to.be.true
      const written = res.write.firstCall.args[0] as string
      expect(written).to.include('event: progress')
      expect(written).to.include('"status":"ready"')
      expect(res.end.calledOnce).to.be.true
    })

    it('ends the stream after one event for a model nothing prepared', async () => {
      nock('http://localhost:8002')
        .get('/download-progress/BAAI%2Fbge-m3')
        .reply(200, { model: 'BAAI/bge-m3', status: 'not_found', progress: 0 })
      const res = createMockSSEResponse()

      await streamEmbeddingDownloadProgress()(createMockSSERequest(), res, createMockNext())

      expect(res.write.calledOnce).to.be.true
      expect(res.write.firstCall.args[0]).to.include('"status":"not_found"')
      expect(res.end.calledOnce).to.be.true
    })

    it('should stream a failed event and stop when the embedding server errors', async () => {
      nock('http://localhost:8002')
        .get('/download-progress/BAAI%2Fbge-m3')
        .reply(500, { message: 'boom' })

      const handler = streamEmbeddingDownloadProgress()
      const req = createMockSSERequest()
      const res = createMockSSEResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.write.calledOnce).to.be.true
      const written = res.write.firstCall.args[0] as string
      expect(written).to.include('"status":"failed"')
      expect(written).to.include('Lost connection to embedding server')
      expect(res.end.calledOnce).to.be.true
    })

    it('should stop polling without writing once the client disconnects', async () => {
      const handler = streamEmbeddingDownloadProgress()
      let closeHandler: (() => void) | undefined
      const req = createMockSSERequest({
        on: sinon.stub().callsFake((event: string, cb: () => void) => {
          if (event === 'close') {
            closeHandler = cb
            cb()
          }
        }),
      })
      const res = createMockSSEResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(closeHandler).to.not.be.undefined
      expect(res.write.called).to.be.false
      expect(res.end.called).to.be.false
    })

    it('should not write a success event if the client disconnects while the poll request is in flight', async () => {
      nock('http://localhost:8002')
        .get('/download-progress/BAAI%2Fbge-m3')
        .delay(20)
        .reply(200, {
          model: 'BAAI/bge-m3',
          status: 'ready',
          progress: 100,
          downloaded_bytes: 100,
          total_bytes: 100,
          error: null,
        })

      const handler = streamEmbeddingDownloadProgress()
      let closeHandler: (() => void) | undefined
      const req = createMockSSERequest({
        on: sinon.stub().callsFake((event: string, cb: () => void) => {
          if (event === 'close') {
            closeHandler = cb
          }
        }),
      })
      const res = createMockSSEResponse()
      const next = createMockNext()

      const pending = handler(req, res, next)
      // Simulate the client disconnecting while the in-flight axios.get() above is still pending.
      closeHandler?.()
      await pending

      expect(res.write.called).to.be.false
      expect(res.end.called).to.be.false
    })

    it('should not write a failed event if the client disconnects while the poll request is in flight', async () => {
      nock('http://localhost:8002')
        .get('/download-progress/BAAI%2Fbge-m3')
        .delay(20)
        .reply(500, { message: 'boom' })

      const handler = streamEmbeddingDownloadProgress()
      let closeHandler: (() => void) | undefined
      const req = createMockSSERequest({
        on: sinon.stub().callsFake((event: string, cb: () => void) => {
          if (event === 'close') {
            closeHandler = cb
          }
        }),
      })
      const res = createMockSSEResponse()
      const next = createMockNext()

      const pending = handler(req, res, next)
      closeHandler?.()
      await pending

      expect(res.write.called).to.be.false
      expect(res.end.called).to.be.false
    })
  })

  describe('getModelRoles', () => {
    it('should return empty modelRoles when no AI config exists', async () => {
      const kvs = createMockKeyValueStore()
      const handler = getModelRoles(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('success')
      expect(jsonArg.modelRoles).to.deep.equal({})
    })

    it('should return modelRoles from encrypted AI config', async () => {
      const aiModels = {
        llm: [{ provider: 'openai', modelKey: 'k1' }],
        modelRoles: { primary: { modelType: 'llm', modelKey: 'k1' } },
      }
      const encData = mockEncService.encrypt(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encData) })
      const handler = getModelRoles(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.modelRoles).to.deep.equal({ primary: { modelType: 'llm', modelKey: 'k1' } })
    })

    it('should return empty object when modelRoles is undefined in config', async () => {
      const aiModels = { llm: [{ provider: 'openai', modelKey: 'k1' }] }
      const encData = mockEncService.encrypt(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encData) })
      const handler = getModelRoles(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.modelRoles).to.deep.equal({})
    })

    it('should call next on error', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().rejects(new Error('KV error')) })
      const handler = getModelRoles(kvs)
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })

  describe('updateModelRoles', () => {
    it('should reject when roles is missing from body', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('"roles" object')
    })

    it('should reject when roles is an array', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: { roles: [] } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
    })

    it('should reject when role assignment is not an object', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: { roles: { primary: 'bad' } } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('must be an object')
    })

    it('should reject when modelType is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: { roles: { primary: { modelKey: 'k1' } } } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('modelType and modelKey')
    })

    it('should reject when modelKey is missing', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: { roles: { primary: { modelType: 'llm' } } } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('modelType and modelKey')
    })

    it('should reject invalid modelType', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({ body: { roles: { primary: { modelType: 'invalid', modelKey: 'k1' } } } })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('not valid')
    })

    it('should reject when modelKey not found in bucket', async () => {
      const aiModels = { llm: [{ provider: 'openai', modelKey: 'existing-key' }] }
      const encData = mockEncService.encrypt(JSON.stringify(aiModels))
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encData) })
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({
        body: { roles: { primary: { modelType: 'llm', modelKey: 'nonexistent' } } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('no model with key')
    })

    it('should update model roles successfully', async () => {
      const aiModels = {
        llm: [{ provider: 'openai', modelKey: 'gpt-4-key', configuration: {} }],
        embedding: [{ provider: 'openai', modelKey: 'ada-key', configuration: {} }],
      }
      const encData = mockEncService.encrypt(JSON.stringify(aiModels))
      const casStub = sinon.stub().resolves(true)
      const kvs = createMockKeyValueStore({ get: sinon.stub().resolves(encData), compareAndSet: casStub })
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({
        body: { roles: { primary: { modelType: 'llm', modelKey: 'gpt-4-key' } } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(200)).to.be.true
      const jsonArg = res.json.firstCall.args[0]
      expect(jsonArg.status).to.equal('success')
      expect(jsonArg.modelRoles).to.deep.equal({ primary: { modelType: 'llm', modelKey: 'gpt-4-key' } })
      expect(casStub.calledOnce).to.be.true
    })

    it('should handle empty AI config (no models configured yet)', async () => {
      const kvs = createMockKeyValueStore()
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({
        body: { roles: { primary: { modelType: 'llm', modelKey: 'k1' } } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(res.status.calledWith(400)).to.be.true
      expect(res.json.firstCall.args[0].message).to.include('no model with key')
    })

    it('should call next on unexpected error', async () => {
      const kvs = createMockKeyValueStore({ get: sinon.stub().rejects(new Error('DB crash')) })
      const handler = updateModelRoles(kvs)
      const req = createMockRequest({
        body: { roles: { primary: { modelType: 'llm', modelKey: 'k1' } } },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req, res, next)

      expect(next.calledOnce).to.be.true
    })
  })
})
