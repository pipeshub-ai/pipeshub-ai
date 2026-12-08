import type { TFunction } from 'i18next';
import {
  isKnownReason,
  type AiModeCardState,
  type AiModeLiveness,
  type AiModeProgress,
  type AiModeRefusal,
  type AiModeSource,
} from './ai-mode-types';

/**
 * Words for a value the server or the contract sent. A value this build has no words for reads
 * as the generic "Unavailable", and `rawId` keeps what was sent so an admin can quote it.
 */
export interface AiModeTerm {
  text: string;
  rawId: string | null;
}

const worded = (text: string): AiModeTerm => ({ text, rawId: null });
const unworded = (t: TFunction, raw: string | null | undefined): AiModeTerm => ({
  text: t('workspace.aiModels.aiMode.unavailable'),
  rawId: raw ? raw : null,
});

const BASE = 'workspace.aiModels.aiMode';

export function aiModeName(t: TFunction, mode: string): string {
  switch (mode) {
    case 'cloud':
      return t('workspace.aiModels.aiMode.modes.cloud.name');
    case 'cpu':
      return t('workspace.aiModels.aiMode.modes.cpu.name');
    case 'gpu_small':
      return t('workspace.aiModels.aiMode.modes.gpu_small.name');
    case 'gpu_large':
      return t('workspace.aiModels.aiMode.modes.gpu_large.name');
    default:
      return t('workspace.aiModels.aiMode.modes.unrecognised', { mode });
  }
}

export function aiModeDescription(t: TFunction, mode: string): string {
  switch (mode) {
    case 'cloud':
      return t('workspace.aiModels.aiMode.modes.cloud.description');
    case 'cpu':
      return t('workspace.aiModels.aiMode.modes.cpu.description');
    case 'gpu_small':
      return t('workspace.aiModels.aiMode.modes.gpu_small.description');
    case 'gpu_large':
      return t('workspace.aiModels.aiMode.modes.gpu_large.description');
    default:
      return t('workspace.aiModels.aiMode.unavailable');
  }
}

export function aiModeStateTerm(t: TFunction, state: AiModeCardState, rawState?: string): AiModeTerm {
  return state === 'unavailable' ? unworded(t, rawState) : worded(t(`${BASE}.states.${state}`));
}

export function aiModeSourceTerm(t: TFunction, source: AiModeSource, rawSource?: string): AiModeTerm {
  return source === 'unavailable' ? unworded(t, rawSource) : worded(t(`${BASE}.sources.${source}`));
}

export function aiModeReasonTerm(t: TFunction, code: string): AiModeTerm {
  return isKnownReason(code) ? worded(t(`${BASE}.reasons.${code}`)) : unworded(t, code);
}

export function aiModeLivenessTerm(t: TFunction, liveness: AiModeLiveness, rawLiveness?: string): AiModeTerm {
  return liveness === 'unavailable' ? unworded(t, rawLiveness) : worded(t(`${BASE}.liveness.${liveness}`));
}

export function aiModeStepTerm(t: TFunction, progress: AiModeProgress): AiModeTerm {
  return progress.step === 'unavailable' ? unworded(t, progress.rawStep) : worded(t(`${BASE}.steps.${progress.step}`));
}

/**
 * What a refusal says to the admin. A known code is worded from the catalogue, never the server;
 * an unknown one is the generic sentence with the raw code (the caller may add the server's own
 * sentence, `refusal.message`, below it).
 */
export function aiModeRefusalTerm(t: TFunction, refusal: AiModeRefusal): AiModeTerm {
  switch (refusal.code) {
    case 'unavailable':
      return { text: t('workspace.aiModels.aiMode.errors.unavailable'), rawId: refusal.rawCode ?? null };
    case 'HEALTH_CHECK_FAILED':
      return worded(
        refusal.model
          ? t('workspace.aiModels.aiMode.errors.HEALTH_CHECK_FAILED_model', { model: refusal.model })
          : t('workspace.aiModels.aiMode.errors.HEALTH_CHECK_FAILED'),
      );
    default:
      return worded(t(`${BASE}.errors.${refusal.code}`));
  }
}

/** Override keys and policy paths that have words; a dotted one nests in the catalogue (`settings.retrieval.keepMax`). */
const SETTINGS = new Set([
  'webSearch',
  'webSearchDefault',
  'agentChatMode',
  'rerankTopN',
  'keepMax',
  'promptProfile',
  'reasoning',
  'locality',
  'builtAgents',
  'sideCalls',
  'rerankerClass',
  'ocrClass',
  'indexing.classify',
  'indexing.imageDescription',
  'indexing.knowledge',
  'indexing.ner',
  'indexing.relations',
  'indexing.tableLlm',
  'retrieval.rerankTopN',
  'retrieval.keepMax',
  'retrieval.sparseList',
]);

/** The contract's vocabularies whose values have words, by the setting (key or path) that takes them. */
const VALUE_WORDS: Record<string, readonly string[]> = {
  locality: ['any', 'local_only'],
  agentChatMode: ['agent', 'quick'],
  sideCalls: ['compaction', 'concept', 'critics', 'expansion', 'grep', 'intent', 'planner', 'rewrite', 'verifier'],
  promptProfile: ['standard', 'compact_plus', 'compact'],
  rerankerClass: ['admin', 'none', 'cpu_small', 'gpu_base', 'gpu_large'],
  ocrClass: ['admin', 'cpu', 'gpu_local'],
  reasoning: ['admin', 'off', 'low', 'on'],
};

export function aiModeSettingLabel(t: TFunction, key: string): AiModeTerm {
  return SETTINGS.has(key) ? worded(t(`${BASE}.settings.${key}`)) : unworded(t, key);
}

function joinTerms(terms: AiModeTerm[]): AiModeTerm {
  const raw = terms.map((term) => term.rawId).filter((id): id is string => id !== null);
  return { text: terms.map((term) => term.text).join(', '), rawId: raw.length > 0 ? raw.join(', ') : null };
}

/** A setting's value: on/off, a number, the default, or a word from the setting's vocabulary. */
export function aiModeValueTerm(t: TFunction, key: string, value: unknown): AiModeTerm {
  if (value === true) return worded(t('workspace.aiModels.aiMode.values.on'));
  if (value === false) return worded(t('workspace.aiModels.aiMode.values.off'));
  // null in the contract means "the current default".
  if (value === null || value === undefined) return worded(t('workspace.aiModels.aiMode.values.default'));
  if (typeof value === 'number' && Number.isFinite(value)) return worded(String(value));
  if (Array.isArray(value)) {
    return value.length === 0
      ? worded(t('workspace.aiModels.aiMode.values.none'))
      : joinTerms(value.map((item) => aiModeValueTerm(t, key, item)));
  }
  if (typeof value === 'string' && VALUE_WORDS[key]?.includes(value)) return worded(t(`${BASE}.values.${key}.${value}`));
  return unworded(t, typeof value === 'string' ? value : JSON.stringify(value));
}
