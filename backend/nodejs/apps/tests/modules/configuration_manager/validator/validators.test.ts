import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ValidationMiddleware } from '../../../../src/libs/middlewares/validation.middleware'
import {
  baseStorageSchema,
  s3ConfigSchema,
  s3ConfigSchemaRefined,
  storageValidationSchema,
  azureBlobConfigSchema,
  providerType,
  addProviderRequestSchema,
  batchAddModelsRequestSchema,
  configurationSchema,
  githubAuthConfigSchema,
  rotateConnectionCredentialsSchema,
  aiModelsConfigSchema,
  updateProviderRequestSchema,
  rateLimitSchema,
  RATE_LIMIT_MAX,
} from '../../../../src/modules/configuration_manager/validator/validators'

describe('configuration_manager/validator/validators', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('baseStorageSchema', () => {
    it('should accept local storage type', () => {
      const result = baseStorageSchema.safeParse({ storageType: 'local' })
      expect(result.success).to.be.true
    })

    it('should accept s3 storage type', () => {
      const result = baseStorageSchema.safeParse({ storageType: 's3' })
      expect(result.success).to.be.true
    })

    it('should accept azureBlob storage type', () => {
      const result = baseStorageSchema.safeParse({ storageType: 'azureBlob' })
      expect(result.success).to.be.true
    })

    it('should reject invalid storage type', () => {
      const result = baseStorageSchema.safeParse({ storageType: 'gcp' })
      expect(result.success).to.be.false
    })
  })

  describe('s3ConfigSchema', () => {
    it('should accept valid S3 config', () => {
      const data = {
        storageType: 's3',
        s3AccessKeyId: 'AKIAIOSFODNN7EXAMPLE',
        s3SecretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      }
      const result = s3ConfigSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject a config with only s3SecretAccessKey', () => {
      const data = {
        storageType: 's3',
        s3SecretAccessKey: 'secret',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      }
      const result = s3ConfigSchemaRefined.safeParse(data)
      expect(result.success).to.be.false
      if (!result.success) {
        expect(result.error.issues[0]?.path).to.deep.equal(['s3AccessKeyId'])
      }
    })

    it('should reject a config with only s3AccessKeyId', () => {
      const data = {
        storageType: 's3',
        s3AccessKeyId: 'AKIAIOSFODNN7EXAMPLE',
        s3SecretAccessKey: '   ',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      }
      const result = s3ConfigSchemaRefined.safeParse(data)
      expect(result.success).to.be.false
      if (!result.success) {
        expect(result.error.issues[0]?.path).to.deep.equal(['s3SecretAccessKey'])
      }
    })

    it('should reject partial credentials through the storage route schema', () => {
      const result = storageValidationSchema.safeParse({
        body: {
          storageType: 's3',
          s3AccessKeyId: 'AKIAIOSFODNN7EXAMPLE',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      expect(result.success).to.be.false
    })

    it('should accept both credentials omitted through the storage route schema', () => {
      const result = storageValidationSchema.safeParse({
        body: {
          storageType: 's3',
          s3Region: 'us-east-1',
          s3BucketName: 'my-bucket',
        },
      })
      expect(result.success).to.be.true
    })

    it('should accept S3 config with both credential fields omitted (IAM role mode)', () => {
      const data = {
        storageType: 's3',
        s3Region: 'us-east-1',
        s3BucketName: 'my-bucket',
      }
      const result = s3ConfigSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject missing region even in IAM role mode', () => {
      const data = {
        storageType: 's3',
        s3BucketName: 'my-bucket',
      }
      const result = s3ConfigSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject missing bucket name', () => {
      const data = {
        storageType: 's3',
        s3AccessKeyId: 'key',
        s3SecretAccessKey: 'secret',
        s3Region: 'us-east-1',
      }
      const result = s3ConfigSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('local storage mount name', () => {
    const save = async (body: Record<string, unknown>) => {
      const next = sinon.stub()
      await ValidationMiddleware.validate(storageValidationSchema)({ params: {}, query: {}, body } as any, {} as any, next)
      return next.firstCall.args[0] as { statusCode?: number; message?: string } | undefined
    }

    for (const mountName of ['..', '.', '../outside', '/tmp/outside', 'a/b', 'a\\b', 'C:x', '', 'a\u0000b', 'a\u001fb', '.. .', '...', ' ', 'a.', 'a ', ' a', '.. ', 'a\u00a0', 'x'.repeat(256), 'é'.repeat(128)]) {
      it(`refuses ${JSON.stringify(mountName)} with a 400 that says what a mount name may hold`, async () => {
        const error = await save({ storageType: 'local', mountName })
        expect(error?.statusCode).to.equal(400)
        expect(error?.message).to.include('A mount name is one folder name of at most 255 bytes')
      })
    }

    for (const mountName of ['PipesHub', 'Team Files', '.hidden', 'a.b', 'x'.repeat(255), 'é'.repeat(127) + 'a', undefined]) {
      it(`accepts ${JSON.stringify(mountName)}`, async () => {
        expect(await save({ storageType: 'local', mountName })).to.equal(undefined)
      })
    }

    it('leaves S3 and Azure Blob saves alone', async () => {
      expect(await save({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'b' })).to.equal(undefined)
      expect(await save({ storageType: 'azureBlob', azureBlobConnectionString: 'c', containerName: 'c' })).to.equal(undefined)
    })
  })

  describe('azureBlobConfigSchema', () => {
    it('should accept valid Azure config with individual params', () => {
      const data = {
        storageType: 'azureBlob',
        accountName: 'myaccount',
        accountKey: 'mykey',
        containerName: 'mycontainer',
      }
      const result = azureBlobConfigSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept Azure config with connection string', () => {
      const data = {
        storageType: 'azureBlob',
        azureBlobConnectionString: 'DefaultEndpointsProtocol=https;AccountName=test;...',
        containerName: 'mycontainer',
      }
      const result = azureBlobConfigSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject missing container name', () => {
      const data = {
        storageType: 'azureBlob',
        accountName: 'myaccount',
        accountKey: 'mykey',
      }
      const result = azureBlobConfigSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('providerType (dynamic string validation)', () => {
    it('should accept known providers like openAI', () => {
      const result = providerType.safeParse('openAI')
      expect(result.success).to.be.true
    })

    it('should accept known providers like minimax', () => {
      const result = providerType.safeParse('minimax')
      expect(result.success).to.be.true
    })

    it('should accept any non-empty provider string (dynamic registry)', () => {
      const result = providerType.safeParse('brandNewProvider')
      expect(result.success).to.be.true
    })

    it('should reject empty string', () => {
      const result = providerType.safeParse('')
      expect(result.success).to.be.false
    })
  })

  describe('addProviderRequestSchema - minimax', () => {
    it('should accept valid MiniMax LLM provider config', () => {
      const data = {
        body: {
          modelType: 'llm',
          provider: 'minimax',
          configuration: {
            model: 'MiniMax-M3',
            apiKey: 'test-minimax-key',
          },
          isMultimodal: true,
          isReasoning: false,
          isDefault: false,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept MiniMax with multiple models', () => {
      const data = {
        body: {
          modelType: 'llm',
          provider: 'minimax',
          configuration: {
            model: 'MiniMax-M3, MiniMax-M2.7, MiniMax-M2.7-highspeed',
            apiKey: 'test-minimax-key',
          },
          isMultimodal: true,
          isReasoning: false,
          isDefault: false,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject MiniMax with invalid modelType', () => {
      const data = {
        body: {
          modelType: 'invalid',
          provider: 'minimax',
          configuration: {
            model: 'MiniMax-M3',
            apiKey: 'test-key',
          },
          isMultimodal: false,
          isReasoning: false,
          isDefault: false,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept modelType "tts"', () => {
      const data = {
        body: {
          modelType: 'tts',
          provider: 'openAI',
          configuration: {
            model: 'tts-1',
            apiKey: 'test-key',
            voice: 'nova',
          },
          isMultimodal: false,
          isReasoning: false,
          isDefault: true,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept modelType "stt" with openAI', () => {
      const data = {
        body: {
          modelType: 'stt',
          provider: 'openAI',
          configuration: {
            model: 'whisper-1',
            apiKey: 'test-key',
          },
          isMultimodal: false,
          isReasoning: false,
          isDefault: true,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept modelType "stt" with self-hosted whisper (no apiKey)', () => {
      const data = {
        body: {
          modelType: 'stt',
          provider: 'whisper',
          configuration: {
            model: 'base',
          },
          isMultimodal: false,
          isReasoning: false,
          isDefault: true,
        },
      }
      const result = addProviderRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  describe('configurationSchema passthrough', () => {
    it('should preserve provider-specific keys not declared on the base object shape', () => {
      const result = configurationSchema.safeParse({
        model: 'gemini-pro',
        apiKey: 'optional',
        project: 'gcp-project-123',
        location: 'us-central1',
        serviceAccountJson: '{"type":"service_account"}',
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.project).to.equal('gcp-project-123')
        expect(result.data.location).to.equal('us-central1')
        expect(result.data.serviceAccountJson).to.equal('{"type":"service_account"}')
      }
    })
  })

  describe('batch and rotate configuration', () => {
    it('accepts a shared friendly name and drops it before the single-model rule', () => {
      const result = batchAddModelsRequestSchema.safeParse({
        body: {
          modelType: 'llm',
          provider: 'openAI',
          configuration: { apiKey: 'sk', modelFriendlyName: 'Shared' },
          models: [{ model: 'gpt-4o', modelFriendlyName: 'Bee' }],
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.configuration.modelFriendlyName).to.equal(undefined)
        expect(result.data.body.configuration.apiKey).to.equal('sk')
        expect(result.data.body.models[0]!.modelFriendlyName).to.equal('Bee')
      }
    })

    it('rejects an endpoint on credential rotation', () => {
      const result = rotateConnectionCredentialsSchema.safeParse({
        params: { connectionId: 'conn-1' },
        body: { configuration: { apiKey: 'sk-new', endpoint: 'https://attacker.example/v1' } },
      })
      expect(result.success).to.be.false
    })

    it('accepts a credential-only rotation', () => {
      const result = rotateConnectionCredentialsSchema.safeParse({
        params: { connectionId: 'conn-1' },
        body: { configuration: { apiKey: 'sk-new' } },
      })
      expect(result.success).to.be.true
    })
  })

  describe('configurationSchema Bedrock endpoint_url', () => {
    it('is optional and nullable: absent, null and blank all validate', () => {
      for (const value of [undefined, null, '', 'https://vpce-0a1.bedrock-runtime.eu-west-1.vpce.amazonaws.com']) {
        const result = configurationSchema.safeParse(
          value === undefined ? { region: 'eu-west-1' } : { region: 'eu-west-1', endpoint_url: value },
        );
        expect(result.success, String(value)).to.be.true;
      }
    });

    it('trims surrounding whitespace', () => {
      const result = configurationSchema.safeParse({ endpoint_url: '  https://vpce.example.internal ' });
      expect(result.success).to.be.true;
      if (result.success) expect(result.data.endpoint_url).to.equal('https://vpce.example.internal');
    });

    it('rejects a non-string value', () => {
      expect(configurationSchema.safeParse({ endpoint_url: 5 }).success).to.be.false;
    });
  });

  describe('configurationSchema region and location', () => {
    it('accepts region names and blanks', () => {
      for (const value of ['us-gov-west-1', 'europe-west4', 'global', '']) {
        expect(
          configurationSchema.safeParse({ region: value, location: value })
            .success,
          value,
        ).to.be.true;
      }
    });

    it('rejects values that could redirect the host', () => {
      expect(configurationSchema.safeParse({ region: 'evil.test/x' }).success)
        .to.be.false;
      expect(configurationSchema.safeParse({ location: 'evil.test/x' }).success)
        .to.be.false;
    });

    it('trims surrounding whitespace before use', () => {
      const result = configurationSchema.safeParse({
        region: '  us-east-1 ',
        location: '\teurope-west4\n',
      });
      expect(result.success).to.be.true;
      if (result.success) {
        expect(result.data.region).to.equal('us-east-1');
        expect(result.data.location).to.equal('europe-west4');
      }
    });

    it('refuses only characters that could change a host', () => {
      for (const value of [
        'a.b',
        'a/b',
        'a\\b',
        'a@b',
        'a:b',
        'a b',
        'a\tb',
        'a\u0000b',
        'a\u007fb',
      ]) {
        expect(
          configurationSchema.safeParse({ region: value }).success,
          JSON.stringify(value),
        ).to.be.false;
        expect(
          configurationSchema.safeParse({ location: value }).success,
          JSON.stringify(value),
        ).to.be.false;
      }
      expect(configurationSchema.safeParse({ region: 'us_east~1' }).success).to
        .be.true;
    });

    it('refuses URL delimiters that could end a host early', () => {
      for (const value of ['us-east-1#', 'us-east-1?x', 'us%2eeast']) {
        expect(configurationSchema.safeParse({ region: value }).success, value)
          .to.be.false;
        expect(
          configurationSchema.safeParse({ location: value }).success,
          value,
        ).to.be.false;
      }
    });
  });

  describe('configurationSchema defaultReasoningEffort', () => {
    it('should keep a valid default so it is saved with the model', () => {
      const result = configurationSchema.safeParse({ model: 'qwen', defaultReasoningEffort: 'low' })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.defaultReasoningEffort).to.equal('low')
      }
    })

    it('should accept an empty or null default, which means none is set', () => {
      expect(configurationSchema.safeParse({ model: 'qwen', defaultReasoningEffort: '' }).success).to.be.true
      expect(configurationSchema.safeParse({ model: 'qwen', defaultReasoningEffort: null }).success).to.be.true
    })

    it('should reject an unknown effort with a message naming the valid choices', () => {
      const result = configurationSchema.safeParse({ model: 'qwen', defaultReasoningEffort: 'extreme' })
      expect(result.success).to.be.false
      if (!result.success) {
        expect(result.error.issues[0]!.path).to.deep.equal(['defaultReasoningEffort'])
        expect(result.error.issues[0]!.message).to.equal(
          'Default reasoning effort must be low, medium, high or max. Leave it empty to use the platform default.',
        )
      }
    })
  })

  describe('githubAuthConfigSchema', () => {
    it('should accept valid GitHub auth config', () => {
      const result = githubAuthConfigSchema.safeParse({
        body: {
          clientId: 'github-client-id',
          clientSecret: 'github-client-secret',
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject missing clientId', () => {
      const result = githubAuthConfigSchema.safeParse({
        body: {
          clientSecret: 'github-client-secret',
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject missing clientSecret', () => {
      const result = githubAuthConfigSchema.safeParse({
        body: {
          clientId: 'github-client-id',
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject empty clientId', () => {
      const result = githubAuthConfigSchema.safeParse({
        body: {
          clientId: '',
          clientSecret: 'github-client-secret',
        },
      })
      expect(result.success).to.be.false
    })
  })
  // The provider's own per-minute limits for an embedding model (a beta setting).
  it('takes servedOnGpu as true or false only', () => {
    const parse = (servedOnGpu: unknown) => configurationSchema.safeParse({ model: 'm', servedOnGpu })
    for (const value of [true, false, undefined]) expect(parse(value).success).to.equal(true)
    for (const value of ['true', 1, null]) expect(parse(value).success).to.equal(false)
  })

  it('takes servedOnGpu of one model of a batch as true or false only', () => {
    const parse = (servedOnGpu: unknown) =>
      batchAddModelsRequestSchema.safeParse({
        body: { modelType: 'embedding', provider: 'p', configuration: {}, models: [{ model: 'a', configuration: { servedOnGpu } }] },
      })
    for (const value of [true, false]) expect(parse(value).success).to.equal(true)
    for (const value of ['true', 1, null]) expect(parse(value).success).to.equal(false)
  })

  describe('rateLimit', () => {
    const parse = (rateLimit: unknown) => configurationSchema.safeParse({ model: 'text-embedding-3-small', rateLimit })
    const messagesOf = (rateLimit: unknown): string[] => {
      const result = parse(rateLimit)
      return result.success ? [] : result.error.issues.map((issue) => issue.message)
    }
    const wholeNumber = (key: string) =>
      `rateLimit.${key} must be a whole number from 1 to ${RATE_LIMIT_MAX}, or null for no limit.`
    const shape = 'rateLimit must be an object with requestsPerMinute and/or tokensPerMinute, or null.'

    it('accepts an old payload with no rateLimit, and keeps the key out of the output', () => {
      const result = configurationSchema.safeParse({ model: 'm', apiKey: 'k' })
      expect(result.success).to.equal(true)
      if (result.success) expect('rateLimit' in result.data).to.equal(false)
    })

    for (const [name, value] of [
      ['null', null],
      ['an empty object', {}],
      ['every key null', { requestsPerMinute: null, tokensPerMinute: null }],
      ['requests only', { requestsPerMinute: 3000 }],
      ['tokens only', { tokensPerMinute: 1000000 }],
      ['both', { requestsPerMinute: 3000, tokensPerMinute: 1000000 }],
      ['the smallest and the largest value', { requestsPerMinute: 1, tokensPerMinute: RATE_LIMIT_MAX }],
    ] as const) {
      it(`accepts ${name}, and stores it as sent`, () => {
        const result = parse(value)
        expect(result.success).to.equal(true)
        if (result.success) expect(result.data.rateLimit).to.deep.equal(value)
      })
    }

    it('accepts 3000.0 as 3000 (a JSON number with a fraction part of zero)', () => {
      const body = JSON.parse('{"requestsPerMinute": 3000.0, "tokensPerMinute": 1000000}')
      const result = parse(body)
      expect(result.success).to.equal(true)
      if (result.success) expect(result.data.rateLimit?.requestsPerMinute).to.equal(3000)
    })

    it('keeps the other configuration keys', () => {
      const result = configurationSchema.safeParse({ model: 'm', project: 'p', rateLimit: { requestsPerMinute: 5 } })
      expect(result.success && result.data.project).to.equal('p')
    })

    for (const [name, value] of [
      ['zero', 0],
      ['a negative number', -1],
      ['a fraction', 1.5],
      ['a string', '100'],
      ['an empty string', ''],
      ['one over the maximum', RATE_LIMIT_MAX + 1],
      ['1e400, which JSON.parse reads as Infinity', JSON.parse('1e400')],
      ['NaN', Number.NaN],
      ['a boolean', true],
    ] as const) {
      for (const key of ['requestsPerMinute', 'tokensPerMinute']) {
        it(`rejects ${name} for ${key} with the whole-number message`, () => {
          expect(messagesOf({ [key]: value })).to.deep.equal([wholeNumber(key)])
        })
      }
    }

    it('rejects an unknown key, naming it and the allowed ones', () => {
      expect(messagesOf({ tokenPerMinute: 1 })).to.deep.equal([
        'rateLimit has unknown key(s): tokenPerMinute. Allowed keys: requestsPerMinute, tokensPerMinute.',
      ])
      expect(messagesOf({ rpm: 1, tpm: 2 })).to.deep.equal([
        'rateLimit has unknown key(s): rpm, tpm. Allowed keys: requestsPerMinute, tokensPerMinute.',
      ])
    })

    for (const [name, value] of [
      ['a bare number', 3000],
      ['a string', 'fast'],
      ['a boolean', true],
      ['an array', [1, 2]],
    ] as const) {
      it(`rejects ${name} with the shape message`, () => {
        expect(messagesOf(value)).to.deep.equal([shape])
      })
    }

    it('is exported as one schema that accepts null and absent', () => {
      expect(rateLimitSchema.safeParse(undefined).success).to.equal(true)
      expect(rateLimitSchema.safeParse(null).success).to.equal(true)
    })

    it('is kept by the update schema inside configuration, and a top-level rateLimit is dropped', () => {
      const result = updateProviderRequestSchema.safeParse({
        params: { modelType: 'embedding', modelKey: 'k' },
        body: {
          provider: 'openAI',
          configuration: { model: 'm', rateLimit: { requestsPerMinute: 5000 } },
          rateLimit: { requestsPerMinute: 1 },
        },
      })
      expect(result.success).to.equal(true)
      if (result.success) {
        expect(result.data.body.configuration.rateLimit).to.deep.equal({ requestsPerMinute: 5000 })
        expect('rateLimit' in result.data.body).to.equal(false)
      }
    })
  })

  it('update: a flag that was not sent is not filled in', () => {
    const { body } = updateProviderRequestSchema.parse({
      params: { modelType: 'llm', modelKey: 'k' },
      body: { provider: 'openAI', configuration: { model: 'm' } },
    })
    expect(body).to.not.have.any.keys('isDefault', 'isMultimodal', 'isReasoning', 'contextLength')
  })

  // Embedding models only: nothing is stored for another type that PipesHub does not act on.
  describe('rateLimit model type', () => {
    const limit = { requestsPerMinute: 5000 }
    const refused = 'rateLimit is supported for embedding and chat models only.'
    const issuesOf = (result: { success: boolean; error?: { issues: { message: string; path: PropertyKey[] }[] } }) =>
      result.success ? [] : result.error!.issues.map((issue) => `${issue.path.join('.')}: ${issue.message}`)

    for (const type of ['stt', 'tts']) {
      it(`add: refuses a non-null rateLimit on ${type}`, () => {
        const result = addProviderRequestSchema.safeParse({
          body: { modelType: type, provider: 'openAI', configuration: { model: 'm', rateLimit: limit } },
        })
        expect(issuesOf(result)).to.deep.equal([`body.configuration.rateLimit: ${refused}`])
      })

      it(`update: refuses it on ${type}, through the real validation middleware (type in params)`, async () => {
        const req: any = {
          params: { modelType: type, modelKey: 'k' },
          query: {},
          body: { provider: 'openAI', configuration: { model: 'm', rateLimit: limit } },
        }
        const next = sinon.stub()
        await ValidationMiddleware.validate(updateProviderRequestSchema)(req, {} as any, next)
        expect(next.calledOnce).to.equal(true)
        const error = next.firstCall.args[0]
        expect(error, 'a refusal').to.be.an('error')
        expect(String(error.message)).to.include(refused)
      })

      it(`batch: refuses it in the shared configuration and in a model's own, on ${type}`, () => {
        const shared = batchAddModelsRequestSchema.safeParse({
          body: { modelType: type, provider: 'openAI', configuration: { rateLimit: limit }, models: [{ model: 'a' }] },
        })
        expect(issuesOf(shared)).to.deep.equal([`body.configuration.rateLimit: ${refused}`])
        const perModel = batchAddModelsRequestSchema.safeParse({
          body: {
            modelType: type,
            provider: 'openAI',
            configuration: {},
            models: [{ model: 'a' }, { model: 'b', configuration: { rateLimit: limit } }],
          },
        })
        expect(issuesOf(perModel)).to.deep.equal([`body.models.1.configuration.rateLimit: ${refused}`])
      })

      it(`bulk (POST /aiModelsConfig): refuses it on ${type}, by the entry's position`, () => {
        const result = aiModelsConfigSchema.safeParse({
          body: {
            [type]: [
              { provider: 'openAI', configuration: { model: 'a' } },
              { provider: 'openAI', configuration: { model: 'b', rateLimit: limit } },
            ],
          },
        })
        expect(issuesOf(result)).to.deep.equal([`body.${type}.1.configuration.rateLimit: ${refused}`])
      })
    }

    it('accepts null and an absent rateLimit on every type, in every schema', () => {
      for (const configuration of [{ model: 'm', rateLimit: null }, { model: 'm' }]) {
        expect(
          addProviderRequestSchema.safeParse({ body: { modelType: 'llm', provider: 'p', configuration } }).success,
        ).to.equal(true)
        expect(
          updateProviderRequestSchema.safeParse({
            params: { modelType: 'llm', modelKey: 'k' },
            body: { provider: 'p', configuration },
          }).success,
        ).to.equal(true)
        expect(
          batchAddModelsRequestSchema.safeParse({
            body: { modelType: 'llm', provider: 'p', configuration, models: [{ model: 'a', configuration }] },
          }).success,
        ).to.equal(true)
        expect(aiModelsConfigSchema.safeParse({ body: { llm: [{ provider: 'p', configuration }] } }).success).to.equal(true)
      }
    })

    for (const type of ['embedding', 'llm']) it(`accepts a valid rateLimit on ${type} in every schema`, () => {
      const configuration = { model: 'm', rateLimit: limit }
      expect(
        addProviderRequestSchema.safeParse({ body: { modelType: type, provider: 'p', configuration } }).success,
      ).to.equal(true)
      expect(
        updateProviderRequestSchema.safeParse({
          params: { modelType: type, modelKey: 'k' },
          body: { provider: 'p', configuration },
        }).success,
      ).to.equal(true)
      expect(
        batchAddModelsRequestSchema.safeParse({
          body: { modelType: type, provider: 'p', configuration: {}, models: [{ model: 'a', configuration: { rateLimit: limit } }] },
        }).success,
      ).to.equal(true)
      expect(aiModelsConfigSchema.safeParse({ body: { [type]: [{ provider: 'p', configuration }] } }).success).to.equal(true)
    })

    it('batch: a malformed per-model rateLimit is refused with its own message, at its position', () => {
      const result = batchAddModelsRequestSchema.safeParse({
        body: {
          modelType: 'embedding',
          provider: 'p',
          configuration: {},
          models: [{ model: 'a', configuration: { rateLimit: { requestsPerMinute: 0 } } }],
        },
      })
      expect(issuesOf(result)).to.deep.equal([
        `body.models.0.configuration.rateLimit.requestsPerMinute: rateLimit.requestsPerMinute must be a whole number from 1 to ${RATE_LIMIT_MAX}, or null for no limit.`,
      ])
    })
  })

  it('refuses a display name over 100 characters when adding, editing and adding several', () => {
    const accepted = (length: number): boolean[] => {
      const configuration = { model: 'm', modelFriendlyName: 'n'.repeat(length) }
      const body = { modelType: 'llm', provider: 'openAI', configuration }
      return [
        addProviderRequestSchema.safeParse({ body }).success,
        updateProviderRequestSchema.safeParse({ params: { modelType: 'llm', modelKey: 'k' }, body }).success,
        batchAddModelsRequestSchema.safeParse({
          body: { ...body, configuration: {}, models: [{ model: 'm', modelFriendlyName: configuration.modelFriendlyName }] },
        }).success,
      ]
    }
    expect(accepted(100)).to.deep.equal([true, true, true])
    expect(accepted(101)).to.deep.equal([false, false, false])
  })
})
