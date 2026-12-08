/**
 * `GET /configurationManager/ai-models` bodies in the shape the Node API sends them
 * (`getAIModelsProviders`, schema `GetAIModelsProvidersResponse`): `models` is the stored document,
 * so beside one list per model type it always carries `modelRoles` (an object) once anything is
 * stored, and `aiMode` (an object) once a mode was saved. Only the `models` member is used here.
 */

const EMPTY_LISTS = {
  ocr: [],
  embedding: [],
  slm: [],
  llm: [],
  reasoning: [],
  multiModal: [],
  imageGeneration: [],
  tts: [],
  stt: [],
  decision: [],
};

const LOCAL_LLM = {
  provider: 'openAICompatible',
  configuration: { model: 'qwen-local', modelFriendlyName: 'Local Qwen', endpoint: 'http://10.0.0.5:8080/v1' },
  modelKey: 'k-local',
  isMultimodal: false,
  isReasoning: false,
  isDefault: false,
  contextLength: null,
  configuredFields: ['apiKey', 'endpoint', 'model', 'modelFriendlyName'],
  locality: 'local',
};

const CLOUD_LLM = {
  provider: 'openAI',
  configuration: { model: 'gpt-4o-mini' },
  modelKey: 'k-cloud',
  isMultimodal: true,
  isReasoning: false,
  isDefault: true,
  configuredFields: ['apiKey', 'model'],
};

const EMBEDDER = {
  provider: 'default',
  configuration: { model: 'bge-m3', modelFriendlyName: 'Built-in embedder' },
  modelKey: 'k-embed',
  isDefault: true,
};

/** No document stored yet: the controller answers fixed empty lists and no `modelRoles`. */
export const NO_MODELS = { status: 'success', models: { ...EMPTY_LISTS }, message: 'No AI models found' };

/** One model, release switch off, no mode ever saved: `modelRoles` is `{}` and there is no `aiMode`. */
export const ONE_MODEL_SWITCH_OFF = {
  status: 'success',
  models: { modelRoles: {}, ...EMPTY_LISTS, llm: [CLOUD_LLM] },
  message: 'AI models retrieved successfully',
};

/** Several models, roles assigned, a saved mode. */
export const SEVERAL_MODELS_WITH_MODE = {
  status: 'success',
  models: {
    ...EMPTY_LISTS,
    llm: [CLOUD_LLM, LOCAL_LLM],
    embedding: [EMBEDDER],
    modelRoles: { indexing: { modelType: 'llm', modelKey: 'k-local' } },
    aiMode: {
      mode: 'cpu',
      overrides: {},
      contractVersion: 1,
      appliedPreset: { diffHash: 'sha256:abc', at: '2026-12-01T10:00:00.000Z', by: 'u1' },
    },
  },
  message: 'AI models retrieved successfully',
};

/** A mode this build does not know, saved by a newer release. */
export const UNKNOWN_MODE = {
  status: 'success',
  models: {
    ...EMPTY_LISTS,
    llm: [LOCAL_LLM],
    modelRoles: {},
    aiMode: { mode: 'gpu_xl', overrides: { future: true }, contractVersion: 2 },
  },
  message: 'AI models retrieved successfully',
};

/** Fields an older or hand-edited document can hold: legacy prompt strings, nulls, junk entries. */
export const ODD_FIELDS = {
  status: 'success',
  models: {
    ...EMPTY_LISTS,
    llm: [null, 7, 'k-text', ['nested'], { provider: 'openAI' }, { modelKey: 'k-bare' }, { ...CLOUD_LLM, configuration: null }],
    embedding: null,
    ocr: 'not a list',
    customSystemPrompt: 'You are helpful.',
    modelRoles: null,
    aiMode: 'cpu',
    somethingNew: { nested: [1, 2, 3] },
  },
  message: 'AI models retrieved successfully',
};

export const ALL_SHAPES = { NO_MODELS, ONE_MODEL_SWITCH_OFF, SEVERAL_MODELS_WITH_MODE, UNKNOWN_MODE, ODD_FIELDS };
