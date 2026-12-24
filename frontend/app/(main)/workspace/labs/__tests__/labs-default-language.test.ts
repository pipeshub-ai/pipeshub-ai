import { describe, it, expect, beforeEach } from 'vitest';
import { labsChanges, useLabsStore, type LabsFormData } from '../store';

const form = (overrides: Partial<LabsFormData> = {}): LabsFormData => ({
  fileSizeLimitMb: 30,
  featureFlags: { ENABLE_MCP: true },
  resets: [],
  responseLanguage: '',
  defaultLanguage: '',
  ...overrides,
});

describe('Labs default screen language', () => {
  beforeEach(() => {
    useLabsStore.getState().setForm(form(), [], {}, 30 * 1024 * 1024);
  });

  it('a save sends it, with what the page showed, only when it changed', () => {
    expect(labsChanges(form({ defaultLanguage: 'hi-IN' }), form(), [])).toEqual({
      defaultLanguage: 'hi-IN',
      expected: { defaultLanguage: '' },
    });
    expect(labsChanges(form({ defaultLanguage: 'hi-IN' }), form({ defaultLanguage: 'hi-IN' }), [])).toEqual({});
  });

  it('a save that clears it sends the empty string', () => {
    expect(labsChanges(form(), form({ defaultLanguage: 'de-DE' }), [])).toEqual({
      defaultLanguage: '',
      expected: { defaultLanguage: 'de-DE' },
    });
  });

  it('is sent apart from the response language', () => {
    expect(labsChanges(form({ responseLanguage: 'Hindi' }), form(), [])).toEqual({
      responseLanguage: 'Hindi',
      expected: { responseLanguage: '' },
    });
  });

  it('changing it marks the page unsaved, and discarding puts it back', () => {
    const store = useLabsStore.getState();
    expect(store.isDirty()).toBe(false);
    store.setDefaultLanguage('es-ES');
    expect(useLabsStore.getState().isDirty()).toBe(true);
    useLabsStore.getState().discardChanges();
    expect(useLabsStore.getState().form.defaultLanguage).toBe('');
    expect(useLabsStore.getState().isDirty()).toBe(false);
  });

  it("keeps the admin's unsaved choice when someone else's save is loaded under it", () => {
    useLabsStore.getState().setDefaultLanguage('ko-KR');
    useLabsStore.getState().rebaseOnServer({
      fileUploadMaxSizeBytes: 30 * 1024 * 1024,
      featureFlags: {},
      defaultLanguage: 'de-DE',
    });
    const { form: now, savedForm } = useLabsStore.getState();
    expect(savedForm.defaultLanguage).toBe('de-DE');
    expect(now.defaultLanguage).toBe('ko-KR');
  });
});
