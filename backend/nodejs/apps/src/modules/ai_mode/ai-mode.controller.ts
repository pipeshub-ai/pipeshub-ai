import { NextFunction, Response } from 'express';
import { isDeepStrictEqual } from 'util';
import { z } from 'zod';

import { aiModeCardBlockers } from '../../edition';
import {
  currentOrgContext,
  detachedInterval,
  onBound,
} from '../../libs/context/orgContext';
import { BaseError } from '../../libs/errors/base.error';
import { DomainHttpError } from '../../libs/errors/domain-http.error';
import { InternalServerError } from '../../libs/errors/http.errors';
import { markRequestError } from '../../libs/middlewares/access-log.middleware';
import { AuthenticatedUserRequest } from '../../libs/middlewares/types';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { classifyRequestError, levelFor } from '../../libs/utils/error-class';
import { aiModelRoute } from '../configuration_manager/constants/constants';
import {
  AiModelsConfigRepository,
  AiModelsDocumentChanged,
  aiModelsDocDigest,
} from '../configuration_manager/services/aiModelsConfig.repository';
import {
  AiConfigEventProducer,
  Event,
  EventType,
} from '../configuration_manager/services/kafka_events.service';
import type {
  AIModelConfiguration,
  AIModelsConfig,
} from '../configuration_manager/types/ai-models.types';
import { healthCheckModel } from '../configuration_manager/utils/ai-model-health';
import {
  aiModelsRepository,
  type AiModelsSave,
  type AiModelsSaver,
} from '../configuration_manager/utils/ai-models-save';
import type { AppConfig } from '../tokens_manager/config/config';
import {
  AI_MODES,
  CONTRACT_VERSION,
  isPrivateMode,
  REPOINT,
  requiredModelTypes,
  validateOverrides,
  type AiMode,
  type Overrides,
} from './contract';
import {
  CARD_REASONS,
  applyRepoints,
  bucketOf,
  computeDiff,
  currentMode,
  defaultEntry,
  diffHash,
  entryIsLocal,
  hasNonLocalSelection,
  modelBlockers,
  roleEntries,
  storedAiMode,
  unreadableStoredMode,
  type AiModeDiff,
  type StoredAiMode,
} from './preview';
import {
  InvalidDeploymentModeError,
  deploymentFloor,
  privateEndpointsBlocked,
  privateModesAvailable,
} from './release-switch';

const logger = Logger.getInstance({ service: 'AI Mode' });

type Env = Readonly<Record<string, string | undefined>>;

export const AI_MODE_ERROR_CODES = {
  notAvailable: 'AI_MODE_NOT_AVAILABLE',
  contractMismatch: 'AI_MODE_CONTRACT_MISMATCH',
  belowDeploymentFloor: 'AI_MODE_BELOW_DEPLOYMENT_FLOOR',
  cardBlocked: 'AI_MODE_CARD_BLOCKED',
  settingsLocked: 'AI_MODE_SETTINGS_LOCKED',
  diffChanged: 'AI_MODE_DIFF_CHANGED',
  publishFailed: 'AI_MODE_PUBLISH_FAILED',
  healthCheckFailed: 'HEALTH_CHECK_FAILED',
} as const;

/** A refusal of an AI mode request, answered `{error: {code, message, details: {reasons}}}`. */
export class AiModeError extends DomainHttpError {
  constructor(
    code: string,
    message: string,
    statusCode: number,
    reasons?: readonly string[],
  ) {
    super(
      code,
      message,
      statusCode,
      reasons && reasons.length > 0 ? { reasons: [...reasons] } : undefined,
    );
  }
}

const modeSchema = z.enum(AI_MODES as [AiMode, ...AiMode[]]);

const modeRequestBody = z
  .object({
    mode: modeSchema,
    overrides: z.record(z.string().max(64), z.unknown()).prefault({}),
    contractVersion: z.number().int(),
  })
  .strict();

const refineOverrides = (
  body: { mode: AiMode; overrides: Record<string, unknown> },
  ctx: z.RefinementCtx,
): void => {
  for (const problem of validateOverrides(body.mode, body.overrides)) {
    ctx.addIssue({ code: 'custom', message: problem, path: ['overrides'] });
  }
};

export const aiModePreviewSchema = z.object({
  body: modeRequestBody.superRefine(refineOverrides),
});

export const aiModeUpdateSchema = z.object({
  body: modeRequestBody
    .extend({ confirmDiffHash: z.string().min(1).max(128) })
    .strict()
    .superRefine(refineOverrides),
});

interface ModeRequest {
  mode: AiMode;
  overrides: Overrides;
  contractVersion: number;
  confirmDiffHash?: string;
}

/** `AI_MODE_HEALTH_TIMEOUT_MS`, else two minutes: a model on a CPU host can take that long to load and answer. */
export function healthTimeoutMs(env: Env = process.env): number {
  const raw = Number(env.AI_MODE_HEALTH_TIMEOUT_MS);
  return Number.isInteger(raw) && raw > 0 ? raw : 120_000;
}

export const KEEP_ALIVE_MS = 15_000;

type AiModeHandler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

function floorOf(env: Env): AiMode | null {
  try {
    return deploymentFloor(env);
  } catch (error) {
    if (error instanceof InvalidDeploymentModeError) {
      // The deployment is misconfigured: no mode can be read or chosen until it is fixed. The variable's
      // value is in the server's own settings, so it is logged, never repeated to the caller.
      logger.error('ai_mode.deployment_mode.invalid', {
        reason_code: error.reasonCode,
      });
      throw new InternalServerError(
        "This deployment's AI mode setting is not valid. An administrator has to correct it before the AI mode can be read or changed.",
      );
    }
    throw error;
  }
}

/** Why `mode` cannot be chosen now, beside the edition's reasons; empty when it can. */
function modeRefusals(
  mode: AiMode,
  doc: AIModelsConfig | null,
  floor: AiMode | null,
  env: Env,
): string[] {
  if (!isPrivateMode(mode)) {
    return floor ? [CARD_REASONS.belowDeploymentFloor] : [];
  }
  const reasons = modelBlockers(doc);
  if (privateEndpointsBlocked(env))
    reasons.push(CARD_REASONS.privateEndpointsBlocked);
  return reasons;
}

type CardState =
  'hidden' | 'unknown' | 'locked' | 'blocked' | 'available' | 'current';

function cardsFor(
  doc: AIModelsConfig | null,
  current: AiMode | null,
  floor: AiMode | null,
  editionReasons: readonly string[],
  env: Env,
): Record<string, { state: CardState; reasons: string[] }> {
  const offered = privateModesAvailable(env);
  // The advice names a move: it is given only while a change would still move the language model to a local one
  // (which the change health-checks first, as it does the local models it keeps).
  const llmCheckPending = !entryIsLocal('llm', defaultEntry(doc, 'llm'));
  const cards: Record<string, { state: CardState; reasons: string[] }> = {};
  for (const mode of AI_MODES) {
    if (mode === current) {
      cards[mode] = { state: 'current', reasons: [] };
    } else if (isPrivateMode(mode) && !offered) {
      cards[mode] = { state: 'hidden', reasons: [] };
    } else if (editionReasons.includes(CARD_REASONS.settingsLocked)) {
      cards[mode] = { state: 'locked', reasons: [...editionReasons] };
    } else {
      const reasons = [
        ...editionReasons,
        ...modeRefusals(mode, doc, floor, env),
      ];
      cards[mode] =
        reasons.length > 0
          ? { state: 'blocked', reasons }
          : {
              state: 'available',
              reasons:
                isPrivateMode(mode) && llmCheckPending
                  ? [CARD_REASONS.llmHealthUnknown]
                  : [],
            };
    }
  }
  return cards;
}

/** The org the request acts for, from the context the auth middleware bound; never from the request user. */
const currentOrg = (): string => String(currentOrgContext().orgId);

/** GET /ai-mode: the stored and effective mode, and what each mode's card shows. */
export const getAiMode =
  (store: KeyValueStoreService, env: Env = process.env): AiModeHandler =>
  async (_req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const floor = floorOf(env);
      const { config: doc, digest } = await new AiModelsConfigRepository(
        store,
      ).readWithDigest();
      const stored = storedAiMode(doc);
      // A stored mode this version cannot read is reported as unknown (an extensible `source`), never as cloud.
      const unreadable = stored ? null : unreadableStoredMode(doc);
      const current = currentMode(stored, floor, unreadable);
      const source =
        stored && (isPrivateMode(stored.mode) || !floor)
          ? 'stored'
          : unreadable !== null
            ? 'unknown'
            : floor
              ? 'env'
              : 'default';
      const editionReasons = await aiModeCardBlockers(currentOrg());
      res.status(200).json({
        stored: stored
          ? {
              mode: stored.mode,
              overrides: stored.overrides,
              contractVersion: stored.contractVersion,
            }
          : null,
        effective: {
          mode: current.mode,
          source,
          degraded: unreadable !== null,
          clampedFrom: null,
        },
        deploymentFloor: floor,
        privateModesAvailable: privateModesAvailable(env),
        contractVersion: CONTRACT_VERSION,
        // No card is current while the stored mode is one this version cannot read.
        cards: cardsFor(
          doc,
          unreadable !== null ? null : current.mode,
          floor,
          editionReasons,
          env,
        ),
        custom:
          Object.keys(stored?.overrides ?? {}).length > 0 ||
          (isPrivateMode(current.mode) && hasNonLocalSelection(doc)),
        // The same name a preview gives the document, so a client can tell two reads saw one document.
        docDigest: digest,
      });
    } catch (error) {
      next(error);
    }
  };

/** The refusals shared by the preview and the save, in the order the API documents them. */
async function refuseUnlessAllowed(
  body: ModeRequest,
  doc: AIModelsConfig | null,
  orgId: string,
  env: Env,
): Promise<void> {
  if (isPrivateMode(body.mode) && !privateModesAvailable(env)) {
    throw new AiModeError(
      AI_MODE_ERROR_CODES.notAvailable,
      'Private AI modes are not offered on this deployment.',
      403,
    );
  }
  if (body.contractVersion !== CONTRACT_VERSION) {
    throw new AiModeError(
      AI_MODE_ERROR_CODES.contractMismatch,
      'This page was built for another version of the AI modes. Reload it and try again.',
      409,
    );
  }
  const floor = floorOf(env);
  if (floor && !isPrivateMode(body.mode)) {
    throw new AiModeError(
      AI_MODE_ERROR_CODES.belowDeploymentFloor,
      'This deployment runs a private AI mode, so the cloud mode cannot be chosen.',
      409,
    );
  }
  const editionReasons = await aiModeCardBlockers(orgId);
  if (editionReasons.includes(CARD_REASONS.settingsLocked)) {
    throw new AiModeError(
      AI_MODE_ERROR_CODES.settingsLocked,
      'The AI mode cannot be changed for this organization.',
      409,
      editionReasons,
    );
  }
  const reasons = [
    ...editionReasons,
    ...modeRefusals(body.mode, doc, floor, env),
  ];
  if (reasons.length > 0) {
    throw new AiModeError(
      AI_MODE_ERROR_CODES.cardBlocked,
      'This AI mode cannot be chosen until the reasons listed are fixed.',
      409,
      reasons,
    );
  }
}

function plan(
  doc: AIModelsConfig | null,
  body: ModeRequest,
  env: Env,
): { diff: AiModeDiff; stored: StoredAiMode | null } {
  const stored = storedAiMode(doc);
  const current = currentMode(stored, floorOf(env), unreadableStoredMode(doc));
  return {
    diff: computeDiff(doc, current, {
      mode: body.mode,
      overrides: body.overrides,
    }),
    stored,
  };
}

/** POST /ai-mode/preview: what choosing the mode would change, and the hash a save must confirm. */
export const previewAiMode =
  (store: KeyValueStoreService, env: Env = process.env): AiModeHandler =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const body = req.body as ModeRequest;
      const { config: doc, digest } = await new AiModelsConfigRepository(
        store,
      ).readWithDigest();
      await refuseUnlessAllowed(body, doc, currentOrg(), env);
      const { diff } = plan(doc, body, env);
      res.status(200).json({
        diff,
        diffHash: diffHash(diff, digest, body),
        docDigest: digest,
      });
    } catch (error) {
      next(error);
    }
  };

function writeSse(res: Response, event: string, data: unknown): void {
  res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}

function startStream(res: Response): void {
  res.setHeader('Content-Type', 'text/event-stream; charset=utf-8');
  res.setHeader('Cache-Control', 'no-cache');
  res.setHeader('Connection', 'keep-alive');
  res.flushHeaders();
}

/** Tells the LLM consumers to reload; false, logged, when the broker did not take the event. */
async function publishLlmConfigured(
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
): Promise<boolean> {
  // The embedder is never moved by a mode, so only the LLM consumers reload.
  const event: Event = {
    eventType: EventType.LLMConfiguredEvent,
    timestamp: Date.now(),
    payload: {
      credentialsRoute: `${appConfig.cmBackend}/${aiModelRoute}`,
    },
  };
  try {
    await eventService.start();
    await eventService.publishEvent(event);
    await eventService.stop();
    return true;
  } catch (error) {
    logger.error('broker.event.publish_failed', {
      event_type: event.eventType,
      error,
    });
    return false;
  }
}

/**
 * The job's last event. A saved mode reaches the query rewriter's cached LLM only through the reload event, so a
 * failed publish is reported, not answered as done; sending the same request again publishes it again.
 */
async function finish(
  res: Response,
  eventService: AiConfigEventProducer,
  appConfig: AppConfig,
  done: Record<string, unknown>,
): Promise<void> {
  if (await publishLlmConfigured(eventService, appConfig)) {
    writeSse(res, 'done', done);
  } else {
    markRequestError(res, 'unavailable');
    writeSse(res, 'error', { code: AI_MODE_ERROR_CODES.publishFailed });
  }
  res.end();
}

const entryOf = (
  doc: AIModelsConfig | null,
  modelType: string,
  modelKey: string,
): AIModelConfiguration | undefined =>
  bucketOf(doc, modelType).find((m) => m.modelKey === modelKey);

/**
 * The models a change must find answering, once each, with the type they are checked as: what the diff moves
 * something to, and the models it keeps as a default or a role for each type the target mode requires and moves
 * (a local model kept from an earlier switch may have gone away since).
 */
function checkTargets(
  doc: AIModelsConfig | null,
  diff: AiModeDiff,
  mode: AiMode,
): Array<{ modelType: string; modelKey: string }> {
  const seen = new Set<string>();
  const out: Array<{ modelType: string; modelKey: string }> = [];
  const add = (modelType: string | undefined, modelKey: string): void => {
    if (!modelType || seen.has(`${modelType}/${modelKey}`)) return;
    seen.add(`${modelType}/${modelKey}`);
    out.push({ modelType, modelKey });
  };
  for (const { modelType, to } of diff.defaults) add(modelType, to);
  for (const { role, to } of diff.roles)
    add(doc?.modelRoles?.[role]?.modelType, to);
  const kept = requiredModelTypes(mode).filter((t) =>
    REPOINT.targets.includes(t),
  );
  for (const modelType of kept) {
    const current = defaultEntry(doc, modelType);
    if (current && !diff.defaults.some((d) => d.modelType === modelType))
      add(modelType, current.modelKey);
  }
  const movedRoles = new Set(diff.roles.map((r) => r.role));
  for (const [role, { modelType, modelKey }] of roleEntries(doc)) {
    if (
      !movedRoles.has(role) &&
      kept.includes(modelType) &&
      entryOf(doc, modelType, modelKey)
    )
      add(modelType, modelKey);
  }
  return out;
}

/** What the save changes, for its audit entry: the mode, each type whose default moves, and the roles. */
const changedParts = (diff: AiModeDiff): string[] => [
  'aiMode',
  ...new Set(diff.defaults.map((d) => d.modelType)),
  ...(diff.roles.length > 0 ? ['roles'] : []),
];

const matchesTarget = (
  stored: StoredAiMode | null,
  body: ModeRequest,
): boolean =>
  !!stored &&
  stored.mode === body.mode &&
  isDeepStrictEqual(stored.overrides, body.overrides);

/**
 * PUT /ai-mode: refusals and the no-op answer as JSON or a one-event stream,
 * then the change as a stream: health checks, one compare-and-set, the event.
 */
export const updateAiMode =
  (
    store: KeyValueStoreService,
    save: AiModelsSave,
    eventService: AiConfigEventProducer,
    appConfig: AppConfig,
    env: Env = process.env,
  ): AiModeHandler =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    let streaming = false;
    let keepAlive: NodeJS.Timeout | undefined;
    try {
      const body = req.body as ModeRequest;
      // Attached before the first await, so a client that leaves during the reads below is seen too. An object,
      // not a `let`: the close listener sets it while the job awaits. A socket's close is emitted outside any
      // request: the listener runs in the request it was attached in.
      const client = { aborted: false };
      onBound(res, 'close', () => {
        if (!res.writableEnded) client.aborted = true;
      });
      const repo = new AiModelsConfigRepository(store);
      const { config: doc, digest } = await repo.readWithDigest();
      await refuseUnlessAllowed(body, doc, currentOrg(), env);
      const { diff, stored } = plan(doc, body, env);

      if (
        matchesTarget(stored, body) &&
        diff.roles.length === 0 &&
        diff.defaults.length === 0
      ) {
        startStream(res);
        // Nothing to save, but an earlier change's reload event may never have been delivered.
        await finish(res, eventService, appConfig, {
          changed: false,
          mode: body.mode,
          docDigest: digest,
        });
        return;
      }
      if (diffHash(diff, digest, body) !== body.confirmDiffHash) {
        throw new AiModeError(
          AI_MODE_ERROR_CODES.diffChanged,
          'The AI model settings changed since this preview. Preview the change again.',
          409,
        );
      }

      startStream(res);
      streaming = true;
      // The tick only writes a comment to this response, so it carries no org (the detached_work rule).
      keepAlive = detachedInterval(
        () => res.write(': keep-alive\n\n'),
        KEEP_ALIVE_MS,
      );
      const fail = (data: Record<string, unknown>): void => {
        writeSse(res, 'error', data);
        res.end();
      };

      writeSse(res, 'progress', { step: 'validating' });
      const targets = checkTargets(doc, diff, body.mode);
      if (targets.length > 0)
        writeSse(res, 'progress', { step: 'health_check' });
      for (const { modelType, modelKey } of targets) {
        if (client.aborted) return;
        const entry = entryOf(doc, modelType, modelKey);
        let health: Awaited<ReturnType<typeof healthCheckModel>> | undefined;
        try {
          health =
            entry &&
            (await healthCheckModel(
              appConfig,
              req.headers as Record<string, string>,
              modelType,
              entry.provider,
              // stored entries are not validated: one may have no configuration
              (entry.configuration as Record<string, unknown> | undefined) ??
                {},
              {
                isMultimodal: entry.isMultimodal,
                isReasoning: entry.isReasoning,
                isDefault: true,
                contextLength: entry.contextLength,
                ...(entry.locality === 'local'
                  ? { locality: 'local' as const }
                  : {}),
              },
              healthTimeoutMs(env),
            ));
        } catch (error) {
          markRequestError(res, classifyRequestError(error, 500));
          logger.warn('ai_model.health_check.failed', {
            model_type: modelType,
            provider: entry?.provider,
            error_class: classifyRequestError(error, 500),
          });
          fail({ code: AI_MODE_ERROR_CODES.healthCheckFailed, modelKey });
          return;
        }
        const unavailable = health?.unavailable;
        if (unavailable instanceof BaseError) {
          // The AI service answered 503 before the check ran (`unavailableBeforeCheck`): it says nothing about the
          // model, so it is not HEALTH_CHECK_FAILED. Relayed as the other health-check routes relay it (the 503, the
          // sentence only when it is one we wrote, Retry-After), in the error event since this stream already answered 200.
          const errorClass = classifyRequestError(unavailable, 503);
          markRequestError(res, errorClass);
          logger.warn('ai_model.health_check.failed', {
            model_type: modelType,
            provider: entry?.provider,
            error_class: errorClass,
          });
          const retryAfter: unknown = unavailable.metadata?.retryAfter;
          fail({
            code: unavailable.code,
            status: 503,
            message: unavailable.message,
            ...(typeof retryAfter === 'string' ? { retryAfter } : {}),
            modelKey,
          });
          return;
        }
        if (!health?.ok) {
          markRequestError(res, 'bad_request');
          // The provider's words can quote the key, so they are neither logged nor sent.
          logger.warn('ai_model.health_check.failed', {
            model_type: modelType,
            provider: entry?.provider,
          });
          fail({ code: AI_MODE_ERROR_CODES.healthCheckFailed, modelKey });
          return;
        }
      }
      if (client.aborted) return;

      // From here the job runs to the end whether or not the client stays.
      writeSse(res, 'progress', { step: 'saving' });
      const by = req as AiModelsSaver;
      const target = {
        mode: body.mode,
        overrides: body.overrides,
        contractVersion: CONTRACT_VERSION,
      };
      const changed = changedParts(diff);
      // The digest of the last write this job tried, taken before the save, whose reply can be lost. Only the last
      // can have landed: once one lands, the next attempt finds a document other than the confirmed one and stops.
      const tried: { digest?: string } = {};
      const recordingSave: AiModelsSave = (...args) => {
        tried.digest = aiModelsDocDigest(args[2]);
        return save(...args);
      };
      let reconciled: { audited: boolean } | null = null;
      try {
        await aiModelsRepository(
          store,
          recordingSave,
          by,
          changed,
        ).mutateIfDigest(digest, (fresh) => {
          // The digest pins the document, so this is the diff that was confirmed and checked.
          const again = plan(fresh, body, env).diff;
          if (diffHash(again, digest, body) !== body.confirmDiffHash)
            throw new AiModelsDocumentChanged();
          applyRepoints(fresh, again);
          (fresh as Record<string, unknown>).aiMode = {
            ...target,
            appliedPreset: {
              diffHash: body.confirmDiffHash,
              at: new Date().toISOString(),
              by: String(req.user?.userId ?? ''),
            },
          };
        });
      } catch (error) {
        // The write may have landed even though the call failed (a store can apply a compare-and-set and lose its
        // reply; etcd and PostgreSQL then answer false, and the retry finds this job's own document as a change):
        // read what is stored before answering.
        const reread = tried.digest
          ? await repo.readWithDigest().catch(() => null)
          : null;
        const ours = !!reread && reread.digest === tried.digest;
        const conflict = error instanceof AiModelsDocumentChanged;
        // With a write tried and no reread, it may have landed: that is the unknown outcome below, not a conflict.
        if (conflict && (!tried.digest || (reread && !ours))) {
          markRequestError(res, 'conflict');
          fail({ code: AI_MODE_ERROR_CODES.diffChanged });
          return;
        }
        const after = reread?.config ?? null;
        const appliedHash = (
          after as {
            aiMode?: { appliedPreset?: { diffHash?: unknown } };
          } | null
        )?.aiMode?.appliedPreset?.diffHash;
        // A later writer may have kept this job's mode: the change landed under that writer's document.
        const confirmed =
          !conflict &&
          matchesTarget(storedAiMode(after), body) &&
          appliedHash === body.confirmDiffHash;
        if (!reread || !(ours || confirmed)) {
          const errorClass = classifyRequestError(error, 500);
          markRequestError(res, errorClass);
          logger[levelFor(errorClass)]('ai_mode.save.failed', {
            error_class: errorClass,
            error,
          });
          fail({
            code:
              error instanceof BaseError && error.statusCode < 500
                ? error.code
                : 'AI_MODE_SAVE_FAILED',
          });
          return;
        }
        // The landed write's audit entry (and the deployment revision moved with it) went with the failed call:
        // record them now through the same save, as a compare-and-set of the stored document onto itself.
        const stored = reread.ciphertext as string;
        let audited = false;
        let failure: unknown;
        try {
          audited = await save(by, stored, stored, after, changed);
        } catch (error) {
          failure = error;
        }
        if (!audited) {
          logger.error('ai_mode.save.unaudited', {
            error_class:
              failure === undefined
                ? 'conflict'
                : classifyRequestError(failure, 500),
          });
        }
        reconciled = { audited };
      }

      writeSse(res, 'progress', { step: 'publishing' });
      await finish(res, eventService, appConfig, {
        changed: true,
        mode: body.mode,
        // The digest of this job's own write, never of a reread: a later writer's document may be stored by now.
        docDigest: tried.digest ?? aiModelsDocDigest(null),
        ...(reconciled ? { reconciled: true, ...reconciled } : {}),
      });
    } catch (error) {
      if (!streaming) {
        next(error);
        return;
      }
      const errorClass = classifyRequestError(error, 500);
      markRequestError(res, errorClass);
      logger[levelFor(errorClass)]('ai_mode.save.failed', {
        error_class: errorClass,
        error,
      });
      writeSse(res, 'error', { code: 'AI_MODE_SAVE_FAILED' });
      res.end();
    } finally {
      if (keepAlive) clearInterval(keepAlive);
    }
  };
