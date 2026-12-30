import { randomUUID } from 'crypto';
import { Request, Response, NextFunction } from 'express';

import { AppConfig } from '../../tokens_manager/config/config';
import {
  AICommandOptions,
  AIServiceCommand,
} from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import {
  AI_MODEL_TYPES,
  AIServiceResponse,
  aiModelRoute,
  isAIModelType,
} from '../constants/constants';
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
  findModelEntry,
} from '../services/aiModelsConfig.repository';
import { AIModelConfiguration, AIModelsConfig } from '../types/ai-models.types';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  AI_PUBLIC_CONFIG_KEYS,
  mergeAiModelCredentials,
  AI_MODEL_DESTINATION_KEYS,
  aiModelDestinationsDiffer,
  connectionEndpointsDifferBody,
  CREDENTIAL_REENTRY_REQUIRED,
  pickAiModelCredentials,
} from '../utils/maskConfigSecrets';
import {
  aiModelsRepository,
  plainAiModelsSave,
  type AiModelsSave,
  type AiModelsSaver,
} from '../utils/ai-models-save';
import {
  KEYLESS_TAKES_NO_KEY,
  sendsUnusedSecret,
  signsInWithServerIdentity,
  withoutUnusedSecret,
} from '../utils/model-sign-in';
import { EXTRA_AI_PUBLIC_CONFIG_KEYS } from '../../../edition';
import { correctedEndpoint, healthCheckModel } from '../utils/ai-model-health';
import {
  hasCustomEffort,
  withoutReplacedEffort,
} from '../utils/reasoning-effort';
import {
  assertLocalityDeclarable,
  revalidateLocality,
} from '../../ai_mode/locality-declaration';

const logger = Logger.getInstance({ service: 'AI Models Batch Controller' });
const BATCH_CONCURRENCY = 3;

type BatchModel = {
  model: string;
  modelFriendlyName?: string;
  isMultimodal: boolean;
  isReasoning: boolean;
  contextLength?: number | null;
  /** Configuration keys that differ for this model, applied over the shared ones. */
  configuration?: Record<string, unknown>;
};

/** Settings a model may set for itself; credentials and the endpoint stay shared by the connection. */
const PER_MODEL_CONFIG_KEYS: ReadonlySet<string> = new Set(
  [...AI_PUBLIC_CONFIG_KEYS, ...EXTRA_AI_PUBLIC_CONFIG_KEYS].filter(
    // How a connection signs in is shared by its models, as its credentials are.
    (key) =>
      key !== 'model' && key !== 'modelFriendlyName' && key !== 'authMethod',
  ),
);

function perModelConfiguration(model: BatchModel): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(model.configuration ?? {}).filter(([key]) =>
      PER_MODEL_CONFIG_KEYS.has(key),
    ),
  );
}

async function publishConfigured(
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
  modelType: string,
) {
  const event: Event =
    modelType === 'embedding'
      ? {
          eventType: EventType.EmbeddingModelConfiguredEvent,
          timestamp: Date.now(),
          payload: {
            credentialsRoute: `${appConfig.cmBackend}/${aiModelRoute}`,
          } as EmbeddingModelConfiguredEvent,
        }
      : {
          eventType: EventType.LLMConfiguredEvent,
          timestamp: Date.now(),
          payload: {
            credentialsRoute: `${appConfig.cmBackend}/${aiModelRoute}`,
          } as LLMConfiguredEvent,
        };
  try {
    await eventService.start();
    await eventService.publishEvent(event);
    await eventService.stop();
  } catch (error) {
    logger.error('Error sending AI model event', { error });
  }
}

function writeSse(res: Response, event: string, data: unknown) {
  res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}

export function discoverAIModels(
  keyValueStoreService: KeyValueStoreService,
  appConfig: AppConfig,
) {
  return async (req: Request, res: Response, next: NextFunction) => {
    try {
      const body = req.body as {
        provider: string;
        capability?: string;
        configuration?: Record<string, unknown>;
        modelKey?: string;
        query?: string;
      };
      let provider = body.provider;
      let configuration = { ...(body.configuration ?? {}) };
      if (body.modelKey) {
        const stored = await new AiModelsConfigRepository(keyValueStoreService).read();
        const found = stored ? findModelEntry(stored, body.modelKey) : null;
        if (!found) {
          res.status(404).json({ status: 'error', message: 'Model not found' });
          return;
        }
        if (provider && provider !== found.model.provider) {
          res.status(400).json({ status: 'error', message: 'Provider does not match saved model' });
          return;
        }
        provider = found.model.provider;
        // Stored credentials must stay on the saved connection. A request
        // endpoint here would send the saved API key to a different host.
        for (const key of AI_MODEL_DESTINATION_KEYS)
          Reflect.deleteProperty(configuration, key);
        configuration = mergeAiModelCredentials(configuration, found.model.configuration);
      }
      const options: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/ai-models/discover`,
        method: HttpMethod.POST,
        headers: req.headers as Record<string, string>,
        body: {
          provider,
          capability: body.capability,
          configuration,
          query: body.query,
        },
      };
      const response = (await new AIServiceCommand(options).execute()) as AIServiceResponse;
      // An error answer, JSON or not (a proxy's page), is mapped, so it keeps the envelope and Retry-After.
      if (response.statusCode >= 400) {
        throw handleBackendError(response, 'discover AI models');
      }
      res.status(response?.statusCode ?? 502).json(response?.data ?? { status: 'error' });
    } catch (error) {
      next(error);
    }
  };
}

export function batchAddAIModels(
  keyValueStoreService: KeyValueStoreService,
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
  save: AiModelsSave = plainAiModelsSave(keyValueStoreService),
) {
  return async (req: Request, res: Response, next: NextFunction) => {
    try {
      const {
        modelType,
        provider,
        configuration,
        models,
        defaultModel,
        connectionId: requestedConnectionId,
        locality,
      } = req.body as {
        modelType: string;
        provider: string;
        configuration: Record<string, unknown>;
        models: BatchModel[];
        defaultModel?: string;
        connectionId?: string;
        locality?: 'local';
      };
      if (sendsUnusedSecret(configuration)) {
        throw new BadRequestError(KEYLESS_TAKES_NO_KEY);
      }
      if (!isAIModelType(modelType)) {
        res.status(400).json({
          status: 'error',
          message: `Invalid model type. Must be one of: ${AI_MODEL_TYPES.join(', ')}`,
        });
        return;
      }
      assertLocalityDeclarable(locality, modelType, provider, configuration);
      const repo = aiModelsRepository(
        keyValueStoreService,
        save,
        req as AiModelsSaver,
        [modelType],
      );
      const connectionMembers = (
        stored: AIModelsConfig | null,
        id: string | undefined = requestedConnectionId,
      ): AIModelConfiguration[] =>
        AI_MODEL_TYPES.flatMap((type) =>
          (stored?.[type] ?? []).filter((entry) => entry.connectionId === id),
        );
      // A connection shares one key, so a later rotation would send it to this endpoint too.
      const joinsOtherEndpoint = (members: AIModelConfiguration[]): boolean =>
        members.some((entry) =>
          aiModelDestinationsDiffer(
            configuration,
            entry.configuration,
            provider,
          ),
        );
      // Nor with models that sign in the other way: a rotation refuses a connection that holds both.
      const joinsOtherSignIn = (members: AIModelConfiguration[]): boolean =>
        members.some(
          (entry) =>
            signsInWithServerIdentity(
              entry.configuration as Record<string, unknown>,
            ) !== signsInWithServerIdentity(configuration),
        );
      if (requestedConnectionId) {
        const members = connectionMembers(await repo.read());
        if (!members.some((entry) => entry.provider === provider)) {
          res.status(400).json({
            status: 'error',
            message: 'connectionId does not match a saved connection for this provider',
          });
          return;
        }
        // A retry resends the URL that was typed, but the batch it retries may have saved the connection with /v1 added.
        const ownEndpoint = correctedEndpoint(
          members.find((entry) => entry.provider === provider)?.configuration,
          configuration,
        );
        if (ownEndpoint) {
          configuration.endpoint = ownEndpoint;
        }
        if (joinsOtherEndpoint(members)) {
          // No credential fixes this: the endpoint itself differs.
          res.status(400).json({
            status: 'error',
            error_code: CREDENTIAL_REENTRY_REQUIRED.error_code,
            message:
              "This connection uses a different endpoint. Use the connection's endpoint, or add these models as a new connection.",
          });
          return;
        }
        if (joinsOtherSignIn(members)) {
          throw new BadRequestError(
            'This connection uses a different authentication method. Add these models as a new connection.',
          );
        }
      }

      // Only this embedding may resize the vector store. A failed check must
      // not leave a different model as the default: that model was not checked
      // as the one that will embed.
      let embeddingActiveId: string | undefined;
      if (modelType === 'embedding') {
        const storedModels = await repo.readForSave();
        const existing = storedModels?.embedding ?? [];
        if (defaultModel || existing.length === 0) {
          embeddingActiveId = defaultModel ?? models[0]?.model;
        }
      }

      res.setHeader('Content-Type', 'text/event-stream; charset=utf-8');
      res.setHeader('Cache-Control', 'no-cache');
      res.setHeader('Connection', 'keep-alive');
      res.flushHeaders?.();

      let aborted = false;
      // `req` emits `close` when the JSON body has been read, which is before
      // this stream finishes. Watch the response and ignore the close that
      // `res.end()` emits on a normal completion.
      res.on('close', () => {
        if (res.writableEnded || res.writableFinished) return;
        aborted = true;
      });

      const connectionId = requestedConnectionId ?? randomUUID();
      const shared = withoutUnusedSecret({ ...configuration });
      delete shared.model;
      delete shared.modelFriendlyName;
      let saved = 0;
      let cursor = 0;

      const runOne = async (model: BatchModel) => {
        if (aborted) {
          return;
        }
        writeSse(res, 'progress', { model: model.model, status: 'checking' });
        const own = perModelConfiguration(model);
        const modelConfiguration: Record<string, unknown> = {
          ...withoutReplacedEffort(shared, own),
          ...own,
          model: model.model,
          ...(model.modelFriendlyName ? { modelFriendlyName: model.modelFriendlyName } : {}),
        };
        const isDefault = model.model === defaultModel;
        const health = await healthCheckModel(
          appConfig,
          req.headers as Record<string, string>,
          modelType,
          provider,
          modelConfiguration,
          {
            isMultimodal: model.isMultimodal,
            isReasoning: model.isReasoning,
            isDefault,
            contextLength: model.contextLength,
            ...(locality === 'local' ? { locality } : {}),
            ...(modelType === 'embedding'
              ? { becomesActive: model.model === embeddingActiveId }
              : {}),
            // A new connection only: an existing one keeps the endpoint its models share.
            correctEndpoint: !requestedConnectionId,
            ...(hasCustomEffort(modelConfiguration)
              ? { checkReasoningEffort: true }
              : {}),
          },
        );
        if (aborted) {
          return;
        }
        if (health.endpoint) {
          modelConfiguration.endpoint = health.endpoint;
        }
        if (!health.ok) {
          writeSse(res, 'progress', {
            model: model.model,
            status: 'failed',
            message: health.message,
          });
          return;
        }
        const modelKey = randomUUID();
        let savedElsewhere: string | undefined;
        const wrote = await repo
          .mutate((aiModels) => {
            // Another save can move or delete the connection during the check.
            if (requestedConnectionId) {
              const members = connectionMembers(aiModels);
              if (
                members.length === 0 ||
                joinsOtherEndpoint(members) ||
                joinsOtherSignIn(members)
              ) {
                throw new AiModelsWriteAborted();
              }
            } else {
              // Models are checked in parallel, so one can pass at the typed endpoint while another
              // passes only with /v1. A connection shares one endpoint, or rotating its key is refused.
              const members = connectionMembers(aiModels, connectionId);
              // The first model saved can have been switched to the other sign-in meanwhile.
              if (joinsOtherSignIn(members)) {
                throw new AiModelsWriteAborted();
              }
              const other = members.find((entry) =>
                aiModelDestinationsDiffer(
                  modelConfiguration,
                  entry.configuration,
                  provider,
                ),
              );
              if (other) {
                const { endpoint } = other.configuration;
                savedElsewhere = typeof endpoint === 'string' ? endpoint : '';
                throw new AiModelsWriteAborted();
              }
            }
            const bucket = aiModels[modelType] ?? [];
            aiModels[modelType] = bucket;
            // LLM: the first model of an empty type becomes default even if the
            // chosen one failed. Embeddings do not: only the model checked with
            // becomesActive may take over the vector store.
            const makeDefault =
              modelType === 'embedding'
                ? model.model === embeddingActiveId
                : isDefault || bucket.length === 0;
            if (makeDefault) {
              for (const entry of bucket) {
                entry.isDefault = false;
              }
            }
            const entry: AIModelConfiguration = {
              provider,
              configuration: modelConfiguration,
              modelKey,
              connectionId,
              isMultimodal: model.isMultimodal,
              isDefault: makeDefault,
              isReasoning: model.isReasoning,
              contextLength: model.contextLength,
              ...(model.modelFriendlyName
                ? { modelFriendlyName: model.modelFriendlyName }
                : {}),
              ...(locality === 'local' ? { locality } : {}),
            };
            revalidateLocality(modelType, entry);
            bucket.push(entry);
          })
          .then(
            () => true,
            (error: unknown) => {
              if (error instanceof AiModelsWriteAborted) return false;
              throw error;
            },
          );
        if (!wrote) {
          const answeredAt =
            typeof modelConfiguration.endpoint === 'string'
              ? modelConfiguration.endpoint
              : '';
          writeSse(res, 'progress', {
            model: model.model,
            status: 'failed',
            message:
              savedElsewhere !== undefined
                ? `This model answers at ${answeredAt}, but the other models of this connection were saved with ${savedElsewhere}, and a connection has one endpoint. Add this model on its own with the endpoint ${answeredAt}.`
                : 'The connection changed while this model was being checked. Reload it and try again.',
          });
          return;
        }
        saved += 1;
        if (health.endpoint) {
          // Only a saved endpoint is the connection's: the models still to be checked use it and skip the failing call.
          shared.endpoint = health.endpoint;
        }
        writeSse(res, 'progress', {
          model: model.model,
          status: 'healthy',
          modelKey,
          connectionId,
        });
      };

      // The active embedding's check can rebuild the vector store, so it runs before any other model can be
      // saved at an endpoint that would get it refused after that rebuild.
      const first = models.find((model) => model.model === embeddingActiveId);
      if (first) {
        await runOne(first);
      }
      const rest = first ? models.filter((model) => model !== first) : models;
      const workers = Array.from({ length: Math.min(BATCH_CONCURRENCY, rest.length) }, async () => {
        while (!aborted) {
          const index = cursor;
          cursor += 1;
          if (index >= rest.length) {
            return;
          }
          const model = rest[index];
          if (!model) {
            return;
          }
          await runOne(model);
        }
      });
      await Promise.all(workers);

      if (saved > 0 && !aborted) {
        await publishConfigured(eventService, appConfig, modelType);
      }
      writeSse(res, 'done', { connectionId, saved, aborted });
      res.end();
    } catch (error) {
      if (!res.headersSent) {
        next(error);
        return;
      }
      writeSse(res, 'error', { message: 'Batch add failed' });
      res.end();
    }
  };
}

const KEYLESS_ROTATION_REFUSED =
  "These models sign in with this server's identity, so a new key would not be used. " +
  'Edit a model and choose a key as its authentication method first.';

export function rotateConnectionCredentials(
  keyValueStoreService: KeyValueStoreService,
  appConfig: AppConfig,
  save: AiModelsSave = plainAiModelsSave(keyValueStoreService),
) {
  return async (req: Request, res: Response, next: NextFunction) => {
    try {
      const connectionId = req.params.connectionId;
      const incoming = pickAiModelCredentials(
        (req.body.configuration ?? {}) as Record<string, unknown>,
      );
      const repo = aiModelsRepository(
        keyValueStoreService,
        save,
        req as AiModelsSaver,
        AI_MODEL_TYPES,
      );
      const stored = await repo.read();
      const members: { modelType: string; entry: AIModelConfiguration }[] = [];
      if (stored) {
        for (const modelType of AI_MODEL_TYPES) {
          for (const entry of stored[modelType] ?? []) {
            if (entry.connectionId === connectionId) {
              members.push({ modelType, entry });
            }
          }
        }
      }
      const sample = members[0];
      if (!sample) {
        res.status(404).json({ status: 'error', message: 'Connection not found' });
        return;
      }
      // A key saved beside a keyless sign-in would never be used.
      if (
        members.some(({ entry }) =>
          signsInWithServerIdentity(
            entry.configuration as Record<string, unknown>,
          ),
        )
      ) {
        throw new BadRequestError(KEYLESS_ROTATION_REFUSED);
      }
      // One key for every member, checked against one endpoint: refuse before it is sent anywhere.
      const spansEndpoints = connectionEndpointsDifferBody(members);
      if (spansEndpoints) {
        res.status(400).json(spansEndpoints);
        return;
      }
      const merged = mergeAiModelCredentials(incoming, sample.entry.configuration);
      const health = await healthCheckModel(
        appConfig,
        req.headers as Record<string, string>,
        sample.modelType,
        sample.entry.provider,
        merged,
        {
          isMultimodal: Boolean(sample.entry.isMultimodal),
          isReasoning: Boolean(sample.entry.isReasoning),
          isDefault: Boolean(sample.entry.isDefault),
          contextLength: sample.entry.contextLength,
          becomesActive: false,
          ...(sample.entry.locality === 'local'
            ? { locality: 'local' as const }
            : {}),
        },
      );
      // The AI service refused before checking (its sign-in 503): relayed as that 503, not as a bad key.
      if (health.unavailable) throw health.unavailable;
      if (!health.ok) {
        res.status(400).json({ status: 'error', message: health.message });
        return;
      }
      let updated = 0;
      // Typed by assertion: it is set inside the callback, so TS must not narrow it to null.
      let refusal = null as Record<string, unknown> | null;
      try {
        await repo.mutate((aiModels) => {
          updated = 0;
          const current: { modelType: string; entry: AIModelConfiguration }[] =
            [{ modelType: sample.modelType, entry: sample.entry }];
          for (const modelType of AI_MODEL_TYPES) {
            for (const entry of aiModels[modelType] ?? []) {
              if (entry.connectionId === connectionId)
                current.push({ modelType, entry });
            }
          }
          // A member moved, or switched to the server's identity, between the read and this write.
          if (
            current.some(({ entry }) =>
              signsInWithServerIdentity(
                entry.configuration as Record<string, unknown>,
              ),
            )
          ) {
            throw new BadRequestError(KEYLESS_ROTATION_REFUSED);
          }
          refusal = connectionEndpointsDifferBody(current);
          if (refusal) throw new AiModelsWriteAborted();
          for (const { entry } of current.slice(1)) {
            entry.configuration = mergeAiModelCredentials(incoming, entry.configuration);
            updated += 1;
          }
        });
      } catch (error) {
        if (refusal && error instanceof AiModelsWriteAborted) {
          res.status(400).json(refusal);
          return;
        }
        throw error;
      }
      res.status(200).json({ status: 'success', connectionId, updated });
    } catch (error) {
      next(error);
    }
  };
}
