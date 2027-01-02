/// <reference types="mocha" />
import 'reflect-metadata'
import { isKnownJanitorTask, registerJanitorTaskNames } from '../../../../src/libs/janitor/data-retention'
import { ossJanitorTasks } from '../../../../src/libs/services/janitor/registry'
import { expect } from 'chai'
import { CONFIG_SECRET_PLACEHOLDER } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets'
import {
  baseStorageSchema,
  s3ConfigSchema,
  s3ConfigSchemaRefined,
  azureBlobConfigSchema,
  azureBlobConfigSchemaRefined,
  localConfigSchema,
  storageValidationSchema,
  smtpConfigSchema,
  azureAdConfigSchema,
  googleAuthConfigSchema,
  githubAuthConfigSchema,
  microsoftConfigSchema,
  platformSettingsSchema,
  createSlackBotConfigSchema,
  updateSlackBotConfigSchema,
  deleteSlackBotConfigSchema,
  modelType,
  providerType,
  configurationSchema,
  modelConfigurationSchema,
  addProviderRequestSchema,
  updateProviderRequestSchema,
  updateDefaultModelSchema,
  deleteProviderSchema,
  webSearchProviderType,
  addWebSearchProviderSchema,
  updateWebSearchProviderSchema,
  deleteWebSearchProviderSchema,
  updateDefaultWebSearchProviderSchema,
  webSearchSettingsSchema,
  updateWebSearchSettingsSchema,
  urlSchema,
  publicUrlSchema,
  modelTypeSchema,
} from '../../../../src/modules/configuration_manager/validator/validators'
import {
  metricsCollectionToggleSchema,
  metricsCollectionPushIntervalSchema,
  metricsCollectionRemoteServerSchema,
} from '../../../../src/plugins/telemetry/settings/validators'

describe('CM Validators', () => {
  describe('baseStorageSchema', () => {
    it('should accept valid storage types', () => {
      expect(baseStorageSchema.safeParse({ storageType: 's3' }).success).to.be.true
      expect(baseStorageSchema.safeParse({ storageType: 'azureBlob' }).success).to.be.true
      expect(baseStorageSchema.safeParse({ storageType: 'local' }).success).to.be.true
    })

    it('should reject invalid storage type', () => {
      expect(baseStorageSchema.safeParse({ storageType: 'gcp' }).success).to.be.false
    })
  })

  describe('s3ConfigSchema', () => {
    it('should accept valid S3 config', () => {
      const result = s3ConfigSchema.safeParse({
        storageType: 's3',
        s3AccessKeyId: 'AKID',
        s3SecretAccessKey: 'secret',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      })
      expect(result.success).to.be.true
    })

    it('should reject missing required fields', () => {
      const result = s3ConfigSchema.safeParse({ storageType: 's3' })
      expect(result.success).to.be.false
    })

    it('should accept S3 config without credentials (IAM role mode)', () => {
      const result = s3ConfigSchema.safeParse({
        storageType: 's3',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      })
      expect(result.success).to.be.true
    })

    it('should reject a half-filled credential pair', () => {
      const result = s3ConfigSchemaRefined.safeParse({
        storageType: 's3',
        s3AccessKeyId: 'AKID',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      })
      expect(result.success).to.be.false
    })
  })

  describe('azureBlobConfigSchemaRefined', () => {
    it('should accept connection string + container', () => {
      const result = azureBlobConfigSchemaRefined.safeParse({
        storageType: 'azureBlob',
        azureBlobConnectionString: 'DefaultEndpointsProtocol=https;',
        containerName: 'mycontainer',
      })
      expect(result.success).to.be.true
    })

    it('should accept account params + container', () => {
      const result = azureBlobConfigSchemaRefined.safeParse({
        storageType: 'azureBlob',
        accountName: 'myaccount',
        accountKey: 'mykey',
        containerName: 'mycontainer',
      })
      expect(result.success).to.be.true
    })

    it('should reject when neither approach is complete', () => {
      const result = azureBlobConfigSchemaRefined.safeParse({
        storageType: 'azureBlob',
        containerName: 'mycontainer',
      })
      expect(result.success).to.be.false
    })
  })

  describe('localConfigSchema', () => {
    it('should accept local config', () => {
      const result = localConfigSchema.safeParse({
        storageType: 'local',
        mountName: 'data',
      })
      expect(result.success).to.be.true
    })
  })

  describe('storageValidationSchema', () => {
    it('should accept valid S3 body', () => {
      const result = storageValidationSchema.safeParse({
        body: {
          storageType: 's3',
          s3AccessKeyId: 'AKID',
          s3SecretAccessKey: 'secret',
          s3Region: 'us-east-1',
          s3BucketName: 'bucket',
        },
      })
      expect(result.success).to.be.true
    })

    it('should accept S3 body without credentials (IAM role mode)', () => {
      const result = storageValidationSchema.safeParse({
        body: {
          storageType: 's3',
          s3Region: 'us-east-1',
          s3BucketName: 'bucket',
        },
      })
      expect(result.success).to.be.true
    })

    it('refuses Azure storage without a way to sign in', () => {
      const parse = (body: object) =>
        storageValidationSchema.safeParse({ body: { storageType: 'azureBlob', containerName: 'c', ...body } }).success
      expect(parse({})).to.be.false
      expect(parse({ accountName: 'a' })).to.be.false
      expect(parse({ accountName: 'a', accountKey: 'k' })).to.be.true
      expect(parse({ azureBlobConnectionString: 's' })).to.be.true
    })
  })

  describe('smtpConfigSchema', () => {
    it('should accept valid SMTP config', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: 'smtp.example.com', port: 587, fromEmail: 'noreply@example.com' },
      })
      expect(result.success).to.be.true
    })

    it('takes a port a mail server can have and a sender with an address', () => {
      const refusedOn = (change: object) =>
        smtpConfigSchema
          .safeParse({ body: { host: 'smtp.example.com', port: 587, fromEmail: 'x@y.com', ...change } })
          .error?.issues.map((i) => i.path.join('.'))
      for (const port of [0, 65536, 25.5]) expect(refusedOn({ port }), String(port)).to.deep.equal(['body.port'])
      for (const fromEmail of ['', ' ', 'x', 'x@', 'PipesHub', 'a@b.com, c@d.com'])
        expect(refusedOn({ fromEmail }), fromEmail).to.deep.equal(['body.fromEmail'])
      for (const fromEmail of ['root@mailhost', 'PipesHub <noreply@example.com>', CONFIG_SECRET_PLACEHOLDER])
        expect(refusedOn({ port: 65535, fromEmail }), fromEmail).to.equal(undefined)
    })

    it('always stores allowUnencrypted as a choice, off when it is left out, also for a kept host', () => {
      const parse = (allowUnencrypted?: unknown, host = 'relay.example.com') =>
        smtpConfigSchema.safeParse({ body: { host, port: 25, fromEmail: 'x@y.com', allowUnencrypted } })
      for (const host of ['relay.example.com', CONFIG_SECRET_PLACEHOLDER]) {
        expect(parse(true, host).data?.body.allowUnencrypted, host).to.equal(true)
        expect(parse(false, host).data?.body.allowUnencrypted, host).to.equal(false)
        expect(parse(undefined, host).data?.body.allowUnencrypted, host).to.equal(false)
      }
      expect(parse('true').success).to.equal(false)
    })

    it('should reject missing host', () => {
      const result = smtpConfigSchema.safeParse({
        body: { port: 587, fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.false
    })

    it('saves a host typed as a URL as its hostname', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: ' https://Smtp.Gmail.com/ ', port: 587, fromEmail: 'x@y.com', username: 'u', password: 'p' },
      })
      expect(result.success).to.be.true
      expect(result.data!.body).to.deep.equal({
        host: 'smtp.gmail.com', allowUnencrypted: false, port: 587, fromEmail: 'x@y.com', username: 'u', password: 'p',
      })
    })

    it('drops a port in the host that matches the port field', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: 'smtps://smtp.gmail.com:465', port: 465, fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.true
      expect(result.data!.body.host).to.equal('smtp.gmail.com')
    })

    it('refuses a port in the host that differs from the port field, on the host field', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: 'smtp.gmail.com:465', port: 587, fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.false
      const issue = result.error!.issues[0]!
      expect(issue.path).to.deep.equal(['body', 'host'])
      expect(issue.message).to.include('port 465').and.include('587')
    })

    it('refuses a host that is not a hostname or IP address', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: 'http://smtp gmail.com/', port: 587, fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.false
      expect(result.error!.issues[0]!.path).to.deep.equal(['body', 'host'])
      expect(result.error!.issues[0]!.message).to.include('hostname or IP address')
    })

    it('passes the masked placeholder for an unchanged host through for the handler to restore', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: CONFIG_SECRET_PLACEHOLDER, port: 587, fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.true
      expect(result.data!.body.host).to.equal(CONFIG_SECRET_PLACEHOLDER)
    })

    it('reports only the field type errors when a field is the wrong type', () => {
      const result = smtpConfigSchema.safeParse({
        body: { host: 'https://smtp.gmail.com:25/', port: '587', fromEmail: 'x@y.com' },
      })
      expect(result.success).to.be.false
      expect(result.error!.issues.map((i) => i.path.join('.'))).to.deep.equal(['body.port'])
    })
  })

  describe('auth config schemas', () => {
    it('azureAdConfigSchema should accept valid config', () => {
      const result = azureAdConfigSchema.safeParse({ body: { clientId: 'abc' } })
      expect(result.success).to.be.true
    })

    for (const tenantId of [undefined, '', '  ']) {
      it(`azureAdConfigSchema should read tenant ID ${JSON.stringify(tenantId)} as common`, () => {
        const result = azureAdConfigSchema.safeParse({ body: { clientId: 'abc', tenantId } })
        expect(result.data?.body.tenantId).to.equal('common')
      })
    }

    it('azureAdConfigSchema should keep a given tenant ID', () => {
      const result = azureAdConfigSchema.safeParse({ body: { clientId: 'abc', tenantId: 'acme' } })
      expect(result.data?.body.tenantId).to.equal('acme')
    })

    it('googleAuthConfigSchema should accept valid config', () => {
      const result = googleAuthConfigSchema.safeParse({ body: { clientId: 'gid' } })
      expect(result.success).to.be.true
    })

    it('githubAuthConfigSchema should require clientId and clientSecret', () => {
      expect(githubAuthConfigSchema.safeParse({ body: { clientId: 'gid', clientSecret: 'gs' } }).success).to.be.true
      expect(githubAuthConfigSchema.safeParse({ body: { clientId: 'gid' } }).success).to.be.false
    })

    it('microsoftConfigSchema should accept valid config', () => {
      const result = microsoftConfigSchema.safeParse({ clientId: 'msid' })
      expect(result.success).to.be.true
    })
  })

  describe('platformSettingsSchema', () => {
    it('should accept valid settings', () => {
      const result = platformSettingsSchema.safeParse({
        body: { fileUploadMaxSizeBytes: 10485760, featureFlags: { ENABLE_X: true } },
      })
      expect(result.success).to.be.true
    })

    it('accepts switches of the tasks either service runs, and refuses a name no task has', () => {
      const tasks = (names: string[]) =>
        platformSettingsSchema.safeParse({
          body: { featureFlags: {}, fileUploadMaxSizeBytes: 10485760, dataRetention: { tasks: Object.fromEntries(names.map((n) => [n, { dryRun: true }])) } },
        })
      expect(tasks(['userPurge', 'orphanVectorPoints']).success).to.be.true
      const typo = tasks(['userPurge', 'orgPurgee'])
      expect(typo.success).to.be.false
      expect(JSON.stringify(typo.error?.issues)).to.include('Unknown janitor task')
      registerJanitorTaskNames(['editionOnlyTask'])
      expect(tasks(['editionOnlyTask']).success).to.be.true
    })

    it('every shared Node janitor task is a known name', () => {
      const deps = { logger: { info() {}, warn() {}, error() {}, debug() {} } as never, kv: {} as never, appConfig: {} as never }
      const unknown = ossJanitorTasks(deps).map((t) => t.name).filter((n) => !isKnownJanitorTask(n))
      expect(unknown).to.deep.equal([])
    })

    it('should reject file size exceeding 1GB', () => {
      const result = platformSettingsSchema.safeParse({
        body: { fileUploadMaxSizeBytes: 2 * 1024 * 1024 * 1024, featureFlags: {} },
      })
      expect(result.success).to.be.false
    })
  })

  describe('slackBot config schemas', () => {
    it('createSlackBotConfigSchema should accept valid config', () => {
      const result = createSlackBotConfigSchema.safeParse({
        body: { name: 'MyBot', botToken: 'xoxb-abc', signingSecret: 'secret123' },
      })
      expect(result.success).to.be.true
    })

    it('takes the masked placeholder for a secret on an edit only', () => {
      const body = { name: 'MyBot', botToken: CONFIG_SECRET_PLACEHOLDER, signingSecret: CONFIG_SECRET_PLACEHOLDER }
      const created = createSlackBotConfigSchema.safeParse({ body })
      expect(created.error?.issues.map((i) => i.path.join('.'))).to.deep.equal(['body.botToken', 'body.signingSecret'])
      expect(updateSlackBotConfigSchema.safeParse({ params: { configId: 'cfg1' }, body }).success).to.be.true
    })

    it('updateSlackBotConfigSchema should require configId param', () => {
      const result = updateSlackBotConfigSchema.safeParse({
        params: { configId: 'cfg1' },
        body: { name: 'MyBot', botToken: 'xoxb-abc', signingSecret: 'secret123' },
      })
      expect(result.success).to.be.true
    })

    it('deleteSlackBotConfigSchema should require configId', () => {
      const result = deleteSlackBotConfigSchema.safeParse({ params: { configId: 'cfg1' } })
      expect(result.success).to.be.true
    })
  })

  describe('AI model schemas', () => {
    it('modelType should accept valid types', () => {
      for (const t of ['llm', 'embedding', 'ocr', 'slm', 'reasoning', 'multiModal', 'imageGeneration', 'tts', 'stt']) {
        expect(modelType.safeParse(t).success).to.be.true
      }
    })

    it('providerType should require non-empty string', () => {
      expect(providerType.safeParse('openai').success).to.be.true
      expect(providerType.safeParse('').success).to.be.false
    })

    it('configurationSchema should passthrough unknown keys', () => {
      const result = configurationSchema.safeParse({ model: 'gpt-4', customKey: 'val' })
      expect(result.success).to.be.true
      if (result.success) {
        expect((result.data as any).customKey).to.equal('val')
      }
    })

    it('configurationSchema should reject modelFriendlyName with comma-separated model', () => {
      const result = configurationSchema.safeParse({
        model: 'gpt-4, gpt-3.5',
        modelFriendlyName: 'MyModel',
      })
      expect(result.success).to.be.false
    })

    it('configurationSchema should allow modelFriendlyName with single model', () => {
      const result = configurationSchema.safeParse({
        model: 'gpt-4',
        modelFriendlyName: 'GPT Four',
      })
      expect(result.success).to.be.true
    })

    it('addProviderRequestSchema should accept valid input', () => {
      const result = addProviderRequestSchema.safeParse({
        body: {
          modelType: 'llm',
          provider: 'openai',
          configuration: { model: 'gpt-4' },
        },
      })
      expect(result.success).to.be.true
    })

    it('updateProviderRequestSchema should accept valid input', () => {
      const result = updateProviderRequestSchema.safeParse({
        params: { modelType: 'llm', modelKey: 'key1' },
        body: {
          provider: 'openai',
          configuration: { model: 'gpt-4' },
        },
      })
      expect(result.success).to.be.true
    })

    it('modelTypeSchema should validate params.modelType', () => {
      expect(modelTypeSchema.safeParse({ params: { modelType: 'llm' } }).success).to.be.true
      expect(modelTypeSchema.safeParse({ params: { modelType: 'invalid' } }).success).to.be.false
    })

    it('updateDefaultModelSchema should require modelType and modelKey', () => {
      const result = updateDefaultModelSchema.safeParse({
        params: { modelType: 'embedding', modelKey: 'mk1' },
      })
      expect(result.success).to.be.true
    })

    it('deleteProviderSchema should require modelType and modelKey', () => {
      const result = deleteProviderSchema.safeParse({
        params: { modelType: 'ocr', modelKey: 'mk2' },
      })
      expect(result.success).to.be.true
    })
  })

  describe('web search schemas', () => {
    it('webSearchProviderType should accept valid providers', () => {
      for (const p of ['duckduckgo', 'serper', 'tavily', 'exa', 'brave', 'searxng', 'firecrawl', 'crawl4ai']) {
        expect(webSearchProviderType.safeParse(p).success).to.be.true
      }
      expect(webSearchProviderType.safeParse('google').success).to.be.false
    })

    it('accepts only a plain http(s) server address as baseUrl', () => {
      const withBase = (baseUrl: unknown) =>
        addWebSearchProviderSchema.safeParse({ body: { provider: 'searxng', configuration: { baseUrl } } }).success
      expect(withBase('http://searxng:8080')).to.be.true
      expect(withBase('https://search.example.com/sub')).to.be.true
      for (const bad of ['file:///etc/passwd', 'javascript:alert(1)', 'ftp://x', 'http://user:pw@host', 'not a url', 7, 'https://a.example/' + 'x'.repeat(2048)]) {
        expect(withBase(bad), String(bad).slice(0, 40)).to.be.false
      }
      expect(addWebSearchProviderSchema.safeParse({ body: { provider: 'serper', configuration: { apiKey: 'k' } } }).success).to.be.true
    })

    it('refuses a page-reading-only provider as the default', () => {
      const asDefault = { provider: 'crawl4ai', configuration: { baseUrl: 'http://c:1' }, isDefault: true }
      expect(addWebSearchProviderSchema.safeParse({ body: asDefault }).success).to.be.false
      expect(updateWebSearchProviderSchema.safeParse({ params: { providerKey: 'pk' }, body: asDefault }).success).to.be.false
      expect(addWebSearchProviderSchema.safeParse({ body: { ...asDefault, isDefault: false } }).success).to.be.true
      expect(addWebSearchProviderSchema.safeParse({ body: { ...asDefault, provider: 'firecrawl' } }).success).to.be.true
    })

    it('addWebSearchProviderSchema should accept valid config', () => {
      const result = addWebSearchProviderSchema.safeParse({
        body: { provider: 'serper', configuration: { apiKey: 'key' } },
      })
      expect(result.success).to.be.true
    })

    it('updateWebSearchProviderSchema should require providerKey', () => {
      const result = updateWebSearchProviderSchema.safeParse({
        params: { providerKey: 'pk1' },
        body: { provider: 'tavily', configuration: {} },
      })
      expect(result.success).to.be.true
    })

    it('deleteWebSearchProviderSchema should require providerKey', () => {
      const result = deleteWebSearchProviderSchema.safeParse({ params: { providerKey: 'pk1' } })
      expect(result.success).to.be.true
    })

    it('updateDefaultWebSearchProviderSchema should require providerKey', () => {
      const result = updateDefaultWebSearchProviderSchema.safeParse({ params: { providerKey: 'pk1' } })
      expect(result.success).to.be.true
    })

    it('webSearchSettingsSchema should require maxImages when includeImages is true', () => {
      expect(webSearchSettingsSchema.safeParse({ includeImages: true, maxImages: 10 }).success).to.be.true
      expect(webSearchSettingsSchema.safeParse({ includeImages: true }).success).to.be.false
      expect(webSearchSettingsSchema.safeParse({ includeImages: false }).success).to.be.true
    })

    it('webSearchSettingsSchema accepts an enable-only update but not an empty one', () => {
      expect(webSearchSettingsSchema.safeParse({ enabled: false }).success).to.be.true
      expect(webSearchSettingsSchema.safeParse({ enabled: true, includeImages: false }).success).to.be.true
      expect(webSearchSettingsSchema.safeParse({}).success).to.be.false
      expect(webSearchSettingsSchema.safeParse({ maxImages: 5 }).success).to.be.false
      expect(webSearchSettingsSchema.safeParse({ enabled: 'no' }).success).to.be.false
    })

    it('updateWebSearchSettingsSchema should wrap in body', () => {
      const result = updateWebSearchSettingsSchema.safeParse({
        body: { includeImages: false },
      })
      expect(result.success).to.be.true
    })
  })

  describe('url schemas', () => {
    it('urlSchema should accept valid url', () => {
      expect(urlSchema.safeParse({ body: { url: 'https://example.com' } }).success).to.be.true
      expect(urlSchema.safeParse({ body: { url: 'http://localhost:3000' } }).success).to.be.true
      for (const url of ['not-a-url', 'ftp://files.example.com/x', 'file:///etc/passwd']) {
        const refused = urlSchema.safeParse({ body: { url } })
        expect(refused.error?.issues.map((i) => i.path.join('.')), url).to.deep.equal(['body.url'])
      }
    })

    it('publicUrlSchema should accept optional urls', () => {
      expect(publicUrlSchema.safeParse({ body: {} }).success).to.be.true
      expect(publicUrlSchema.safeParse({ body: { frontendUrl: 'https://fe.com' } }).success).to.be.true
    })
  })

  describe('metrics schemas', () => {
    it('metricsCollectionToggleSchema should transform to string', () => {
      const result = metricsCollectionToggleSchema.safeParse({
        body: { enableMetricCollection: true },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.enableMetricCollection).to.equal('true')
      }
    })

    it('metricsCollectionPushIntervalSchema should transform to string', () => {
      const result = metricsCollectionPushIntervalSchema.safeParse({
        body: { pushIntervalMs: 5000 },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.pushIntervalMs).to.equal('5000')
      }
    })

    it('metricsCollectionRemoteServerSchema should accept valid url', () => {
      const result = metricsCollectionRemoteServerSchema.safeParse({
        body: { serverUrl: 'https://metrics.example.com' },
      })
      expect(result.success).to.be.true
    })
  })
})
