import { ConfigConflict } from '../../../libs/errors/encryption.errors';
import {
  compareAndSetConfig,
  decodeStored,
  readConfig,
} from '../../../libs/secrets/updateConfig';
import { NextFunction, Request, Response } from 'express';

import { AppConfig } from '../../tokens_manager/config/config';
import {
  AICommandOptions,
  AIServiceCommand,
} from '../../../libs/commands/ai_service/ai.service.command';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { Logger } from '../../../libs/services/logger.service';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../config/config';
import {
  aiModelRoute,
  AI_MODEL_TYPES,
  AIServiceResponse,
} from '../constants/constants';
import { configPaths } from '../paths/paths';
import { handleBackendError } from '../../../libs/errors/backend-error';
import {
  AiConfigEventProducer,
  EmbeddingModelConfiguredEvent,
  Event,
  EventType,
  LLMConfiguredEvent,
} from '../services/kafka_events.service';
import {
  AiModelsConfigRepository,
  AiModelsWriteAborted,
} from '../services/aiModelsConfig.repository';
import type { AIModelConfiguration } from '../types/ai-models.types';
import { healthCheckModel } from '../utils/ai-model-health';
import {
  IDENTITY_FORWARDING_KEYS,
  CONFIG_SECRET_PLACEHOLDER,
  connectionEndpointsDifferBody,
  isCredentialHeaderName,
  restoreCredentialTemplates,
} from '../utils/maskConfigSecrets';
import { identityPolicyBodySchema } from '../validator/validators';

const logger = Logger.getInstance({ service: 'AiGatewayIdentityController' });

const DEFAULT_POLICY = identityPolicyBodySchema.parse({});

function cipher(): EncryptionService {
  const config = loadConfigurationManagerConfig();
  return EncryptionService.getInstance(config.algorithm, config.secretKey);
}

type StoredPolicy = ReturnType<typeof identityPolicyBodySchema.parse>;

/**
 * A stored blob that cannot be decrypted or no longer matches the schema (a
 * rotated secret key, say) is reported as damaged. Answering the default would
 * show the admin a looser policy than the one they saved, and the next save
 * would overwrite the blob without warning.
 */
function readPolicy(ciphertext: string | null | undefined): {
  policy: StoredPolicy;
  damaged: boolean;
} {
  if (!ciphertext) return { policy: DEFAULT_POLICY, damaged: false };
  // A value that cannot be decrypted raises SecretUnavailable (503); only a readable value that no longer matches
  // the schema is "damaged".
  const stored = decodeStored<unknown>(
    configPaths.aiGatewayIdentityPolicy,
    ciphertext,
    cipher(),
  );
  try {
    return {
      policy: identityPolicyBodySchema.parse(stored),
      damaged: false,
    };
  } catch {
    return { policy: DEFAULT_POLICY, damaged: true };
  }
}

export function getIdentityPolicy(keyValueStoreService: KeyValueStoreService) {
  return async (
    _req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const stored = await keyValueStoreService.get<string>(
        configPaths.aiGatewayIdentityPolicy,
      );
      res.status(200).json({ status: 'success', ...readPolicy(stored) });
    } catch (error) {
      next(error);
    }
  };
}

export function putIdentityPolicy(keyValueStoreService: KeyValueStoreService) {
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const policy = req.body as ReturnType<
        typeof identityPolicyBodySchema.parse
      >;
      // One compare-and-set against what this save started from. Retrying
      // against the winner's value would overwrite a concurrent admin's edit.
      // A stored policy that cannot be decrypted raises (503) instead of being saved over.
      const { raw } = await readConfig<unknown>(
        keyValueStoreService,
        cipher(),
        configPaths.aiGatewayIdentityPolicy,
      );
      try {
        await compareAndSetConfig(
          keyValueStoreService,
          cipher(),
          configPaths.aiGatewayIdentityPolicy,
          raw,
          policy,
        );
      } catch (error) {
        if (!(error instanceof ConfigConflict)) throw error;
        res.status(409).json({
          status: 'error',
          message: 'The policy changed while saving. Reload and try again.',
        });
        return;
      }
      res.status(200).json({ status: 'success', policy });
    } catch (error) {
      next(error);
    }
  };
}

// The gateway providers whose background work goes out with the connection's service key, and where an admin allows
// that key a model.
const BACKGROUND_KEY_ALLOWED_IN: ReadonlyMap<string, string> = new Map([
  ['litellmProxy', 'in LiteLLM'],
  ['openAICompatible', 'in your gateway'],
  ['openRouter', "in OpenRouter (the allowed models of the key's guardrail)"],
]);
// The only kinds background work calls through a gateway. The others are left out: image, speech and decision checks
// send the model's own key (image and speech reach the proxy's /health; decision builds its client with `apiKey`), and
// the AI service has no health check at all for a stored ocr, slm, reasoning or multiModal entry (it answers 400).
const BACKGROUND_CALLS: ReadonlySet<string> = new Set(['llm', 'embedding']);
// The AI service's check codes for a call the gateway refused for the key or the model (`health.py`), the only
// refusals that allowing the model for the key can fix. Others (a usage limit, settings refused before any call) can't.
const KEY_REFUSALS: ReadonlySet<string> = new Set([
  'auth_error',
  'model_not_found',
  'provider_refused',
]);

/** A connection member's configuration once these forwarding settings are applied to it. */
function forwardingConfiguration(
  entry: AIModelConfiguration,
  body: ConnectionForwardingBody,
): Record<string, unknown> {
  const keys = IDENTITY_FORWARDING_KEYS;
  const configuration: Record<string, unknown> = { ...entry.configuration };
  configuration[keys.enabled] = body.enabled;
  configuration[keys.mode] = body.mode;
  configuration[keys.preset] = body.preset;
  configuration[keys.headerTemplates] = restoreCredentialTemplates(
    body.headerTemplates,
    entry.configuration[keys.headerTemplates],
  );
  configuration[keys.serviceAuth] = body.serviceAuth;
  if (body.jwtAudience) {
    configuration[keys.jwtAudience] = body.jwtAudience;
  } else {
    Reflect.deleteProperty(configuration, keys.jwtAudience);
  }
  if (body.serviceApiKey === '') {
    Reflect.deleteProperty(configuration, keys.serviceApiKey);
  } else if (body.serviceApiKey !== undefined) {
    configuration[keys.serviceApiKey] = body.serviceApiKey;
  }
  return configuration;
}

/**
 * Whether background work (indexing, extraction) on this gateway model will go out with the connection's service key
 * instead of the model's own key once the settings are saved. The same rule as the AI service's `background_api_key`.
 */
function usesBackgroundKey(
  modelType: string,
  entry: AIModelConfiguration,
  body: ConnectionForwardingBody,
): boolean {
  if (
    !BACKGROUND_CALLS.has(modelType) ||
    !BACKGROUND_KEY_ALLOWED_IN.has(entry.provider) ||
    !body.enabled ||
    body.serviceAuth !== 'apiKey'
  ) {
    return false;
  }
  const key: unknown =
    body.serviceApiKey ??
    entry.configuration[IDENTITY_FORWARDING_KEYS.serviceApiKey];
  // Not trimmed: the AI service takes any non-empty string as the key, so a blank one kept from before is tried too.
  return typeof key === 'string' && key !== '';
}

/** What a check of a member covered: the model, its endpoint, and the stored key and headers a save that sends none keeps. */
function backgroundKeyTarget(entry: AIModelConfiguration): string {
  return JSON.stringify([
    entry.configuration.endpoint,
    entry.configuration.model,
    entry.configuration[IDENTITY_FORWARDING_KEYS.serviceApiKey],
    entry.configuration[IDENTITY_FORWARDING_KEYS.headerTemplates],
  ]);
}

/**
 * A gateway can allow the service key fewer models than each model's own key, and nothing else tries the key before
 * indexing does: the model checks run with the model's own key. So each model of the connection is checked with the
 * settings applied (a check is sent as the service, with the service key) before anything is saved.
 * `checked` maps each model tried to `backgroundKeyTarget`; null when no model uses the key.
 */
async function checkBackgroundKey(
  keyValueStoreService: KeyValueStoreService,
  appConfig: AppConfig,
  headers: Record<string, string>,
  connectionId: string | undefined,
  body: ConnectionForwardingBody,
  newSecret: boolean,
): Promise<
  | { checked: Map<string, string> | null }
  | { refusal: Record<string, unknown>; status: number }
> {
  const stored = await new AiModelsConfigRepository(
    keyValueStoreService,
  ).read();
  const connection: { modelType: string; entry: AIModelConfiguration }[] = [];
  for (const modelType of AI_MODEL_TYPES) {
    for (const entry of stored?.[modelType] ?? []) {
      if (entry.connectionId === connectionId)
        connection.push({ modelType, entry });
    }
  }
  // A new secret must not reach an endpoint the save would refuse, so the check would only send it there.
  const spansEndpoints = newSecret
    ? connectionEndpointsDifferBody(connection)
    : null;
  if (spansEndpoints) return { refusal: spansEndpoints, status: 400 };
  const members = connection.filter(({ modelType, entry }) =>
    usesBackgroundKey(modelType, entry, body),
  );
  if (members.length === 0) return { checked: null };
  const results = await Promise.all(
    members.map(({ modelType, entry }) =>
      healthCheckModel(
        appConfig,
        headers,
        modelType,
        entry.provider,
        forwardingConfiguration(entry, body),
        {
          isMultimodal: entry.isMultimodal,
          isReasoning: entry.isReasoning,
          isDefault: entry.isDefault,
          contextLength: entry.contextLength,
          ...(entry.locality === 'local' ? { locality: 'local' as const } : {}),
          // Only the key is being tried: the check must not judge the embedding collection.
          ...(modelType === 'embedding' ? { becomesActive: false } : {}),
        },
      ),
    ),
  );
  for (const [index, result] of results.entries()) {
    if (result.ok) continue;
    // The AI service could not be reached: that says nothing about the key.
    if (result.unavailable) throw result.unavailable;
    const { modelType, entry } = members[index] as {
      modelType: string;
      entry: AIModelConfiguration;
    };
    // The provider's text can quote the key, so only the shape of the refusal is logged.
    logger.warn('ai_model.health_check.failed', {
      model_type: modelType,
      provider: entry.provider,
      status: result.status,
    });
    const name = String(
      entry.modelFriendlyName || entry.configuration.model || entry.modelKey,
    );
    // A timeout or a server error says nothing about the key: keep its status and ask for a retry.
    if (result.status !== undefined && result.status >= 500) {
      return {
        refusal: {
          status: 'error',
          message: `The check of the service API key for background work with ${name} did not finish: ${result.message} Nothing was saved. Try again.`,
        },
        status: result.status,
      };
    }
    // Any other refusal says nothing about which models the key may use, and its message says what to do.
    if (!result.reasonCode || !KEY_REFUSALS.has(result.reasonCode)) {
      return {
        status: 400,
        refusal: {
          status: 'error',
          message: `The check of the service API key for background work with ${name} was turned down: ${result.message} Nothing was saved.`,
        },
      };
    }
    return {
      status: 400,
      refusal: {
        status: 'error',
        message:
          `The service API key for background work can't be used with ${name}: ${result.message} ` +
          `Nothing was saved. Allow this model for the key ${BACKGROUND_KEY_ALLOWED_IN.get(entry.provider) ?? 'in your gateway'}, or clear the key.`,
      },
    };
  }
  return {
    checked: new Map(
      members.map(({ entry }) => [entry.modelKey, backgroundKeyTarget(entry)]),
    ),
  };
}

type ConnectionForwardingBody = {
  enabled: boolean;
  mode: string;
  preset: string;
  headerTemplates: Record<string, string>;
  jwtAudience?: string;
  serviceAuth: string;
  serviceApiKey?: string;
};

/**
 * One write for every entry of a connection, inside the repository's
 * compare-and-set loop, so a connection's models never disagree about whether
 * identity is forwarded.
 */
export function setConnectionIdentityForwarding(
  keyValueStoreService: KeyValueStoreService,
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
) {
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const connectionId = req.params.connectionId;
      const body = req.body as ConnectionForwardingBody;
      const newSecret =
        (body.serviceApiKey !== undefined && body.serviceApiKey !== '') ||
        Object.entries(body.headerTemplates).some(
          ([name, value]) =>
            isCredentialHeaderName(name) && value !== CONFIG_SECRET_PLACEHOLDER,
        );
      const check = await checkBackgroundKey(
        keyValueStoreService,
        appConfig,
        req.headers as Record<string, string>,
        connectionId,
        body,
        newSecret,
      );
      if ('refusal' in check) {
        res.status(check.status).json(check.refusal);
        return;
      }
      const checked = check.checked;
      let updated = 0;
      const updatedTypes = new Set<string>();
      // Typed by assertion: it is set inside the callback, so TS must not narrow it to null.
      let refusal = null as Record<string, unknown> | null;
      let refusalStatus = 400;
      try {
        await new AiModelsConfigRepository(keyValueStoreService).mutate(
          (aiModels) => {
            updated = 0;
            updatedTypes.clear();
            const members: {
              modelType: string;
              entry: AIModelConfiguration;
            }[] = [];
            for (const modelType of AI_MODEL_TYPES) {
              for (const entry of aiModels[modelType] ?? []) {
                if (entry.connectionId === connectionId)
                  members.push({ modelType, entry });
              }
            }
            // The check ran on the models it read; one added or moved since was never tried with the key. Checked first,
            // so a checked model moved to another endpoint reads as this race (409), not as a connection that spans endpoints.
            if (
              members.some(
                ({ modelType, entry }) =>
                  usesBackgroundKey(modelType, entry, body) &&
                  checked?.get(entry.modelKey) !== backgroundKeyTarget(entry),
              )
            ) {
              refusal = {
                status: 'error',
                message:
                  "This connection's models changed while the background key was being checked. Try again.",
              };
              refusalStatus = 409;
              throw new AiModelsWriteAborted();
            }
            // A new secret is for one endpoint; with several, nothing is saved.
            refusal = newSecret ? connectionEndpointsDifferBody(members) : null;
            if (refusal) throw new AiModelsWriteAborted();
            for (const { modelType, entry } of members) {
              entry.configuration = forwardingConfiguration(entry, body);
              updated += 1;
              updatedTypes.add(modelType);
            }
          },
        );
      } catch (error) {
        if (refusal && error instanceof AiModelsWriteAborted) {
          res.status(refusalStatus).json(refusal);
          return;
        }
        throw error;
      }
      if (updated === 0) {
        res
          .status(404)
          .json({ status: 'error', message: 'Connection not found' });
        return;
      }
      await publishModelsReconfigured(eventService, appConfig, updatedTypes);
      res.status(200).json({
        status: 'success',
        connectionId,
        updated,
      });
    } catch (error) {
      next(error);
    }
  };
}

/**
 * Running query processes keep their LLM and embedding clients until a
 * configured event arrives, so a changed forwarding setting would otherwise
 * apply only after a restart. The settings are already saved, so a failed
 * publish is logged and does not fail the request.
 */
async function publishModelsReconfigured(
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
  modelTypes: ReadonlySet<string>,
): Promise<void> {
  const credentialsRoute = `${appConfig.cmBackend}/${aiModelRoute}`;
  const llmPayload: LLMConfiguredEvent = { credentialsRoute };
  const embeddingPayload: EmbeddingModelConfiguredEvent = { credentialsRoute };
  const events: Event[] = [];
  if ([...modelTypes].some((type) => type !== 'embedding')) {
    events.push({
      eventType: EventType.LLMConfiguredEvent,
      timestamp: Date.now(),
      payload: llmPayload,
    });
  }
  if (modelTypes.has('embedding')) {
    events.push({
      eventType: EventType.EmbeddingModelConfiguredEvent,
      timestamp: Date.now(),
      payload: embeddingPayload,
    });
  }
  if (events.length === 0) return;
  try {
    await eventService.start();
    for (const event of events) {
      await eventService.publishEvent(event);
    }
    await eventService.stop();
  } catch (error) {
    logger.error('Failed to publish the identity forwarding change', { error });
  }
}

export function previewIdentityForwarding(
  keyValueStoreService: KeyValueStoreService,
  appConfig: AppConfig,
) {
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const body = req.body as {
        userId?: string;
        workload: string;
        configuration: Record<string, unknown>;
        connectionId?: string;
      };
      const keys = IDENTITY_FORWARDING_KEYS;
      let configuration = { ...body.configuration };
      if (body.connectionId) {
        // Stored settings, including the service key the browser never sees.
        const stored = await new AiModelsConfigRepository(
          keyValueStoreService,
        ).read();
        const member = AI_MODEL_TYPES.flatMap(
          (type) => stored?.[type] ?? [],
        ).find((entry) => entry.connectionId === body.connectionId);
        if (!member) {
          res
            .status(404)
            .json({ status: 'error', message: 'Connection not found' });
          return;
        }
        const submitted = configuration[keys.headerTemplates];
        configuration = { ...member.configuration, ...configuration };
        if (
          submitted &&
          typeof submitted === 'object' &&
          !Array.isArray(submitted)
        ) {
          configuration[keys.headerTemplates] = restoreCredentialTemplates(
            submitted as Record<string, string>,
            member.configuration[keys.headerTemplates],
          );
        }
      }
      const options: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/ai-models/identity/preview`,
        method: HttpMethod.POST,
        headers: req.headers as Record<string, string>,
        body: { userId: body.userId, workload: body.workload, configuration },
      };
      const response = (await new AIServiceCommand(options).execute()) as
        AIServiceResponse | undefined;
      // An error answer that was not JSON (a proxy's page) is mapped, so it keeps the envelope and Retry-After.
      if ((response?.statusCode ?? 0) >= 400 && response?.data === undefined) {
        throw handleBackendError(response, 'preview identity forwarding');
      }
      res
        .status(response?.statusCode ?? 502)
        .json(response?.data ?? { status: 'error' });
    } catch (error) {
      next(error);
    }
  };
}
