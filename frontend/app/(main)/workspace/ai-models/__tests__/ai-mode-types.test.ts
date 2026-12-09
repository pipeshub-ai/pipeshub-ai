/**
 * Reading `GET /ai-mode`, the preview and refusals. The server documents
 * card states, reasons, sources, codes and steps as extensible, so an unknown value must read as
 * "unavailable", never as a choice and never as cloud.
 */
import { describe, expect, it } from 'vitest';
import type { TFunction } from 'i18next';
import { en } from '@/lib/__tests__/test-i18n';
import {
  aiModeCodeOf,
  readAiModePreview,
  readAiModeRefusal,
  readAiModeStatus,
  readStep,
} from '../ai-mode-types';
import { aiModeReasonTerm, aiModeRefusalTerm, aiModeStepTerm } from '../ai-mode-i18n';
import { overridesForMode, parseOverrideSpecs } from '../ai-mode-contract';

/** The English catalogue with `{{name}}` filled in, so tests assert on what an admin reads. */
const tEn = ((key: string, options?: Record<string, unknown>) => {
  const value = key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown>)?.[part], en);
  return String(value ?? key).replace(/{{(\w+)}}/g, (_, name: string) => String(options?.[name] ?? ''));
}) as unknown as TFunction;

const SIGNED_EXAMPLE = {
  stored: { mode: 'cpu', overrides: { webSearch: false }, contractVersion: 1 },
  effective: { mode: 'cpu', source: 'stored', degraded: false, clampedFrom: null },
  deploymentFloor: null,
  privateModesAvailable: true,
  contractVersion: 1,
  cards: {
    gpu_large: { state: 'blocked', reasons: ['CAPS_TOO_LOW'] },
    cloud: { state: 'available' },
    cpu: { state: 'current', reasons: [] },
    gpu_small: { state: 'available' },
  },
  custom: true,
};

describe('readAiModeStatus', () => {
  it('keeps the document digest the server names, and leaves it out when an older server sends none', () => {
    expect(readAiModeStatus({ ...SIGNED_EXAMPLE, docDigest: 'sha256:abc' }).docDigest).toBe('sha256:abc');
    expect(readAiModeStatus(SIGNED_EXAMPLE)).not.toHaveProperty('docDigest');
  });

  it('reads the signed shape and orders the known cards', () => {
    const status = readAiModeStatus(SIGNED_EXAMPLE);
    expect(status.stored).toEqual({ mode: 'cpu', overrides: { webSearch: false }, contractVersion: 1 });
    expect(status.effective).toEqual({ mode: 'cpu', source: 'stored', degraded: false, clampedFrom: null });
    expect(status.privateModesAvailable).toBe(true);
    expect(status.custom).toBe(true);
    expect(status.cards.map((card) => [card.mode, card.state, card.reasons])).toEqual([
      ['cloud', 'available', []],
      ['cpu', 'current', []],
      ['gpu_small', 'available', []],
      ['gpu_large', 'blocked', ['CAPS_TOO_LOW']],
    ]);
  });

  it('reads an unknown card state as unavailable, never as a choice', () => {
    const status = readAiModeStatus({ ...SIGNED_EXAMPLE, cards: { cpu: { state: 'warming_up' } } });
    expect(status.cards).toEqual([{ mode: 'cpu', state: 'unavailable', rawState: 'warming_up', reasons: [] }]);
  });

  it('shows a mode this build does not know as unavailable, after the known ones', () => {
    const status = readAiModeStatus({
      ...SIGNED_EXAMPLE,
      cards: { npu: { state: 'available' }, cloud: { state: 'current' } },
    });
    expect(status.cards.map((card) => [card.mode, card.state])).toEqual([
      ['cloud', 'current'],
      ['npu', 'unavailable'],
    ]);
  });

  it('offers private modes only on an explicit true', () => {
    for (const value of [undefined, 'true', 1, null]) {
      expect(readAiModeStatus({ ...SIGNED_EXAMPLE, privateModesAvailable: value }).privateModesAvailable).toBe(false);
    }
  });

  it('keeps a degraded private mode honest and an unknown source unnamed', () => {
    const status = readAiModeStatus({
      effective: { mode: 'gpu_small', source: 'a-source-added-later', degraded: true, clampedFrom: 'cloud' },
      deploymentFloor: 'cpu',
    });
    expect(status.effective).toEqual({
      mode: 'gpu_small',
      source: 'unavailable',
      rawSource: 'a-source-added-later',
      degraded: true,
      clampedFrom: 'cloud',
    });
    expect(status.deploymentFloor).toBe('cpu');
    expect(status.stored).toBeNull();
    expect(status.cards).toEqual([]);
  });

  it('never reports cloud for a body it cannot read', () => {
    const status = readAiModeStatus('<html>');
    expect(status.effective.mode).toBe('unavailable');
    expect(status.privateModesAvailable).toBe(false);
  });
});

describe('readAiModePreview', () => {
  it('reads every diff list and keeps the hash opaque', () => {
    const preview = readAiModePreview({
      diff: {
        roles: [{ role: 'indexing', from: 'k-cloud', to: 'k-local' }],
        defaults: [{ modelType: 'llm', from: 'k-cloud', to: 'k-local' }],
        blocked: [{ modelType: 'llm', modelKey: 'k-cloud', name: 'Hosted model', reason: 'not local' }],
        policy: [{ key: 'webSearch', from: true, to: false, liveness: 'live' }, { key: 'x', from: 1, to: 2, liveness: 'soon' }],
        unresolved: [{ modelType: 'llm', role: 'image_generation', modelKey: 'k-cloud' }, { modelType: 'ocr', role: null, modelKey: 'k-cloud' }],
      },
      diffHash: 'sha256:abc',
      docDigest: 'sha256:def',
    });
    expect(preview?.diffHash).toBe('sha256:abc');
    expect(preview?.diff.roles).toEqual([{ role: 'indexing', from: 'k-cloud', to: 'k-local' }]);
    expect(preview?.diff.policy.map((row) => row.liveness)).toEqual(['live', 'unavailable']);
    expect(preview?.diff.policy[1].rawLiveness).toBe('soon');
    expect(preview?.diff.unresolved).toEqual([
      { modelType: 'llm', role: 'image_generation', modelKey: 'k-cloud' },
      { modelType: 'ocr', role: null, modelKey: 'k-cloud' },
    ]);
  });

  it('refuses a preview without a hash to confirm', () => {
    expect(readAiModePreview({ diff: {} })).toBeNull();
    expect(readAiModePreview(null)).toBeNull();
  });
});

describe('refusals', () => {
  it('reads the documented envelope {code, message, reasons}', () => {
    const refusal = readAiModeRefusal(
      { code: 'AI_MODE_CARD_BLOCKED', message: 'blocked', reasons: ['NO_LOCAL_LLM'] },
      'blocked',
      409,
    );
    expect(refusal).toEqual({
      code: 'AI_MODE_CARD_BLOCKED',
      rawCode: 'AI_MODE_CARD_BLOCKED',
      message: 'blocked',
      reasons: ['NO_LOCAL_LLM'],
      status: 409,
    });
  });

  it('reads the error middleware envelope and skips the HTTP status class', () => {
    expect(aiModeCodeOf({ error: { code: 'AI_MODE_DIFF_CHANGED', message: 'x' } })).toBe('AI_MODE_DIFF_CHANGED');
    expect(aiModeCodeOf({ error: { code: 'HTTP_CONFLICT', details: { code: 'AI_MODE_DIFF_CHANGED' } } })).toBe(
      'AI_MODE_DIFF_CHANGED',
    );
    expect(aiModeCodeOf({ error: { code: 'HTTP_CONFLICT' } })).toBeUndefined();
    const refusal = readAiModeRefusal(
      { error: { code: 'HEALTH_CHECK_FAILED', details: { model: 'Local model', reasons: ['LLM_HEALTH_UNKNOWN'] } } },
      null,
    );
    expect(refusal).toMatchObject({ code: 'HEALTH_CHECK_FAILED', model: 'Local model', reasons: ['LLM_HEALTH_UNKNOWN'] });
  });

  it('reads an unknown code as unavailable and shows the server sentence', () => {
    const refusal = readAiModeRefusal({ code: 'AI_MODE_QUOTA_REACHED', message: 'Try again tomorrow.' }, 'Try again tomorrow.');
    expect(refusal.code).toBe('unavailable');
    expect(refusal.rawCode).toBe('AI_MODE_QUOTA_REACHED');
    expect(refusal.message).toBe('Try again tomorrow.');
    expect(aiModeRefusalTerm(tEn, refusal)).toEqual({
      text: en.workspace.aiModels.aiMode.errors.unavailable,
      rawId: 'AI_MODE_QUOTA_REACHED',
    });
  });

  it('words known codes from the catalogue, not the server', () => {
    expect(aiModeRefusalTerm(tEn, { code: 'HEALTH_CHECK_FAILED', model: 'Qwen', message: 'raw', reasons: [] }).text).toBe(
      'Qwen didn\'t pass its health check. Nothing was changed.',
    );
  });

  it('words an unknown reason and step as unavailable', () => {
    expect(aiModeReasonTerm(tEn, 'NO_LOCAL_LLM').text).toBe(en.workspace.aiModels.aiMode.reasons.NO_LOCAL_LLM);
    expect(aiModeReasonTerm(tEn, 'GPU_ON_FIRE')).toEqual({ text: en.workspace.aiModels.aiMode.unavailable, rawId: 'GPU_ON_FIRE' });
    expect(readStep('warming')).toBe('unavailable');
    expect(aiModeStepTerm(tEn, { step: 'unavailable', rawStep: 'warming', message: 'Warming the model' })).toEqual({
      text: en.workspace.aiModels.aiMode.unavailable,
      rawId: 'warming',
    });
    expect(aiModeStepTerm(tEn, { step: 'health_check', message: null }).text).toBe(
      en.workspace.aiModels.aiMode.steps.health_check,
    );
  });
});

describe('override specs', () => {
  const specs = parseOverrideSpecs({
    overrides: {
      webSearch: { type: 'bool', liveness: 'live', modes: '*' },
      agentChatMode: { type: 'enum', values: ['agent', 'quick'], liveness: 'live', modes: 'private' },
      keepMax: { type: 'int', min: 1, max: 30, liveness: 'live', modes: '*' },
      future: { type: 'duration', liveness: 'later', modes: ['cpu'] },
    },
  });

  it('reads types and liveness, and an unknown type as read-only', () => {
    expect(specs.map((spec) => [spec.key, spec.type, spec.liveness])).toEqual([
      ['agentChatMode', 'enum', 'live'],
      ['future', 'unavailable', 'unavailable'],
      ['keepMax', 'int', 'live'],
      ['webSearch', 'bool', 'live'],
    ]);
  });

  it('drops overrides that do not apply to the target mode and keeps keys it does not know', () => {
    expect(overridesForMode(specs, 'cloud', { agentChatMode: 'quick', webSearch: true, other: 3 })).toEqual({
      webSearch: true,
      other: 3,
    });
    expect(overridesForMode(specs, 'cpu', { agentChatMode: 'quick', keepMax: 99 })).toEqual({ agentChatMode: 'quick' });
  });
});
