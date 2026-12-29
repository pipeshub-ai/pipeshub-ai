import { NextFunction, Request, RequestHandler, Response } from 'express';
import { Container } from 'inversify';
import {
  requireConfirmedStorage,
  setupRequired,
} from '../../configuration_manager/utils/require-confirmed-storage';
import {
  FAIL_FAST_CACHE_TIMEOUT_MS,
  withTimeout,
} from '../../../libs/services/cache/fail-fast-cache';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
import { AIModelConfiguration } from '../../configuration_manager/types/ai-models.types';
import * as configUtil from '../../configuration_manager/utils/util';
import {
  AiModelsReader,
  conversationExtensions,
} from '../services/conversation/conversation-extensions';

const logger = Logger.getInstance({ service: 'enterprise-search' });

export interface DefaultChatModel {
  modelKey: string;
  modelName: string;
  modelProvider?: string;
  modelFriendlyName?: string;
}

type LlmEntry = Partial<AIModelConfiguration> | null | undefined;

const namesOf = (entry: LlmEntry): string[] =>
  String(entry?.configuration?.model ?? '')
    .split(',')
    .map((name) => name.trim())
    .filter(Boolean);

/**
 * The model the AI backend answers with when a chat names none: the LLM marked
 * default, else the first one, and the first name in its model list
 * (`get_model_config` / `get_llm_for_chat` in `chatbot.py`).
 */
export const pickDefaultChatModel = (
  llms: unknown,
): DefaultChatModel | null => {
  if (!Array.isArray(llms) || llms.length === 0) return null;
  const configs = llms as Array<Partial<AIModelConfiguration> | null>;
  const config = configs.find((llm) => llm?.isDefault === true) ?? configs[0];
  const modelNames = namesOf(config);
  const [modelName] = modelNames;
  const modelKey = config?.modelKey;
  if (modelKey === undefined || modelKey === '' || modelName === undefined) {
    return null;
  }
  // The models list offers a friendly name only for a single-model entry, so an explicit pick carries it only then.
  const friendlyName =
    modelNames.length === 1 && typeof config?.modelFriendlyName === 'string'
      ? config.modelFriendlyName.trim()
      : '';
  const provider = config?.provider ?? '';
  return {
    modelKey,
    modelName,
    ...(provider !== '' ? { modelProvider: provider } : {}),
    ...(friendlyName !== '' ? { modelFriendlyName: friendlyName } : {}),
  };
};

const namesAModel = (body: Record<string, unknown>): boolean =>
  (typeof body.modelKey === 'string' && body.modelKey !== '') ||
  (typeof body.modelName === 'string' && body.modelName !== '');

/**
 * What a chat that names a model not set up here is answered with: the named entry's own first model when only the
 * name is unknown, else the default model, as `get_model_config` and `chat_model_name` in `chatbot.py` choose. Null when the
 * named model exists, or runs on a model account of its own.
 */
const standInForUnknownModel = (
  body: Record<string, unknown>,
  llms: unknown,
): DefaultChatModel | null => {
  if (!Array.isArray(llms) || needsNoOrgModel(body)) return null;
  const key = body.modelKey || undefined;
  const name = body.modelName || undefined;
  const entries = llms as LlmEntry[];
  const keyed = entries.filter((entry) => entry?.modelKey === key);
  const candidates = key === undefined ? entries : keyed;
  const known = candidates.some(
    (entry) => name === undefined || namesOf(entry).includes(name as string),
  );
  if (known) return null;
  return pickDefaultChatModel(keyed.length > 0 ? keyed.slice(0, 1) : entries);
};

type KvGet = Pick<KeyValueStoreService, 'get'>;

const readStored: AiModelsReader = (keyValueStoreService) =>
  configUtil.readStoredAiModelsConfig(keyValueStoreService);

/** The org's id on `req.user`, set by authentication or, for a Slack call, by the scoped-user hydration. */
const callerOrgId = (req: Request): string | undefined => {
  const orgId = (req as { user?: { orgId?: unknown } }).user?.orgId;
  return typeof orgId === 'string' && orgId !== '' ? orgId : undefined;
};

/**
 * The org's AI model settings, through the build's reader when it has one, else the container's
 * `AiModelsReader` when bound, else the store. A hung store (Redis paused) gives up fast.
 */
const readAiModels = (
  keyValueStoreService: KvGet,
  req: Request,
  boundReader?: () => Promise<unknown>,
): Promise<{ readonly llm?: unknown } | null> => {
  const reader = conversationExtensions().routes.aiModelsReader();
  return withTimeout(
    !reader && boundReader
      ? boundReader()
      : (reader ?? readStored)(keyValueStoreService, callerOrgId(req)),
    FAIL_FAST_CACHE_TIMEOUT_MS,
  ) as Promise<{ readonly llm?: unknown } | null>;
};

/** The stand-in as the build with its own models reader confirms it; null, which keeps the name as sent, when it can't. */
const confirmedStandIn = async (
  keyValueStoreService: KvGet,
  req: Request,
  standIn: DefaultChatModel,
  llms: readonly unknown[],
): Promise<DefaultChatModel | null> => {
  const { routes } = conversationExtensions();
  if (!routes.standInModel) return null;
  try {
    return await withTimeout(
      routes.standInModel(keyValueStoreService, req, standIn, llms),
      FAIL_FAST_CACHE_TIMEOUT_MS,
    );
  } catch (error: unknown) {
    logger.warn('Could not check which model answers; the name stays as sent', {
      error_class: classifyError(error),
    });
    return null;
  }
};

/** What answers a request whose named model is not set up here; null when nothing needs correcting. */
const standInFor = async (
  keyValueStoreService: KvGet,
  req: Request,
  llms: unknown,
  ownReader: boolean,
): Promise<DefaultChatModel | null> => {
  const model = standInForUnknownModel(
    req.body as Record<string, unknown>,
    llms,
  );
  return model !== null && ownReader
    ? confirmedStandIn(keyValueStoreService, req, model, llms as unknown[])
    : model;
};

/** Writes the model that answers into the request, in place of the one it named. */
const nameModel = (
  body: Record<string, unknown>,
  model: DefaultChatModel,
): void => {
  if (namesAModel(body)) {
    delete body.modelProvider;
    delete body.modelFriendlyName;
  }
  // Field by field: the model comes from the org's settings, and only these four names are written.
  body.modelKey = model.modelKey;
  body.modelName = model.modelName;
  if (model.modelProvider !== undefined) {
    body.modelProvider = model.modelProvider;
  }
  if (model.modelFriendlyName !== undefined) {
    body.modelFriendlyName = model.modelFriendlyName;
  }
};

/** The embedding models set up for the caller, as the gates see them. */
export type EmbeddingReader = (
  keyValueStoreService: KvGet,
  req: Request,
) => Promise<unknown>;

let embeddingReader: EmbeddingReader = async (keyValueStoreService, req) =>
  (
    (await readAiModels(keyValueStoreService, req)) as {
      embedding?: unknown;
    } | null
  )?.embedding;

/** For a build whose embedding model is not part of the caller's AI model settings. */
export const useEmbeddingReader = (next: EmbeddingReader): void => {
  embeddingReader = next;
};

const hasNoLlm = (aiModels: { readonly llm?: unknown } | null): boolean => {
  const llms = aiModels?.llm;
  return !Array.isArray(llms) || llms.length === 0;
};

/** A run on a model account of its own, or one answering an earlier run's question, needs no org chat model. */
const needsNoOrgModel = (body: unknown): boolean => {
  const { modelAccountId, answers } = (body ?? {}) as {
    modelAccountId?: unknown;
    answers?: unknown;
  };
  return Boolean(modelAccountId || answers);
};

/**
 * Names the org's default model on a chat request that names none, so the
 * conversation records which model answered and the AI backend answers with
 * that same model. Refuses the send with `SETUP_REQUIRED` when the org has no
 * chat model, before a conversation is made for it. When the settings can't be
 * read, the AI backend still picks the default itself; only the record of it is lost.
 */
export const fillDefaultChatModel = (container: Container) => {
  const boundReader = container.isBound('AiModelsReader')
    ? container.get<() => Promise<unknown>>('AiModelsReader')
    : undefined;
  const keyValueStoreService: KvGet | undefined = container.isBound(
    'KeyValueStoreService',
  )
    ? container.get<KeyValueStoreService>('KeyValueStoreService')
    : undefined;
  return async (
    req: Request,
    _res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const body = req.body as Record<string, unknown> | undefined;
    if (
      (keyValueStoreService === undefined && boundReader === undefined) ||
      body === undefined
    ) {
      next();
      return;
    }
    let aiModels: { readonly llm?: unknown } | null;
    try {
      aiModels = await readAiModels(
        keyValueStoreService as KvGet,
        req,
        boundReader,
      );
    } catch (error: unknown) {
      // The class only: a store's error text is content (docs/logging.md).
      logger.warn(
        'Could not read the default chat model; the AI backend will choose it',
        { error_class: classifyError(error) },
      );
      next();
      return;
    }
    if (hasNoLlm(aiModels) && !needsNoOrgModel(body)) {
      next(await setupRequired(req, ['llm']));
      return;
    }
    // A request that names its model keeps it; it still needs one to be set up. One that is not set up is answered
    // by a stand-in, so that is what gets recorded. A build with its own models reader may know names this list lacks,
    // so it has the last word.
    const ownReader =
      boundReader !== undefined ||
      conversationExtensions().routes.aiModelsReader() !== undefined;
    const model = namesAModel(body)
      ? await standInFor(
          keyValueStoreService as KvGet,
          req,
          aiModels?.llm,
          ownReader,
        )
      : pickDefaultChatModel(aiModels?.llm);
    if (model !== null) nameModel(body, model);
    next();
  };
};

/** Refuses an agent run with `SETUP_REQUIRED` when the org has no chat model; lets it through when that can't be read. */
export const requireChatModel =
  (keyValueStoreService?: KvGet): RequestHandler =>
  async (req, _res, next) => {
    if (keyValueStoreService === undefined || needsNoOrgModel(req.body)) {
      next();
      return;
    }
    let aiModels: { readonly llm?: unknown } | null;
    try {
      aiModels = await readAiModels(keyValueStoreService, req);
    } catch (error: unknown) {
      logger.warn('Could not read the chat models; the request goes on', {
        error_class: classifyError(error),
      });
      next();
      return;
    }
    next(hasNoLlm(aiModels) ? await setupRequired(req, ['llm']) : undefined);
  };

type Handler<Req extends Request> = (
  req: Req,
  res: Response,
  next: NextFunction,
) => Promise<void>;

/**
 * An agent chat's handler that first corrects a named model that is not set up to the one that answers: the org's
 * default, never the agent's own (`get_llm_for_chat` in `agent.py`). It takes the handler's place, so a turn the agent
 * harness took, which refuses such a model itself, never gets here.
 */
export const recordAnsweringModel =
  (keyValueStoreService?: KvGet) =>
  <Req extends Request>(handler: Handler<Req>): Handler<Req> =>
  async (req, res, next) => {
    const body = req.body as Record<string, unknown> | undefined;
    if (
      keyValueStoreService !== undefined &&
      body !== undefined &&
      namesAModel(body)
    ) {
      try {
        const model = await standInFor(
          keyValueStoreService,
          req,
          (await readAiModels(keyValueStoreService, req))?.llm,
          conversationExtensions().routes.aiModelsReader() !== undefined,
        );
        if (model !== null) nameModel(body, model);
      } catch (error: unknown) {
        logger.warn('Could not read the chat models; the name stays as sent', {
          error_class: classifyError(error),
        });
      }
    }
    await handler(req, res, next);
  };

/** `requireChatModel` for the harness run routes, built from the app container. */
export const requireChatModelForRunIn = (
  container: Container,
): RequestHandler =>
  requireChatModel(
    container.isBound('KeyValueStoreService')
      ? container.get<KeyValueStoreService>('KeyValueStoreService')
      : undefined,
  );

// Spreadsheets and images are read by a model while they are indexed, so without one they only fail there.
const NEEDS_MODEL =
  /\.(csv|tsv|xls[xm]?|png|jpe?g|webp|gif|bmp|tiff?|svg|heic|heif)$/i;

/** `requireChatModel` for an upload, only when one of its files needs a model to be read. */
export const requireChatModelForFiles = (
  keyValueStoreService?: KvGet,
): RequestHandler => {
  const gate = requireChatModel(keyValueStoreService);
  return (req, res, next) => {
    type Named = { originalname: string; filePath?: string };
    const body = req.body as { fileBuffers?: Named[]; fileBuffer?: Named };
    const files =
      body.fileBuffers ?? (body.fileBuffer ? [body.fileBuffer] : []);
    // Both names: the upload is stored under `filePath`, which the caller can set apart from the part's name.
    return files.some(
      (file) =>
        NEEDS_MODEL.test(file.originalname) ||
        NEEDS_MODEL.test(file.filePath ?? ''),
    )
      ? gate(req, res, next)
      : next();
  };
};

/** Whether no embedding model is set up for the caller. False when that can't be read: the request goes on. */
const embeddingIsMissing = async (
  keyValueStoreService: KvGet | undefined,
  req: Request,
): Promise<boolean> => {
  if (keyValueStoreService === undefined) return false;
  try {
    const embeddings = await withTimeout(
      embeddingReader(keyValueStoreService, req),
      FAIL_FAST_CACHE_TIMEOUT_MS,
    );
    return !Array.isArray(embeddings) || embeddings.length === 0;
  } catch (error: unknown) {
    logger.warn('Could not read the embedding setup; the request goes on', {
      error_class: classifyError(error),
    });
    return false;
  }
};

/**
 * What adding files needs: a storage and an embedding model that somebody chose.
 * Lets through what can't be read.
 */
export const requireFileSetup =
  (keyValueStoreService?: KvGet): RequestHandler =>
  async (req, res, next) => {
    const embeddingMissing = await embeddingIsMissing(
      keyValueStoreService,
      req,
    );
    let storageRefusal: unknown;
    await requireConfirmedStorage(keyValueStoreService)(req, res, (error) => {
      storageRefusal = error;
    });
    if (!embeddingMissing) {
      next(storageRefusal);
      return;
    }
    next(
      await setupRequired(
        req,
        storageRefusal ? ['embedding', 'storage'] : ['embedding'],
      ),
    );
  };

/**
 * What inviting a person needs: an embedding model that somebody chose. A member cannot set one up, so
 * an invited member would only meet a card they cannot act on. Lets through what can't be read.
 */
export const requireEmbeddingModel =
  (keyValueStoreService?: KvGet): RequestHandler =>
  async (req, _res, next) => {
    if (await embeddingIsMissing(keyValueStoreService, req)) {
      next(await setupRequired(req, ['embedding']));
      return;
    }
    next();
  };
