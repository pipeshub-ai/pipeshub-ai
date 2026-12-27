import { useChatStore, ASSISTANT_CTX } from '@/chat/store';
import { chatModelOptions } from '@/config';
import { fetchModelsForContext } from './fetch-models-for-context';
import { isModelInList } from './model-in-list';
import type {
  AgentStrategy,
  AvailableLlmModel,
  Conversation,
  ModelInfo,
  ModelOverride,
} from '@/chat/types';

/**
 * Resolves the model settings that should drive the input toolbar, preferring
 * the server conversation envelope and falling back to the latest message
 * with `modelInfo` when the envelope is missing.
 */
export function pickModelInfoFromConversationBundle(detail: {
  modelInfo?: ModelInfo;
  messages?: Array<{ modelInfo?: ModelInfo } | null | undefined> | null;
}): ModelInfo | undefined {
  if (detail.modelInfo) {
    return detail.modelInfo;
  }
  const list = detail.messages;
  if (!list?.length) {
    return undefined;
  }
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const m = list[i];
    if (m?.modelInfo) {
      return chatModelOptions.selectionForAnswer(m.modelInfo);
    }
  }
  return undefined;
}

/**
 * Find `modelInfo` for a conversation id from in-memory list rows (GET
 * /conversations or agent list). Used to hydrate the toolbar before history
 * fetch completes.
 */
export function findModelInfoInConversationLists(
  state: {
    conversations: Conversation[];
    sharedConversations: Conversation[];
    agentConversations: Conversation[];
  },
  conversationId: string,
  forAgentId: string | null | undefined
): ModelInfo | undefined {
  if (forAgentId?.trim()) {
    const fromAgent = state.agentConversations.find((c) => c.id === conversationId);
    return fromAgent?.modelInfo;
  }
  const row =
    state.conversations.find((c) => c.id === conversationId) ??
    state.sharedConversations.find((c) => c.id === conversationId);
  return row?.modelInfo;
}

function modelInfoToOverride(m: ModelInfo): ModelOverride {
  return {
    modelKey: m.modelKey,
    modelName: m.modelName,
    modelFriendlyName: m.modelFriendlyName || m.modelName,
  };
}

/**
 * When the API omits `modelFriendlyName` but provides `modelKey` + `modelName`,
 * resolve the display name (and provider) from the org model list for this
 * context — same source as the model selector.
 */
function buildModelOverrideFromInfoAndCatalog(
  modelInfo: ModelInfo,
  models: AvailableLlmModel[] | undefined
): ModelOverride {
  const fromApi = modelInfo.modelFriendlyName?.trim();
  if (fromApi) {
    return {
      modelKey: modelInfo.modelKey,
      modelName: modelInfo.modelName,
      modelFriendlyName: fromApi,
    };
  }
  const k = modelInfo.modelKey?.trim();
  const n = modelInfo.modelName?.trim();
  if (k && n && models?.length) {
    const found = models.find(
      (m) => m.modelKey === k && m.modelName === n
    );
    if (found) {
      return {
        modelKey: k,
        modelName: n,
        modelFriendlyName: found.modelFriendlyName || n,
        modelProvider: found.provider,
      };
    }
  }
  return modelInfoToOverride(modelInfo);
}

/**
 * The label a message shows for its model: the configured display name from any loaded catalog
 * (matched by key and model), else what the message stored. Older messages stored the raw model
 * name as their display name, so the catalog wins when it knows the model.
 */
export function modelDisplayLabel(
  modelInfo: ModelInfo | undefined,
  models: AvailableLlmModel[]
): string {
  if (!modelInfo) return '';
  const k = modelInfo.modelKey?.trim();
  const n = modelInfo.modelName?.trim();
  const found = k && n ? models.find((m) => m.modelKey === k && m.modelName === n) : undefined;
  return found?.modelFriendlyName?.trim() || modelInfo.modelFriendlyName?.trim() || modelInfo.modelName || '';
}

/** When the catalog is already loaded, detect conversation models removed from the org/agent list. */
function isConversationModelInCatalog(
  modelInfo: ModelInfo,
  models: AvailableLlmModel[] | undefined,
): boolean {
  const k = modelInfo.modelKey?.trim();
  const n = modelInfo.modelName?.trim();
  if (!k || !n || !models?.length) {
    return true;
  }
  return isModelInList(models, modelInfo);
}

function mapApiSegmentToAgentStrategy(
  seg: string
): AgentStrategy {
  switch (seg) {
    case 'auto':
      return 'auto';
    case 'planExecute':
      return 'plan-execute';
    case 'deep':
      return 'deep';
    case 'quick':
    case 'verification':
    default:
      return 'quick';
  }
}

type ChatStoreState = ReturnType<typeof useChatStore.getState>;

function applyModeAndStrategy(
  store: ChatStoreState,
  mode: string,
  isAgentContext: boolean
): void {
  const hasAgentPrefix = mode.startsWith('agent:');
  const agentSegment = hasAgentPrefix
    ? mode.slice(6)
    : isAgentContext
      ? mode
      : null;

  if (agentSegment !== null) {
    store.setQueryMode('agent');
    store.setAgentStrategy(mapApiSegmentToAgentStrategy(agentSegment));
    store.setMode('chat');
    return;
  }

  // Universal agent mode (main chat, no scoped agent): the frontend sends
  // chatMode='agent' (no colon/strategy suffix), and that bare string is
  // persisted on modelInfo. Restore agent mode without changing strategy.
  if (mode === 'agent') {
    store.setQueryMode('agent');
    store.setMode('chat');
    return;
  }

  // If the current mode is already 'agent' (universal agent) and the backend
  // returned a known strategy name (e.g. 'quick'), preserve agent mode —
  // the backend simply confirms which strategy was used, not that the user
  // should be switched to Internal Search.
  const KNOWN_STRATEGIES = ['auto', 'quick', 'planExecute', 'verification', 'deep'];
  if (store.settings.queryMode === 'agent' && KNOWN_STRATEGIES.includes(mode)) {
    store.setAgentStrategy(mapApiSegmentToAgentStrategy(mode));
    return;
  }

  // An older chat (`internal_search`, `web_search`, `image`) opens in agent mode too. Nothing in the app chooses those
  // modes now, and settings outlive the chat: leaving them here would carry over to the next new chat.
  store.setQueryMode('agent');
  store.setMode('chat');
}

async function refreshSelectedModelFromCatalog(
  modelInfo: ModelInfo,
  ctxKey: string
): Promise<void> {
  try {
    const models = await fetchModelsForContext(ctxKey);
    if (!isModelInList(models, modelInfo)) {
      // Conversation still references a model that was removed from the org/agent
      // list — clear selection so the toolbar shows the default from the catalog.
      useChatStore.getState().setSelectedModelForCtx(ctxKey, null);
      return;
    }

    useChatStore.getState().setSelectedModelForCtx(
      ctxKey,
      buildModelOverrideFromInfoAndCatalog(modelInfo, models)
    );
  } catch {
    // Keep optimistic value from cached catalog if refresh fails.
  }
}

/**
 * Applies API `modelInfo` to global chat settings for `ctxKey` and refreshes
 * the LLM list so the selector stays consistent with
 * `fetchModelsForContext` invalidation rules.
 *
 * Agent conversations (`ctxKey` !== {@link ASSISTANT_CTX}) return plain
 * `chatMode` segments from the API (`auto`, `quick`, `planExecute`, `deep`,
 * or the legacy `verification` alias) on conversation rows and in history —
 * not `agent:<segment>`. Map those to query mode Agent and the corresponding
 * strategy. Main assistant chat keeps using `agent:`-prefixed modes and
 * `quick` for the default panel.
 */
export function applyConversationModelInfoToStore(
  modelInfo: ModelInfo | null | undefined,
  ctxKey: string
): void {
  if (!modelInfo) {
    return;
  }

  const store = useChatStore.getState();
  const mode = (modelInfo.chatMode || 'quick').trim();
  applyModeAndStrategy(store, mode, ctxKey !== ASSISTANT_CTX);

  const cached = store.settings.availableModels[ctxKey]?.models;
  const ovr = buildModelOverrideFromInfoAndCatalog(modelInfo, cached);
  if (isConversationModelInCatalog(modelInfo, cached)) {
    store.setSelectedModelForCtx(ctxKey, ovr);
  } else {
    store.setSelectedModelForCtx(ctxKey, null);
  }

  // The conversation's recorded effort is not restored: it is never cleared
  // when a later turn sends none, so an old "high" would come back for good.
  // The history load restores the last question's own effort instead.

  void refreshSelectedModelFromCatalog(modelInfo, ctxKey);
}
