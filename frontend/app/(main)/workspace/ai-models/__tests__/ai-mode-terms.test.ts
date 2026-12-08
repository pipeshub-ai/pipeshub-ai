/**
 * Every value the server or the contract can send has words: known card states, reasons, codes,
 * steps, liveness, sources, settings and setting values come from the catalogue; anything else
 * reads as the generic "Unavailable" with the raw id kept for support.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import testI18n, { en } from '@/lib/__tests__/test-i18n';
import contract from '@/lib/contracts/ai-mode/profiles.json';
import {
  AI_MODE_CARD_STATES,
  AI_MODE_ERROR_CODES,
  AI_MODE_LIVENESS,
  AI_MODE_REASONS,
  AI_MODE_SOURCES,
  AI_MODE_STEPS,
} from '../ai-mode-types';
import {
  aiModeLivenessTerm,
  aiModeReasonTerm,
  aiModeRefusalTerm,
  aiModeSettingLabel,
  aiModeSourceTerm,
  aiModeStateTerm,
  aiModeStepTerm,
  aiModeValueTerm,
  type AiModeTerm,
} from '../ai-mode-i18n';

const t = testI18n.getFixedT('en-US');
const M = en.workspace.aiModels.aiMode;

function expectWorded(term: AiModeTerm, what: string) {
  expect(term.rawId, what).toBeNull();
  expect(term.text, what).not.toMatch(/^workspace\./);
  expect(term.text, what).not.toBe(M.unavailable);
}

function flatten(value: unknown, prefix = '', out: Record<string, unknown> = {}): Record<string, unknown> {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const [key, inner] of Object.entries(value)) flatten(inner, prefix ? `${prefix}.${key}` : key, out);
  } else {
    out[prefix] = value;
  }
  return out;
}

describe('known values have words', () => {
  it('card states, reasons, steps, liveness and sources', () => {
    for (const state of AI_MODE_CARD_STATES) expectWorded(aiModeStateTerm(t, state), state);
    for (const reason of AI_MODE_REASONS) expectWorded(aiModeReasonTerm(t, reason), reason);
    for (const step of AI_MODE_STEPS) expectWorded(aiModeStepTerm(t, { step, message: null }), step);
    for (const liveness of AI_MODE_LIVENESS) expectWorded(aiModeLivenessTerm(t, liveness), liveness);
    for (const source of AI_MODE_SOURCES) expectWorded(aiModeSourceTerm(t, source), source);
  });

  it('every error code', () => {
    for (const code of AI_MODE_ERROR_CODES) {
      expectWorded(aiModeRefusalTerm(t, { code, rawCode: code, message: 'server words', reasons: [] }), code);
    }
  });

  it('every setting the contract can show in a diff or the drawer', () => {
    const keys = new Set<string>([
      ...Object.keys(contract.overrides),
      ...Object.values(contract.modes).flatMap((mode) => Object.keys(flatten(mode.policy))),
    ]);
    for (const key of keys) expectWorded(aiModeSettingLabel(t, key), key);
  });

  it('every value of every contract vocabulary', () => {
    for (const [name, values] of Object.entries(contract.vocabulary)) {
      if (name === 'indexing') continue; // setting names, not values
      for (const value of values) expectWorded(aiModeValueTerm(t, name, value), `${name}.${value}`);
    }
  });

  it('plain values', () => {
    expect(aiModeValueTerm(t, 'webSearchDefault', true).text).toBe(M.values.on);
    expect(aiModeValueTerm(t, 'webSearchDefault', false).text).toBe(M.values.off);
    expect(aiModeValueTerm(t, 'retrieval.keepMax', null).text).toBe(M.values.default);
    expect(aiModeValueTerm(t, 'retrieval.keepMax', 8)).toEqual({ text: '8', rawId: null });
    expect(aiModeValueTerm(t, 'agentChatMode', 'quick').text).toBe(M.values.agentChatMode.quick);
    expect(aiModeValueTerm(t, 'sideCalls', ['intent', 'planner']).text).toBe(
      `${M.values.sideCalls.intent}, ${M.values.sideCalls.planner}`,
    );
    expect(aiModeValueTerm(t, 'sideCalls', []).text).toBe(M.values.none);
  });
});

// The server's card reasons, as the Node API defines them (`CARD_REASONS`).
const NODE_PREVIEW = resolve(__dirname, '..', '..', '..', '..', '..', '..', 'backend', 'nodejs', 'apps', 'src', 'modules', 'ai_mode', 'preview.ts');

function serverCardReasons(): string[] {
  const block = /export const CARD_REASONS = \{([^}]*)\}/.exec(readFileSync(NODE_PREVIEW, 'utf8'));
  expect(block, 'CARD_REASONS in the Node AI mode module').not.toBeNull();
  return [...block![1].matchAll(/:\s*'([A-Z_]+)'/g)].map((m) => m[1]);
}

describe('reasons the server sends', () => {
  it('every card reason the server can send has words', () => {
    const reasons = serverCardReasons();
    expect(reasons).toContain('BELOW_DEPLOYMENT_FLOOR');
    for (const reason of reasons) {
      expect(AI_MODE_REASONS as readonly string[], reason).toContain(reason);
      expectWorded(aiModeReasonTerm(t, reason), reason);
    }
  });

  it('knows EMBEDDING_NOT_LOCAL and not NO_LOCAL_EMBEDDING, which the server never sends', () => {
    expect(AI_MODE_REASONS).toContain('EMBEDDING_NOT_LOCAL');
    expect(AI_MODE_REASONS as readonly string[]).not.toContain('NO_LOCAL_EMBEDDING');
    expect(M.reasons).not.toHaveProperty('NO_LOCAL_EMBEDDING');
    expect(aiModeReasonTerm(t, 'NO_LOCAL_EMBEDDING')).toEqual({ text: M.unavailable, rawId: 'NO_LOCAL_EMBEDDING' });
  });
});

describe('unknown values read as unavailable with the raw id', () => {
  it('card state, reason, step, liveness, source', () => {
    expect(aiModeStateTerm(t, 'unavailable', 'paused')).toEqual({ text: M.unavailable, rawId: 'paused' });
    expect(aiModeReasonTerm(t, 'GPU_TOO_HOT')).toEqual({ text: M.unavailable, rawId: 'GPU_TOO_HOT' });
    expect(aiModeStepTerm(t, { step: 'unavailable', rawStep: 'warming', message: 'Warming' })).toEqual({
      text: M.unavailable,
      rawId: 'warming',
    });
    expect(aiModeLivenessTerm(t, 'unavailable', 'eventually')).toEqual({ text: M.unavailable, rawId: 'eventually' });
    expect(aiModeSourceTerm(t, 'unavailable', 'from-elsewhere')).toEqual({ text: M.unavailable, rawId: 'from-elsewhere' });
  });

  it('an unknown code keeps the generic sentence and the raw code', () => {
    const term = aiModeRefusalTerm(t, { code: 'unavailable', rawCode: 'AI_MODE_NEW_THING', message: 'Ask later.', reasons: [] });
    expect(term).toEqual({ text: M.errors.unavailable, rawId: 'AI_MODE_NEW_THING' });
  });

  it('a value or setting this build has no words for', () => {
    expect(aiModeValueTerm(t, 'rerankerClass', 'tpu_huge')).toEqual({ text: M.unavailable, rawId: 'tpu_huge' });
    expect(aiModeValueTerm(t, 'brandNewSetting', 'fast')).toEqual({ text: M.unavailable, rawId: 'fast' });
    expect(aiModeValueTerm(t, 'sideCalls', ['intent', 'dreaming'])).toEqual({
      text: `${M.values.sideCalls.intent}, ${M.unavailable}`,
      rawId: 'dreaming',
    });
    expect(aiModeSettingLabel(t, 'brandNewSetting')).toEqual({ text: M.unavailable, rawId: 'brandNewSetting' });
  });
});
