import { useChatStore, ASSISTANT_CTX } from '@/chat/store';
import { ChatApi } from '@/chat/api';
import { AgentsApi } from '@/app/(main)/agents/api';
import type { AvailableLlmModel, ModelOverride, ReasoningEffort } from '@/chat/types';
import { normalizeReasoningEffort } from '@/chat/types';
import type { AgentConfiguredModel } from '@/app/(main)/agents/types';
import { chatModelOptions } from '@/config';
import { isModelInList } from './model-in-list';
import { onSwrNamespaceRevalidate, SWR_NS } from '@/lib/api/swr-cache';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';

/**
 * Freshness window for agent model lists: within this many milliseconds the
 * cached list is reused unless `force: true`. The org list (`ASSISTANT_CTX`) is
 * kept for the session and dropped when an AI-model write invalidates it.
 */
const FRESHNESS_MS = 60_000;

/** In-flight fetch dedupe: one concurrent request per context key at a time. */
const inflight = new Map<string, Promise<AvailableLlmModel[]>>();

/** Agent contexts whose list is the org list (the agent has no models of its own). */
const orgListContexts = new Set<string>();

// Bumped when the org's model config changes: a response started before is not cached.
let configGeneration = 0;

/**
 * Convert an agent-configured model (from AgentsApi.getAgent) into the shared
 * AvailableLlmModel shape used by the org LLM endpoint. This keeps both paths
 * interchangeable for the model selector and the store cache.
 */
export function mapAgentModelToAvailable(model: AgentConfiguredModel): AvailableLlmModel {
  return {
    modelKey: model.modelKey,
    modelName: model.modelName,
    modelFriendlyName: model.modelFriendlyName || model.modelName,
    provider: model.provider,
    isDefault: model.isDefault,
    isReasoning: model.isReasoning,
    isMultimodal: model.isMultimodal,
    modelType: model.modelType,
    ...(model.defaultReasoningEffort && { defaultReasoningEffort: model.defaultReasoningEffort }),
    ...(model.customReasoningEffort && { customReasoningEffort: model.customReasoningEffort }),
  };
}

function toOverride(m: AvailableLlmModel): ModelOverride {
  return {
    modelKey: m.modelKey,
    modelName: m.modelName,
    modelFriendlyName: m.modelFriendlyName || m.modelName,
    modelProvider: m.provider,
  };
}

/** Clear toolbar selection when it no longer exists in `models` (falls back to default). */
function clearSelectedModelIfNotInList(
  ctxKey: string,
  models: AvailableLlmModel[],
): void {
  const s = useChatStore.getState();
  const current = s.settings.selectedModels[ctxKey];
  if (!current) {
    return;
  }
  if (!isModelInList(models, current)) {
    s.setSelectedModelForCtx(ctxKey, null);
  }
}

export interface FetchModelsOptions {
  /** Bypass the freshness window and the in-flight dedupe, forcing a refetch. */
  force?: boolean;
}

/**
 * Thrown when the org-wide LLM list fetch fails while resolving models for an
 * agent context (the agent's own config fetch succeeded — it just has no
 * models of its own, so we fell back to the org list). Lets callers show an
 * accurate error instead of blaming the agent's configuration for a failure
 * that actually happened on the organization models endpoint.
 */
export class OrgModelsFetchError extends Error {
  readonly cause: unknown;

  constructor(cause: unknown) {
    super('Failed to fetch organization-wide AI models');
    this.name = 'OrgModelsFetchError';
    this.cause = cause;
  }
}

/**
 * Fetch, cache, and normalize the model list for a given chat context.
 *
 * - `ctxKey === ASSISTANT_CTX`  → GET org LLMs (`ChatApi.fetchOrgLlmCatalog`)
 * - otherwise the key IS the agentId → GET that agent's configured models
 *
 * Side effects on the chat store:
 *   - Writes the list into `settings.availableModels[ctxKey]`
 *   - Writes the API default into `settings.defaultModels[ctxKey]`
 *   - If the user's `settings.selectedModels[ctxKey]` no longer exists in the
 *     cached or freshly fetched list, it is cleared (falls back to default).
 *     Re-validation also runs on cache hits so hydration from conversation
 *     cannot leave a removed model selected.
 *
 * Fetches for the same ctxKey are deduped and reused while in flight. The org
 * list is then reused for the session (an agent with no models reads it too);
 * agent lists are reused for `FRESHNESS_MS`.
 */
export async function fetchModelsForContext(
  ctxKey: string,
  opts: FetchModelsOptions = {},
): Promise<AvailableLlmModel[]> {
  const store = useChatStore.getState();
  const cached = store.settings.availableModels[ctxKey];

  if (!opts.force && cached && (ctxKey === ASSISTANT_CTX || Date.now() - cached.fetchedAt < FRESHNESS_MS)) {
    clearSelectedModelIfNotInList(ctxKey, cached.models);
    return cached.models;
  }

  // In-flight dedupe always applies — even `force: true` should share an
  // already-running fetch rather than starting a second identical request.
  // `force` only bypasses the freshness window, not concurrency control.
  if (inflight.has(ctxKey)) {
    return inflight.get(ctxKey)!;
  }

  const startedInConfig = configGeneration;
  const stillInSession = captureSession();
  const promise: Promise<AvailableLlmModel[]> = (async () => {
    let models: AvailableLlmModel[];
    let newChatDefault: ModelOverride | null = null;
    let agentDefaultEffort: ReasoningEffort | null = null;
    let usesOrgList = false;
    if (ctxKey === ASSISTANT_CTX) {
      const catalog = await ChatApi.fetchOrgLlmCatalog();
      models = catalog.models;
      newChatDefault = chatModelOptions.newChatDefault(catalog.response, models);
    } else {
      const { agent } = await AgentsApi.getAgent(ctxKey, { quiet: true });
      const agentModels = agent?.models ?? [];
      if (agentModels.length > 0) {
        models = agentModels.map(mapAgentModelToAvailable);
      } else {
        // An agent with no models configured falls back to the organization's
        // default LLM at chat time (see `usesOrgDefault` in the agent API), so
        // show that same org-wide list here instead of an empty/error state.
        usesOrgList = true;
        try {
          // A forced refresh (model picker) must reach the org list this agent shows.
          models = await fetchModelsForContext(ASSISTANT_CTX, opts);
        } catch (err) {
          throw new OrgModelsFetchError(err);
        }
      }
      agentDefaultEffort = normalizeReasoningEffort(
        (agent?.defaultReasoningEffort as ReasoningEffort | undefined) ?? null,
      );
    }

    // A response from before sign-out belongs to the last user: keep it out of the store.
    if (!stillInSession()) return models;
    // The org's models changed while this was in flight: ask again instead of caching the old list.
    // An agent's own models are not the org's, so they are kept.
    if (startedInConfig !== configGeneration && (ctxKey === ASSISTANT_CTX || usesOrgList)) {
      if (inflight.get(ctxKey) === promise) inflight.delete(ctxKey);
      return fetchModelsForContext(ctxKey, opts);
    }

    const s = useChatStore.getState();
    if (ctxKey !== ASSISTANT_CTX) {
      s.setAgentDefaultReasoningEffort(ctxKey, agentDefaultEffort);
      if (usesOrgList) orgListContexts.add(ctxKey);
      else orgListContexts.delete(ctxKey);
    }
    s.setAvailableModelsForCtx(ctxKey, models);
    if (ctxKey === ASSISTANT_CTX) s.setNewChatDefaultModel(newChatDefault);

    // Prefer an explicitly flagged default; otherwise fall back to the first
    // model in the list. Agent configs typically have no `isDefault` flag,
    // and in that case the pill should still show a concrete model name
    // (not the "AI models" placeholder) so users can see what will be used.
    const def = models.find((m) => m.isDefault) ?? models[0] ?? null;
    s.setDefaultModelForCtx(ctxKey, def ? toOverride(def) : null);

    // Invalidate a stale user selection that's no longer in the list for
    // this context (e.g. admin removed the model, or the context was never
    // compatible to begin with — pill falls back to the default).
    clearSelectedModelIfNotInList(ctxKey, models);

    return models;
  })();

  inflight.set(ctxKey, promise);
  try {
    return await promise;
  } finally {
    // A sign-out or invalidation may have put a newer request under this key.
    if (inflight.get(ctxKey) === promise) inflight.delete(ctxKey);
  }
}

/**
 * Drop the cached model list for `ctxKey` so the next `fetchModelsForContext`
 * call refetches from the network. Also cancels any in-flight dedupe entry
 * so a concurrent request won't return stale results.
 *
 * Call this whenever the source of truth for a context's models changes —
 * e.g. after the Agent Builder saves an agent (its `models[]` may have
 * changed, and chat UI opened for that agent must see the fresh list).
 */
export function invalidateModelsForContext(ctxKey: string): void {
  const store = useChatStore.getState();
  const { availableModels } = store.settings;
  if (ctxKey in availableModels) {
    const next = { ...availableModels };
    delete next[ctxKey];
    useChatStore.setState({
      settings: { ...store.settings, availableModels: next },
    });
  }
  inflight.delete(ctxKey);
}

// An AI-model write in Settings changes the org list and every agent list that falls back to it.
onSwrNamespaceRevalidate(SWR_NS.aiModelConfig, () => {
  configGeneration += 1;
  [ASSISTANT_CTX, ...orgListContexts].forEach(invalidateModelsForContext);
  orgListContexts.clear();
});

// The store copy is reset with the chat store; the requests of the last session must not be joined.
onSessionEnd(() => {
  inflight.clear();
  orgListContexts.clear();
});
