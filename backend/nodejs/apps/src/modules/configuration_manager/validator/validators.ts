import { z } from 'zod';
import {
  AI_MODEL_TYPES,
  HEALTH_CHECKED_MODEL_TYPES,
  googleWorkspaceTypes,
  storageTypes,
} from '../constants/constants';
import { REASONING_EFFORT_VALUES } from '../../enterprise_search/constants/constants';
import {
  resolveS3Credentials,
  S3_PARTIAL_CREDENTIALS_MESSAGE,
} from '../../storage/utils/s3-credentials.util';
import { canSearch } from '../types/web-search.types';
import { CONFIG_SECRET_PLACEHOLDER } from '../utils/maskConfigSecrets';
import { normalizeSmtpHost } from '../../mail/utils/smtp-host';
import {
  LOCAL_MOUNT_NAME_RULE,
  isValidLocalMountName,
} from '../../storage/utils/local-mount-name';
import {
  AZURE_IDENTITY_ENDPOINT_MESSAGE,
  isAzureIdentityEndpoint,
} from '../../storage/utils/azure-identity.util';
import {
  GCS_APPLICATION_DEFAULT,
  GCS_AUTH_METHODS,
  GCS_KEY_INVALID_MESSAGE,
  parseServiceAccountKey,
} from '../../storage/utils/gcs-client.util';
import { messageWhenMissing } from '../../../libs/utils/validation.utils';
import {
  guidCheck,
  integerCheck,
  urlCheck,
  webUrlCheck,
} from '../../../libs/utils/zod-formats';
import {
  DATA_RETENTION_BOUNDS,
  DATA_RETENTION_KEYS,
  DataRetentionKey,
  JANITOR_TASK_NAME,
  isKnownJanitorTask,
} from '../../../libs/janitor/data-retention';
import {
  customEffortProblem,
  hasTwoEfforts,
  TWO_EFFORTS_SET,
} from '../utils/reasoning-effort';

const LOCAL_MODEL =
  '"local" when calls to this model stay on this machine or a private network; its endpoint must say so';
const LOCAL_MODEL_UPDATE =
  '"local" marks the model local (its endpoint must be local); null removes the mark; left out keeps it while the endpoint stays local';

export const baseStorageSchema = z.object({
  storageType: z.enum([
    storageTypes.LOCAL,
    storageTypes.S3,
    storageTypes.AZURE_BLOB,
    storageTypes.GCS,
  ]),
});

const slackBotConfigBodySchema = z.object({
  name: z.string().trim().min(1, { message: 'Slack Bot name is required' }),
  botToken: z.string().trim().min(1, { message: 'Bot token is required' }),
  signingSecret: z.string().trim().min(1, { message: 'Signing secret is required' }),
  agentId: z.string().trim().optional().or(z.literal('')),
});

/** The placeholder stands for a stored secret: a new bot has none, so its secrets are given. */
const newBotSecret = (required: string): z.ZodType<string, string> =>
  z
    .string()
    .trim()
    .min(1, required)
    .refine(
      (secret) => secret !== CONFIG_SECRET_PLACEHOLDER,
      'Enter the real value: a new Slack Bot has no saved one to keep',
    );

export const s3ConfigSchema = baseStorageSchema.extend({
  storageType: z.literal(storageTypes.S3),
  // Optional: omit both to use the EC2/ECS IAM role via the AWS default
  // credential provider chain instead of explicit IAM user credentials.
  s3AccessKeyId: z.string().optional(),
  s3SecretAccessKey: z.string().optional(),
  s3Region: z.string().min(1, { message: 'S3 region is required' }),
  s3BucketName: z.string().min(1, { message: 'S3 bucket name is required' }),
});

// The credential pair is atomic: half a pair would silently authenticate with
// the IAM role instead of the operator's IAM user.
const refineS3CredentialPair = (
  data: { s3AccessKeyId?: string; s3SecretAccessKey?: string },
  ctx: z.RefinementCtx,
): void => {
  const resolved = resolveS3Credentials({
    accessKeyId: data.s3AccessKeyId,
    secretAccessKey: data.s3SecretAccessKey,
  });
  if (resolved.kind !== 'partial') return;
  ctx.addIssue({
    code: 'custom',
    message: S3_PARTIAL_CREDENTIALS_MESSAGE,
    path: [
      resolved.missingField === 'accessKeyId'
        ? 's3AccessKeyId'
        : 's3SecretAccessKey',
    ],
  });
};

export const s3ConfigSchemaRefined =
  s3ConfigSchema.superRefine(refineS3CredentialPair);

const isS3Config = (data: {
  storageType: string;
}): data is z.infer<typeof s3ConfigSchema> =>
  data.storageType === storageTypes.S3;

export const azureBlobConfigSchema = baseStorageSchema.extend({
  storageType: z.literal(storageTypes.AZURE_BLOB),
  // Option 1: Connection string approach
  azureBlobConnectionString: z.string().optional(),
  // Option 2: Individual parameter approach
  endpointProtocol: z.enum(['http', 'https']).optional().default('https'),
  accountName: z
    .string()
    .min(1, { message: 'Azure account name is required' })
    .optional(),
  accountKey: z
    .string()
    .min(1, { message: 'Azure account key is required' })
    .optional(),
  endpointSuffix: z
    .string()
    .min(1, { message: 'Azure endpoint suffix is required' })
    .optional()
    .default('core.windows.net'),
  containerName: z
    .string()
    .min(1, { message: 'Azure container name is required' }),
  // 'identity' signs in with a workload or managed identity and takes no key. Absent means a key.
  azureAuthMethod: z.enum(['identity', 'accountKey']).optional(),
});

export const azureBlobConfigSchemaRefined = azureBlobConfigSchema.superRefine(
  (data, ctx) => {
    const refuse = (message: string, field: string): void => {
      ctx.addIssue({ code: 'custom', message, path: [field] });
    };
    if (data.azureAuthMethod === 'identity') {
      // Never both: a key left in the request would make it unclear which one is meant.
      if (data.accountKey || data.azureBlobConnectionString) {
        refuse(
          'Do not send an account key or connection string with a managed identity',
          data.accountKey ? 'accountKey' : 'azureBlobConnectionString',
        );
      } else if (!isAzureIdentityEndpoint(data)) {
        refuse(AZURE_IDENTITY_ENDPOINT_MESSAGE, 'accountName');
      }
      return;
    }
    const connectionString =
      !!data.azureBlobConnectionString && !!data.containerName;
    const accountKey = !!(
      data.accountName &&
      data.accountKey &&
      data.containerName
    );
    if (!connectionString && !accountKey) {
      refuse(
        'Enter an Azure connection string, or an account name and an account key',
        'azureBlobConnectionString',
      );
    }
  },
);

export const gcsConfigSchema = baseStorageSchema.extend({
  storageType: z.literal(storageTypes.GCS),
  gcsBucketName: z.string().regex(/^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$/, {
    error: 'Enter a Google Cloud Storage bucket name',
  }),
  // Required, with no default: using this server's own identity is always an explicit choice.
  gcsAuthMethod: z.enum(GCS_AUTH_METHODS),
  gcsServiceAccountKey: z.string().optional(),
});

const refineGcsKey = (
  data: z.infer<typeof gcsConfigSchema>,
  ctx: z.RefinementCtx,
): void => {
  const key = data.gcsServiceAccountKey;
  let message: string | null = null;
  if (data.gcsAuthMethod === GCS_APPLICATION_DEFAULT) {
    if (key) {
      message =
        'Do not send a service account key with application default credentials';
    }
  } else if (
    key !== CONFIG_SECRET_PLACEHOLDER &&
    !parseServiceAccountKey(key ?? '')
  ) {
    message = GCS_KEY_INVALID_MESSAGE;
  }
  if (message) {
    ctx.addIssue({ code: 'custom', message, path: ['gcsServiceAccountKey'] });
  }
};

export const localConfigSchema = baseStorageSchema.extend({
  storageType: z.literal(storageTypes.LOCAL),
  mountName: z
    .string()
    .refine((name) => isValidLocalMountName(name), {
      error: LOCAL_MOUNT_NAME_RULE,
    })
    .optional(),
  baseUrl: z.string().check(urlCheck()).optional(),
});

export const storageValidationSchema = z.object({
  body: z
    .discriminatedUnion('storageType', [
      s3ConfigSchema,
      azureBlobConfigSchemaRefined,
      gcsConfigSchema,
      localConfigSchema,
    ])
    .superRefine((data, ctx) => {
      if (isS3Config(data)) {
        refineS3CredentialPair(data, ctx);
      }
      if (data.storageType === storageTypes.GCS) {
        refineGcsKey(data as z.infer<typeof gcsConfigSchema>, ctx);
      }
    }),
});

/** `name@host` or `Display Name <name@host>`, as a From header takes it; the host may be a local name. */
const isSender = (value: string): boolean =>
  /^(?:[^<>]*<[^\s@<>]+@[^\s@<>]+>|[^\s@<>]+@[^\s@<>]+)$/.test(value.trim());

export const smtpConfigSchema = z.object({
  body: z
    .object({
      host: z.string().trim().min(1, { message: 'SMTP host is required' }),
      port: z
        .number()
        .min(1, 'SMTP port is required')
        .max(65535, 'SMTP port must be 65535 or lower')
        .check(integerCheck('SMTP port must be a whole number')),
      username: z.string().optional(),
      password: z.string().optional(),
      // The settings form sends the placeholder back for an unchanged sender.
      fromEmail: z
        .string()
        .min(1, 'SMTP from is required')
        .refine(
          (from) =>
            from === '' || from === CONFIG_SECRET_PLACEHOLDER || isSender(from),
          'SMTP from must be an email address',
        ),
    })
    .transform((body, ctx) => {
      // The settings form sends the placeholder back for an unchanged host;
      // the handler restores the stored one.
      if (body.host === CONFIG_SECRET_PLACEHOLDER) {
        return body;
      }
      const result = normalizeSmtpHost(body.host, body.port);
      if ('error' in result) {
        ctx.addIssue({ code: 'custom', path: ['host'], message: result.error });
        return z.NEVER;
      }
      return { ...body, host: result.host };
    }),
});

export const smtpEnabledSchema = z.object({
  body: z.object({
    enabled: z.boolean(),
  }),
});

/** A certificate's base64 body: no PEM markers, line breaks or whitespace. */
export const cleanCertificate = (certificate: string): string =>
  certificate
    .replace(/\\n/g, '')
    .replace(/\s+/g, '')
    .replace(/\\/g, '')
    .replace(/-----BEGINCERTIFICATE-----/g, '')
    .replace(/-----ENDCERTIFICATE-----/g, '')
    .trim();

// An empty value is refused by `min`, as it always was; the check after it is for one that only looks filled in.
const filled = (
  message: string,
  content: (value: string) => string,
): z.ZodString =>
  z
    .string()
    .min(1, { error: message })
    .refine((value) => value === '' || content(value) !== '', {
      error: message,
    });

/** A certificate with something between its markers. */
export const certificateText = (message: string): z.ZodString =>
  filled(message, cleanCertificate);

/** A value that is more than spaces, stored as sent. */
export const requiredText = (message: string): z.ZodString =>
  filled(message, (value) => value.trim());

// Blank means the same as left out: the sign-in address is built from this value.
const microsoftTenantIdSchema = z
  .string()
  .default('common')
  .transform((id) => id.trim() || 'common');

export const azureAdConfigSchema = z.object({
  body: z.object({
    clientId: requiredText('Azure client ID is required'),
    tenantId: microsoftTenantIdSchema,
    // Left out: the stored choice stays, and a new configuration has it off.
    enableJit: z.boolean().optional(),
  }),
});

export const googleAuthConfigSchema = z.object({
  body: z.object({
    clientId: requiredText('Google client ID is required'),
    enableJit: z.boolean().optional(),
  }),
});

export const githubAuthConfigSchema = z.object({
  body: z.object({
    clientId: requiredText('GitHub client ID is required'),
    clientSecret: z.string().min(1, { message: 'GitHub client secret is required' }),
  }),
});

export const microsoftConfigSchema = z.object({
  clientId: z.string().min(1, { message: 'Microsoft client ID is required' }),
  tenantId: microsoftTenantIdSchema,
  enableJit: z.boolean().optional().default(false),
});

export const mongoDBConfigSchema = z.object({
  body: z.object({
    uri: z.string().check(urlCheck()),
  }),
});

export const arangoDBConfigSchema = z.object({
  body: z.object({
    url: z.string().check(urlCheck()),
    username: z.string().optional(),
    password: z.string().optional(),
  }),
});

// Unified database configuration schema
export const dbConfigSchema = z.object({
  body: z
    .object({
      mongodb: mongoDBConfigSchema.optional(),
      arangodb: arangoDBConfigSchema.optional(),
    })
    .refine(
      (data) => {
        // Count how many database configs are provided
        const configCount = [data.mongodb, data.arangodb].filter(
          Boolean,
        ).length;

        // Ensure at least one database configuration is provided
        return configCount >= 1;
      },
      {
        message:
          "At least one database configuration must be provided: 'mongodb' and/or 'arangodb'",
        path: ['body'],
      },
    ),
});

export const redisConfigSchema = z.object({
  body: z.object({
    host: z.string().min(1, { message: 'Redis host is required' }),
    port: z.number().min(1, { message: 'Redis port is required' }),
    password: z.string().optional(),
    tls: z.boolean().optional(),
  }),
});

export const qdrantConfigSchema = z.object({
  body: z.object({
    host: z.string().min(1, { message: 'Qdrant host is required' }),
    port: z.number().min(1, { message: 'Qdrant Port is required' }),
    grpcPort: z.number().optional(),
    apiKey: z.string().optional(),
  }),
});

const retentionValue = (key: DataRetentionKey): z.ZodOptional<z.ZodNumber> => {
  const [low, high] = DATA_RETENTION_BOUNDS[key];
  return z.number().int().min(low).max(high).optional();
};

const cleanupSwitch = z
  .object({ enabled: z.boolean().optional(), dryRun: z.boolean().optional() })
  .strict()
  .optional();
const deleteFraction = z.number().min(0).max(1).optional();

/** The shared `dataRetention` keys; an edition builds its own strict object from this shape plus its keys. */
export const dataRetentionShape = {
  fullSyncDelete: z
    .object({
      enabled: z.boolean().optional(),
      dryRun: z.boolean().optional(),
      maxDeleteFraction: deleteFraction,
      minDeletesForValve: z.number().int().min(0).max(1_000_000).optional(),
      maxDeleteFractionAfterScopeChange: deleteFraction,
    })
    .strict()
    .optional(),
  indexingOffDeindex: cleanupSwitch,
  perUserDisconnectDelete: cleanupSwitch,
  vendorRevoke: z
    .object({ enabled: z.boolean().optional() })
    .strict()
    .optional(),
  ...(Object.fromEntries(
    DATA_RETENTION_KEYS.map((key) => [key, retentionValue(key)]),
  ) as Record<DataRetentionKey, ReturnType<typeof retentionValue>>),
  tasks: z
    .record(
      // A misspelt name would be stored and never read: refused instead.
      z
        .string()
        .regex(JANITOR_TASK_NAME)
        .refine(isKnownJanitorTask, { message: 'Unknown janitor task' }),
      z
        .object({
          enabled: z.boolean().optional(),
          dryRun: z.boolean().optional(),
          includePreexisting: z.boolean().optional(),
          legacyStubUsers: z.boolean().optional(),
        })
        .strict(),
    )
    .optional(),
};

export const dataRetentionSchema = z
  .object(dataRetentionShape)
  .strict()
  .describe(
    'How long leftover data is kept, and per-task janitor switches; replaces the stored value as a whole, except tasks, which merge by task name (a task sent as {} is back on its defaults)',
  );

// Platform settings schema (feature flags and upload limits)
export const platformSettingsSchema = z.object({
  body: z.object({
    dataRetention: dataRetentionSchema.optional(),
    fileUploadMaxSizeBytes: z
      .number()
      .check(integerCheck())
      .positive()
      .max(1024 * 1024 * 1024, { message: 'Max 1GB per file' }) // safety upper bound
      .optional()
      .describe(
        'Max per-file upload size in bytes; when omitted the stored value is kept',
      ),
    featureFlags: z
      .record(z.string(), z.boolean())
      .default({})
      .describe(
        'Flags the admin changed, e.g. { ENABLE_MCP: true }: a flag set to its release default follows that default; flags not sent keep their stored choice',
      ),
    notices: z
      .object({
        durableAgentDefault: z
          .enum(['adopted', 'kept', 'dismissed'])
          .optional(),
      })
      .strict()
      .optional()
      .describe("The admin's answer to a one-time notice (UX1)"),
    expected: z
      .object({
        featureFlags: z.record(z.string(), z.boolean()).optional(),
        fileUploadMaxSizeBytes: z.number().int().positive().optional(),
        responseLanguage: z.string().trim().max(64).optional(),
      })
      .strict()
      .optional()
      .describe(
        'What the admin saw for each setting it sends (UX2): a setting someone else changed since is refused 409 labs_changed instead of overwritten',
      ),
    agentHarness: z
      .object({
        modelFamilies: z
          .array(
            z
              .string()
              .trim()
              .toLowerCase()
              .regex(/^[a-z0-9][a-z0-9_.-]{0,63}$/),
          )
          .max(64)
          .nullable(),
      })
      .strict()
      .optional()
      .describe(
        'Durable agent harness rollout; modelFamilies null allows every model family',
      ),
    responseLanguage: z
      .string()
      .trim()
      .max(64)
      .optional()
      .describe(
        'Language agents answer in, e.g. "Hindi"; empty clears it, left out keeps the stored value',
      ),
  }),
});



export const createSlackBotConfigSchema = z.object({
  body: slackBotConfigBodySchema.extend({
    botToken: newBotSecret('Bot token is required'),
    signingSecret: newBotSecret('Signing secret is required'),
  }),
});

export const updateSlackBotConfigSchema = z.object({
  params: z.object({
    configId: z.string().min(1, { message: 'Config ID is required' }),
  }),
  body: slackBotConfigBodySchema,
});

export const deleteSlackBotConfigSchema = z.object({
  params: z.object({
    configId: z.string().min(1, { message: 'Config ID is required' }),
  }),
});

export const kafkaConfigSchema = z.object({
  body: z.object({
    brokers: z.array(z.string().check(urlCheck())), // Ensures an array of valid URLs
    sasl: z
      .object({
        mechanism: z.string(),
        username: z.string(),
        password: z.string(),
      })
      .optional(),
  }),
});

export const googleWorkspaceBusinessCredentialsSchema = z.object({
  type: z.string().min(1, { message: 'Account type is required' }),
  project_id: z
    .string()
    .min(1, { message: 'Google workspace project ID is required' }),
  private_key_id: z
    .string()
    .min(1, { message: 'Google workspace private key ID is required' }),
  private_key: z
    .string()
    .min(1, { message: 'Google workspace private key is required' }),
  client_email: z
    .string()
    .min(1, { message: 'Google workspace client email is required' }),
  client_id: z
    .string()
    .min(1, { message: 'Google workspace client ID is required' }),
  auth_uri: z
    .string()
    .min(1, { message: 'Google workspace auth URI is required' }),
  token_uri: z
    .string()
    .min(1, { message: 'Google workspace token URI is required' }),
  auth_provider_x509_cert_url: z.string().min(1, {
    message: 'Google workspace auth provider X509 certificate URL is required',
  }),
  client_x509_cert_url: z.string().min(1, {
    message: 'Google workspace client X509 certificate URL is required',
  }),
  universe_domain: z
    .string()
    .min(1, { message: 'Google workspace universe domain is required' }),
});

export const googleWorkspaceIndividualCredentialsSchema = z.object({
  access_token: z
    .string()
    .min(1, { message: 'Google workspace access token is required' }),
  refresh_token: z
    .string()
    .min(1, { message: 'Google workspace refresh token is required' }),
  access_token_expiry_time: z.number().min(1, {
    message: 'Google workspace access token expiry time is required',
  }),
  refresh_token_expiry_time: z.number().optional(),
});

export const googleWorkspaceCredentialsSchema = z.object({
  body: z.object({
    userType: z.enum([
      googleWorkspaceTypes.BUSINESS,
      googleWorkspaceTypes.INDIVIDUAL,
    ]),
  }),
  files: z.record(
    z.string(),
    z
      .any()
      .refine(
        (file) => file.mimetype === 'application/json',
        'All configuration files must be JSON files',
      ),
  ),
});
export const googleWorkspaceConfigSchema = z.object({
  body: z.object({
    clientId: z.string().min(1, { message: 'Google client ID is required' }),
    clientSecret: z
      .string()
      .min(1, { message: 'Google client Secret is required' }),
    enableRealTimeUpdates: z.union([z.boolean(), z.string()]).optional(),
    topicName: z.string().optional(),
  }),
});

export const atlassianCredentialsSchema = z.object({
  body: z.object({
    clientId: z.string().min(1, { message: 'Atlassian client ID is required' }),
    clientSecret: z.string().min(1, { message: 'Atlassian client Secret is required' }),
  }),
});

// zod 3 worded a missing value this way; any other wrong value keeps the stock text.
const adminConsentSchema = z.literal(
  true,
  messageWhenMissing('Has Admin Consent must be true'),
);

export const microsoftConnectorCredentialsSchema = z.object({
  body: z.object({
    clientId: z.string().min(1, { message: 'Client ID is required' }),
    clientSecret: z.string().min(1, { message: 'Client Secret is required' }),
    tenantId: z.string().min(1, { message: 'Tenant ID is required' }),
    hasAdminConsent: adminConsentSchema,
  }),
});

export const sharepointCredentialsSchema = z.object({
  body: z
    .object({
      clientId: z.string().min(1, { message: 'Client ID is required' }),
      clientSecret: z.string().min(1, { message: 'Client Secret is required' }),
    tenantId: z.string().min(1, { message: 'Tenant ID is required' }),
      sharepointDomain: z.string().min(1, { message: 'SharePoint Domain is required' }),
    hasAdminConsent: adminConsentSchema,
  }),
});

export const onedriveCredentialsSchema = microsoftConnectorCredentialsSchema;



// export const aiModelsConfigSchema = z.object({
//   body: z
//     .object({
//       ocr: z.array(z.record(z.any())).optional(),
//       embedding: z.array(z.record(z.any())).optional(),
//       slm: z.array(z.record(z.any())).optional(),
//       llm: z.array(z.record(z.any())).optional(),
//       reasoning: z.array(z.record(z.any())).optional(),
//       multiModal: z.array(z.record(z.any())).optional(),
//     })
//     .strict({
//       message:
//         'ai models can be ocr, embedding, llm, slm, reasoning, multimodal',
//     })
//     .refine(
//       (data) => {
//         // Ensure at least one field is present and non-empty
//         return Object.values(data).some(
//           (value) => Array.isArray(value) && value.length > 0,
//         );
//       },
//       {
//         message: 'At least one AI model type must be configured',
//       },
//     ),
// });

const WEB_ADDRESS_RULE =
  'Enter a web address that starts with http:// or https://';

export const urlSchema = z.object({
  body: z.object({
    url: z.string().check(webUrlCheck(WEB_ADDRESS_RULE)),
  }),
});

export const publicUrlSchema = z.object({
  body: z.object({
    frontendUrl: z.string().check(webUrlCheck(WEB_ADDRESS_RULE)).optional(),
    connectorUrl: z.string().check(webUrlCheck(WEB_ADDRESS_RULE)).optional(),
  }),
});

// Enum definitions. `AI_MODEL_TYPES` is the single list; Zod wants a mutable tuple.
export const modelType = z.enum(
  AI_MODEL_TYPES as unknown as [AIModelTypeName, ...AIModelTypeName[]],
);

type AIModelTypeName = (typeof AI_MODEL_TYPES)[number];

// Stored models of the other types stay readable and deletable; adding or
// editing one would only reach a health check that refuses the type.
const savableModelType = z.enum(
  HEALTH_CHECKED_MODEL_TYPES as unknown as [
    AIModelTypeName,
    ...AIModelTypeName[],
  ],
);

// Provider validation is now dynamic — the Python backend registry is the
// source of truth.  We only enforce that a non-empty string is provided.
export const providerType = z.string().min(1, 'Provider is required');

// Model Configuration schema
//
// Provider-specific configuration fields (e.g. Vertex AI's `project`,
// `location`, `serviceAccountJson`; future Bedrock / Anthropic / etc. keys) are
// declared in the Python registry (`backend/python/app/config/ai_models/providers`),
// which is the source of truth — mirroring the `providerType` comment above.
// We therefore `.loose()` so any unknown keys survive validation and reach
// the Python backend; stripping them silently would otherwise produce confusing
// downstream errors like "Vertex AI requires a service account JSON" even when
// the user uploaded one.
//
// Blank is allowed; the value is placed in a hostname, so nothing that could change the host.
// The provider's own limit for one embedding model on one credential, as the
// provider's dashboard shows it. Strict, so a misspelt key is a 400 rather than a
// limit that is stored and silently ignored. Null or absent means no limit.
export const RATE_LIMIT_MAX = 1_000_000_000;

const rateLimitValue = (
  key: 'requestsPerMinute' | 'tokensPerMinute',
): z.ZodOptional<z.ZodNullable<z.ZodNumber>> => {
  const error = `rateLimit.${key} must be a whole number from 1 to ${RATE_LIMIT_MAX}, or null for no limit.`;
  return z
    .number({ error })
    .int({ error })
    .min(1, { error })
    .max(RATE_LIMIT_MAX, { error })
    .nullable()
    .optional();
};

export const rateLimitSchema = z
  .strictObject(
    {
      requestsPerMinute: rateLimitValue('requestsPerMinute'),
      tokensPerMinute: rateLimitValue('tokensPerMinute'),
    },
    {
      error: (issue) =>
        issue.code === 'unrecognized_keys'
          ? `rateLimit has unknown key(s): ${issue.keys.join(', ')}. Allowed keys: requestsPerMinute, tokensPerMinute.`
          : 'rateLimit must be an object with requestsPerMinute and/or tokensPerMinute, or null.',
    },
  )
  .nullable()
  .optional();

export const RATE_LIMIT_MODEL_TYPE_MESSAGE =
  'rateLimit is supported for embedding models only.';

/** Adds an issue at `path` when a non-embedding model carries a non-null `rateLimit`. */
const refuseRateLimitUnlessEmbedding = (
  type: string | undefined,
  configuration: unknown,
  ctx: z.RefinementCtx,
  path: (string | number)[],
): void => {
  if (
    type === 'embedding' ||
    !configuration ||
    typeof configuration !== 'object'
  )
    return;
  const limit = (configuration as Record<string, unknown>).rateLimit;
  if (limit !== undefined && limit !== null) {
    ctx.addIssue({
      code: 'custom',
      message: RATE_LIMIT_MODEL_TYPE_MESSAGE,
      path: [...path, 'rateLimit'],
    });
  }
};

export const MODEL_FRIENDLY_NAME_MAX = 100;
const modelFriendlyNameSchema = z
  .string()
  .max(
    MODEL_FRIENDLY_NAME_MAX,
    `The display name can have at most ${MODEL_FRIENDLY_NAME_MAX} characters.`,
  );

const PROVIDER_REGION_PATTERN = /^[^./\\@:#?%\s\p{Cc}]*$/u;
const customReasoningEffortSchema = z
  .string()
  .nullable()
  .optional()
  .superRefine((value, ctx) => {
    const message = customEffortProblem(value);
    if (message) ctx.addIssue({ code: 'custom', message });
  })
  .describe(
    'Reasoning effort sent to the provider as typed when a request does not choose one',
  );

function refuseTwoEfforts(
  configuration: Record<string, unknown>,
  ctx: z.RefinementCtx,
): void {
  if (hasTwoEfforts(configuration)) {
    ctx.addIssue({
      code: 'custom',
      message: TWO_EFFORTS_SET,
      path: ['customReasoningEffort'],
    });
  }
}

export const configurationSchema = z.object({
    model: z
      .string()
      .optional()
      .describe(
        "Model name(s) - can be comma-separated for multiple models (e.g., 'gpt-5.6-luna, gpt-5.6-terra')",
      ),
    modelFriendlyName: modelFriendlyNameSchema
      .optional()
      .describe(
        'Friendly name for the model (only allowed when model contains a single model name, not comma-separated)',
      ),
    apiKey: z.string().optional().describe('API key for the model'),
    endpoint: z.string().optional().describe('Endpoint URL for the model'),
  organizationId: z.string().optional().describe("Organization ID"),
    deploymentName: z.string().optional().describe('Azure deployment name'),
    provider: z.string().optional().describe('Provider name'),
    awsAccessKeyId: z.string().optional().describe('AWS access key ID'),
    // eslint-disable-next-line prettier/prettier -- matches the unformatted schema around it; formatting it alone would mis-indent the block
    endpoint_url: z.string().trim().nullable().optional().describe('Private endpoint for Bedrock runtime (for example an interface VPC endpoint); empty or null uses the regional endpoint'),
  awsAccessSecretKey: z.string().optional().describe("AWS secret access key"),
  region: z.string().trim().regex(PROVIDER_REGION_PATTERN, { message: 'Region cannot contain dots, slashes, colons, @, #, ?, % or spaces' }).optional().describe("AWS region"),
    // eslint-disable-next-line prettier/prettier -- matches the unformatted schema around it; formatting it alone would mis-indent the block
  location: z.string().trim().regex(PROVIDER_REGION_PATTERN, { message: 'Location cannot contain dots, slashes, colons, @, #, ?, % or spaces' }).optional().describe("Provider location"),
  model_kwargs: z.record(z.string(), z.any()).optional().describe("Additional model kwargs"),
    rateLimit: rateLimitSchema.describe(
      'Provider rate limit for this embedding model',
    ),
    servedOnGpu: z
      .boolean()
      .optional()
      .describe('The embedding server the admin runs has a GPU'),
    encode_kwargs: z
      .record(z.string(), z.any())
      .optional()
      .describe('Additional encoding kwargs'),
    cache_folder: z.string().optional().describe('Cache folder for models'),
  // Python's LLM factory treats a blank value as "no default", same as absent.
  defaultReasoningEffort: z
    .string()
    .nullable()
    .optional()
    .refine(
      (value) =>
        value == null ||
        value.trim() === '' ||
        (REASONING_EFFORT_VALUES as readonly string[]).includes(value.trim()),
      {
        message:
          'Default reasoning effort must be low, medium, high or max. Leave it empty to use the platform default.',
      },
    )
    .describe('Reasoning effort used when a request does not choose one'),
    customReasoningEffort: customReasoningEffortSchema,
}).loose().superRefine(refuseTwoEfforts).refine(
  (data) => {
    // If modelFriendlyName is provided, model must be a single model (not comma-separated)
    if (data.modelFriendlyName && data.modelFriendlyName.trim() !== '') {
      if (!data.model || data.model.includes(',')) {
        return false;
      }
    }
    return true;
  },
  {
      message:
        'Model friendly name can only be set when a single model name is provided (not comma-separated)',
      path: ['modelFriendlyName'],
    },
);

// Add Provider Request schema
export const modelConfigurationSchema = z.object({
  provider: providerType,
  configuration: configurationSchema,
  isMultimodal: z.boolean().default(false).describe("Whether the model supports multimodal input"),
  isReasoning: z.boolean().default(false).describe("Whether the model supports reasoning"),
  isDefault: z.boolean().default(false).describe("Whether this should be the default model"),
  locality: z.enum(['local']).optional().describe(LOCAL_MODEL),
  contextLength: z.number().optional().nullable().describe("Context length for the model")
});

// Every model type but embedding refuses a non-null rateLimit (the bulk route's per-key element).
const nonEmbeddingModelConfigurationSchema =
  modelConfigurationSchema.superRefine((model, ctx) =>
    refuseRateLimitUnlessEmbedding(undefined, model.configuration, ctx, [
      'configuration',
    ]),
  );

export const updateProviderRequestSchema = z
  .object({
    params: z.object({
    modelType: savableModelType,
    modelKey: z.string().min(1, { message: 'Model key is required' }),
  }),
  body: z.object({
    provider: providerType,
    configuration: configurationSchema,
      // Left out, the stored value stays: no default here, or "not sent" would read as "false".
      isMultimodal: z
        .boolean()
        .optional()
        .describe('Whether the model supports multimodal input'),
      isReasoning: z
        .boolean()
        .optional()
        .describe('Whether the model supports reasoning'),
      isDefault: z
        .boolean()
        .optional()
        .describe('Whether this should be the default model'),
      locality: z
        .enum(['local'])
        .nullable()
        .optional()
        .describe(LOCAL_MODEL_UPDATE),
      contextLength: z
        .number()
        .optional()
        .nullable()
        .describe('Context length for the model'),
  }),
  })
  .superRefine((request, ctx) =>
    // The model type is in the params, the configuration in the body.
    refuseRateLimitUnlessEmbedding(
      request.params.modelType,
      request.body.configuration,
      ctx,
      ['body', 'configuration'],
    ),
  );

export const discoverModelsRequestSchema = z.object({
  body: z.object({
    provider: providerType,
    capability: z.string().optional(),
    configuration: configurationSchema.prefault({}),
    modelType: modelType.optional(),
    modelKey: z.string().optional(),
    query: z.string().optional(),
  }),
});

const batchModelSchema = z.object({
  model: z.string().min(1),
  modelFriendlyName: modelFriendlyNameSchema.optional(),
  isMultimodal: z.boolean().default(false),
  isReasoning: z.boolean().default(false),
  contextLength: z.number().optional().nullable(),
  configuration: z
    .record(z.string().max(64), z.unknown())
    .superRefine((configuration, ctx) => {
      if ('servedOnGpu' in configuration && typeof configuration.servedOnGpu !== 'boolean') {
        ctx.addIssue({
          code: 'custom',
          message: 'servedOnGpu must be true or false.',
          path: ['servedOnGpu'],
        });
      }
      const effort =
        typeof (configuration.customReasoningEffort ?? '') !== 'string'
          ? 'Custom reasoning effort must be text.'
          : (customEffortProblem(configuration.customReasoningEffort) ??
            (hasTwoEfforts(configuration) ? TWO_EFFORTS_SET : undefined));
      if (effort) {
        ctx.addIssue({
          code: 'custom',
          message: effort,
          path: ['customReasoningEffort'],
        });
      }
      if (!('rateLimit' in configuration)) return;
      const parsed = rateLimitSchema.safeParse(configuration.rateLimit);
      if (parsed.success) return;
      for (const issue of parsed.error.issues) {
        ctx.addIssue({
          code: 'custom',
          message: issue.message,
          path: ['rateLimit', ...issue.path],
        });
      }
    })
    .optional()
    .describe(
      'Non-secret configuration keys that differ for this model, applied over the shared ones',
    ),
});

/** Drop a shared friendly name before the single-model refine. Each batch model carries its own. */
const batchSharedConfigurationSchema = z.preprocess((value) => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
  if (!('modelFriendlyName' in value)) return value;
  const copy = { ...(value as Record<string, unknown>) };
  delete copy.modelFriendlyName;
  return copy;
}, configurationSchema);

export const batchAddModelsRequestSchema = z.object({
  body: z.object({
    modelType: savableModelType,
    provider: providerType,
    configuration: batchSharedConfigurationSchema,
    models: z.array(batchModelSchema).min(1).max(25),
    defaultModel: z.string().optional(),
    connectionId: z.string().check(guidCheck()).optional(),
      locality: z.enum(['local']).optional().describe(LOCAL_MODEL),
  }).superRefine((body, ctx) => {
    const seen = new Set<string>();
    for (const model of body.models) {
        if (seen.has(model.model)) {
          ctx.addIssue({
          code: 'custom',
            message: `Duplicate model id ${model.model}`,
            path: ['models'],
          });
        }
        seen.add(model.model);
      }
      refuseRateLimitUnlessEmbedding(body.modelType, body.configuration, ctx, [
        'configuration',
      ]);
      body.models.forEach((model, index) =>
        refuseRateLimitUnlessEmbedding(
          body.modelType,
          model.configuration,
          ctx,
          ['models', index, 'configuration'],
        ),
      );
    }),
});

export const rotateConnectionCredentialsSchema = z.object({
  body: z.object({
    configuration: z.object({
        apiKey: z.string().optional(),
        awsAccessKeyId: z.string().optional(),
        awsAccessSecretKey: z.string().optional(),
        serviceAccountJson: z.string().optional(),
      })
      .strict(),
  }),
  params: z.object({
    connectionId: z.string().min(1),
  }),
});

export const addProviderRequestSchema = z.object({
  body: z
    .object({
      modelType: savableModelType,
      provider: providerType,
      configuration: configurationSchema,
      isMultimodal: z
        .boolean()
        .default(false)
        .describe('Whether the model supports multimodal input'),
      isReasoning: z
        .boolean()
        .default(false)
        .describe('Whether the model supports reasoning'),
      isDefault: z
        .boolean()
        .default(false)
        .describe('Whether this should be the default model'),
      locality: z.enum(['local']).optional().describe(LOCAL_MODEL),
      contextLength: z
        .number()
        .optional()
        .nullable()
        .describe('Context length for the model'),
    })
    .superRefine((body, ctx) =>
      refuseRateLimitUnlessEmbedding(body.modelType, body.configuration, ctx, [
        'configuration',
      ]),
    ),
});

// Updated AI Models Config schema with proper typing
export const aiModelsConfigSchema = z.object({
  body: z
    .object(
      {
        ocr: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        embedding: z.array(modelConfigurationSchema).optional(),
        slm: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        llm: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        reasoning: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        multiModal: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        imageGeneration: z
          .array(nonEmbeddingModelConfigurationSchema)
          .optional(),
        tts: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        stt: z.array(nonEmbeddingModelConfigurationSchema).optional(),
        decision: z.array(nonEmbeddingModelConfigurationSchema).optional(),
      },
      {
        // Only the unknown-key issue carries this wording; every other issue
        // keeps zod's own message (as `.strict({ message })` did in zod 3).
        error: (issue) =>
          issue.code === 'unrecognized_keys'
            ? 'Valid properties for aiModels are ocr, embedding, llm, slm, reasoning, multiModal, imageGeneration, tts, stt, decision'
            : undefined,
      },
    )
    .strict()
    .refine(
      (data) => {
        // Ensure at least one field is present and non-empty
        return Object.values(data).some(
          (value) => Array.isArray(value) && value.length > 0,
        );
      },
      {
        message: 'At least one AI model type must be configured',
      },
    ),
});



export const modelTypeSchema = z.object({
  params: z.object({
    modelType,
  }),
});

export const updateDefaultModelSchema = z.object({
  params: z.object({
    modelType,
    modelKey: z.string().min(1, { message: 'Model key is required' }),
  }),
});

export const deleteProviderSchema = z.object({
  params: z.object({
    modelType,
    modelKey: z.string().min(1, { message: 'Model key is required' }),
  }),
});

// Web Search Provider Schemas
export const webSearchProviderType = z.enum([
  'duckduckgo',
  'serper',
  'tavily',
  'exa',
  'brave',
  'searxng',
  'firecrawl',
  'crawl4ai',
  'keenable',
]);

const notADefaultPageReader = (body: {
  provider: string;
  isDefault?: boolean;
}): boolean => !(body.isDefault && !canSearch(body.provider));
const PAGE_READER_DEFAULT_MESSAGE = {
  message:
    'This provider only reads pages, so it cannot be the default web search provider',
  path: ['isDefault'],
};

const isServerAddress = (value: unknown): boolean => {
  if (typeof value !== 'string' || value.length > 2048) {
    return false;
  }
  try {
    const url = new URL(value);
    return (
      (url.protocol === 'http:' || url.protocol === 'https:') &&
      !url.username &&
      !url.password
    );
  } catch {
    return false;
  }
};

export const webSearchConfigurationSchema = z
  .record(z.string(), z.any())
  .refine(
    (configuration) =>
      configuration.baseUrl === undefined ||
      isServerAddress(configuration.baseUrl),
    {
      message:
        'baseUrl must be an http(s) address of at most 2048 characters, without a user name or password',
      path: ['baseUrl'],
    },
  )
  .describe(
    'Provider-specific configuration (apiKey; baseUrl for searxng, firecrawl and crawl4ai)',
  );

export const webSearchProviderConfigSchema = z.object({
  provider: webSearchProviderType,
  configuration: webSearchConfigurationSchema,
  isDefault: z
    .boolean()
    .default(false)
    .describe('Whether this should be the default provider'),
});

export const addWebSearchProviderSchema = z.object({
  body: z
    .object({
      provider: webSearchProviderType,
      configuration: webSearchConfigurationSchema,
      isDefault: z
        .boolean()
        .default(false)
        .describe('Whether this should be the default provider'),
    })
    .refine(notADefaultPageReader, PAGE_READER_DEFAULT_MESSAGE),
});

export const updateWebSearchProviderSchema = z.object({
  params: z.object({
    providerKey: z.string().min(1, { message: 'Provider key is required' }),
  }),
  body: z
    .object({
      provider: webSearchProviderType,
      configuration: webSearchConfigurationSchema,
      isDefault: z
        .boolean()
        .default(false)
        .describe('Whether this should be the default provider'),
    })
    .refine(notADefaultPageReader, PAGE_READER_DEFAULT_MESSAGE),
});

export const deleteWebSearchProviderSchema = z.object({
  params: z.object({
    providerKey: z.string().min(1, { message: 'Provider key is required' }),
  }),
});

export const updateDefaultWebSearchProviderSchema = z.object({
  params: z.object({
    providerKey: z.string().min(1, { message: 'Provider key is required' }),
  }),
});

export const webSearchSettingsSchema = z
  .object({
    includeImages: z.boolean().optional(),
    maxImages: z.number().check(integerCheck()).min(1).max(500).optional(),
    enabled: z.boolean().optional(),
  })
  .superRefine((settings, ctx) => {
    // An enable-only update leaves the image settings as stored.
    if (
      settings.includeImages === undefined &&
      settings.enabled === undefined
    ) {
      // Same issue and message as before `enabled` existed, so a client sees no change.
      ctx.addIssue({
        code: 'invalid_type',
        expected: 'boolean',
        path: ['includeImages'],
        message: 'Include images is required.',
      });
    }
    if (settings.includeImages && settings.maxImages === undefined) {
      ctx.addIssue({
        code: 'custom',
        path: ['maxImages'],
        message: 'maxImages is required when includeImages is true',
      });
    }
  });

export const updateWebSearchSettingsSchema = z.object({
  body: webSearchSettingsSchema,
});

const identityHeaderName = z
  .string()
  .min(1)
  .max(128)
  .regex(/^[A-Za-z0-9!#$%&'*+.^_`|~-]+$/, {
    message: 'Not a valid header name',
  });

export const identityPolicyBodySchema = z
  .object({
    subjectSource: z.enum(['userId', 'email', 'idpObjectId']).default('userId'),
    includeEmail: z.boolean().default(false),
    includeDisplayName: z.boolean().default(false),
    groups: z
      .object({
        enabled: z.boolean().default(true),
        allowList: z
          .array(z.string().trim().min(1).max(256))
          .max(500)
          .default([]),
        maxForwarded: z
          .number()
          .check(integerCheck())
          .min(1)
          .max(500)
          .default(50),
      })
      .strict()
      .prefault({}),
    pseudonymize: z.boolean().default(false),
    onMissingIdentity: z.enum(['service', 'block']).default('service'),
    queryEmbeddingIdentity: z.enum(['user', 'service']).default('user'),
    serviceIdentityPrefix: z
      .string()
      .trim()
      .min(1)
      .max(64)
      .default('svc:pipeshub'),
  })
  .strict();

export const identityPolicySchema = z.object({
  body: identityPolicyBodySchema,
});

/** What a header template may name (`ALLOWED_PLACEHOLDERS` of the Python forwarding settings, which drop the rest). */
const IDENTITY_PLACEHOLDERS = [
  'SUBJECT',
  'EMAIL',
  'GROUP_IDS',
  'ORG_ID',
  'WORKLOAD',
  'REQUEST_ID',
  'CONVERSATION_ID',
  'AGENT_ID',
];
/** Headers a template never sets (`FORBIDDEN_HEADER_NAMES` there): the request's framing, destination or credential. */
const RESERVED_IDENTITY_HEADERS = new Set([
  'authorization',
  'proxy-authorization',
  'host',
  'content-length',
  'content-type',
  'content-encoding',
  'transfer-encoding',
  'connection',
  'upgrade',
  'te',
  'trailer',
  'cookie',
  'set-cookie',
  'x-api-key',
  'api-key',
]);

/** Why the forwarder would not send `template` under `name` as written, or null. */
const headerTemplateProblem = (
  name: string,
  template: string,
): string | null => {
  // The masked value of a stored template: it stays as it is.
  if (template === CONFIG_SECRET_PLACEHOLDER) return null;
  if (RESERVED_IDENTITY_HEADERS.has(name.toLowerCase()))
    return `The header ${name} is reserved and cannot be set by a template.`;
  if (/\p{Cc}/u.test(template))
    return `The template for ${name} cannot contain line breaks or control characters.`;
  const placeholder = /\{\{\s*([A-Za-z_]+)\s*\}\}/g;
  for (const [text, key = ''] of template.matchAll(placeholder)) {
    if (!IDENTITY_PLACEHOLDERS.includes(key))
      return `${text} in ${name} is not a known placeholder. Use ${IDENTITY_PLACEHOLDERS.map((p) => `{{${p}}}`).join(', ')}.`;
  }
  return template.replace(placeholder, '').includes('{{')
    ? `The template for ${name} has a placeholder that is not closed or not a name.`
    : null;
};

export const connectionIdentityForwardingSchema = z.object({
  params: z.object({ connectionId: z.string().min(1) }),
  body: z
    .object({
      enabled: z.boolean(),
      mode: z.enum(['headers', 'template', 'signedJwt']).default('headers'),
      preset: z
        .enum([
          'litellm',
          'portkey',
          'helicone',
          'cloudflare',
          'apim',
          'custom',
        ])
        .default('litellm'),
      headerTemplates: z
        .record(identityHeaderName, z.string().max(512))
        .refine((templates) => Object.keys(templates).length <= 16, {
          message: 'At most 16 header templates',
        })
        .default({}),
      jwtAudience: z.string().trim().max(256).optional(),
      serviceAuth: z.enum(['apiKey', 'jwt']).default('apiKey'),
      // Absent keeps the stored key; an empty string clears it. The request sanitiser trims every string first, so a key
      // of only spaces arrives here empty and clears the key too (the dialog sends none for a blank field).
      serviceApiKey: z.string().max(512).optional(),
    })
    .strict()
    .superRefine(({ mode, headerTemplates }, ctx) => {
      // Any other mode sends none of them, so one stored earlier must not block its save.
      if (mode !== 'template') return;
      for (const [name, template] of Object.entries(headerTemplates)) {
        const message = headerTemplateProblem(name, template);
        if (message !== null)
          ctx.addIssue({
            code: 'custom',
            message,
            path: ['headerTemplates', name],
          });
      }
    }),
});

export const identityPreviewSchema = z.object({
  body: z
    .object({
      userId: z.string().min(1).optional(),
      workload: z.string().min(1).max(64).default('chat'),
      configuration: z.record(z.string(), z.any()).default({}),
      connectionId: z.string().min(1).optional(),
    })
    .strict(),
});
