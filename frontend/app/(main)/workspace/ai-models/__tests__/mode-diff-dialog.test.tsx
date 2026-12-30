/**
 * The diff dialog previews, confirms with the previewed hash, streams progress, and on
 * `AI_MODE_DIFF_CHANGED` shows the new preview instead of applying anything blind.
 */
import { en } from '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { AiModeApplyOutcome, AiModePreview } from '../ai-mode-types';

const aiModeApi = vi.hoisted(() => ({ preview: vi.fn(), apply: vi.fn(), getStatus: vi.fn() }));
vi.mock('../api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api')>()),
  AiModeApi: aiModeApi,
}));

import { AiModeRefusalError } from '../api';
import { AI_MODE_RECHECK_INTERVAL_MS, AI_MODE_RECHECK_TIMEOUT_MS, ModeDiffDialog } from '../components/ai-mode/mode-diff-dialog';

const M = en.workspace.aiModels.aiMode;

function preview(hash: string, to = 'k-local'): AiModePreview {
  return {
    diffHash: hash,
    docDigest: `digest-${hash}`,
    diff: {
      roles: [{ role: 'indexing', from: 'k-cloud', to }],
      defaults: [{ modelType: 'llm', from: 'k-cloud', to }],
      blocked: [{ modelType: 'llm', modelKey: 'k-cloud', name: 'Hosted model', reason: 'not local' }],
      policy: [{ key: 'webSearchDefault', from: true, to: false, liveness: 'live' }],
      unresolved: [
        { modelType: 'ocr', role: null, modelKey: 'k-cloud' },
        { modelType: 'llm', role: 'summary', modelKey: 'k-cloud' },
      ],
    },
  };
}

const NAMES = new Map([
  ['k-cloud', 'Hosted model'],
  ['k-local', 'Local model'],
  ['k-local-2', 'Second local model'],
]);

const NO_OVERRIDES = {};

function renderDialog(props: Partial<React.ComponentProps<typeof ModeDiffDialog>> = {}) {
  const onApplied = vi.fn();
  const onStale = vi.fn();
  const onClose = vi.fn();
  render(
    <Theme>
      <ModeDiffDialog
        open
        mode="cpu"
        overrides={NO_OVERRIDES}
        contractVersion={1}
        modelNames={NAMES}
        onClose={onClose}
        onApplied={onApplied}
        onStale={onStale}
        {...props}
      />
    </Theme>,
  );
  return { onApplied, onStale, onClose };
}

const confirmButton = () => screen.getByRole('button', { name: M.dialog.confirm });

beforeEach(() => {
  for (const mock of Object.values(aiModeApi)) mock.mockReset();
});
afterEach(cleanup);

describe('ModeDiffDialog', () => {
  it('shows what the preview re-points, blocks and turns off, by model name', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    renderDialog();

    await screen.findByText(M.dialog.roles);
    expect(aiModeApi.preview).toHaveBeenCalledWith({ mode: 'cpu', overrides: {}, contractVersion: 1 });
    expect(screen.getByText('indexing: Hosted model → Local model')).toBeTruthy();
    expect(screen.getByText('llm: Hosted model → Local model')).toBeTruthy();
    expect(screen.getByText(M.dialog.blocked)).toBeTruthy();
    expect(screen.getByText(`${M.settings.webSearchDefault}: On → Off`)).toBeTruthy();
    expect(screen.getByText(M.liveness.live)).toBeTruthy();
    // A role falls back to the default chat model; a default with no local replacement is refused, said apart.
    const roles = screen.getByText(M.dialog.unresolved).closest('div');
    const defaults = screen.getByText(M.dialog.unresolvedDefaults).closest('div');
    expect(roles?.textContent).toContain('summary: Hosted model');
    expect(roles?.textContent).not.toContain('ocr: Hosted model');
    expect(defaults?.textContent).toContain('ocr: Hosted model');
    expect(defaults?.textContent).not.toContain('summary: Hosted model');
    expect(screen.queryByTestId('ai-mode-raw-id')).toBeNull();
    expect(screen.getAllByText(M.propagation).length).toBeGreaterThan(0);
  });

  it('applies with the previewed hash, streams progress and reports done', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    let finish: (outcome: AiModeApplyOutcome) => void = () => undefined;
    aiModeApi.apply.mockImplementation((_body, handlers) => {
      handlers.onProgress({ step: 'health_check', message: null });
      return new Promise((resolve) => {
        finish = resolve;
      });
    });
    const { onApplied } = renderDialog();

    await screen.findByText(M.dialog.roles);
    fireEvent.click(confirmButton());
    await screen.findByText(M.steps.health_check);
    expect(aiModeApi.apply.mock.calls[0][0]).toEqual({ mode: 'cpu', overrides: {}, contractVersion: 1, confirmDiffHash: 'h1' });

    finish({ kind: 'done', changed: true, mode: 'cpu', reconciled: false });
    await screen.findByText(/Private · CPU is now the AI mode\./);
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: true, mode: 'cpu', reconciled: false });
  });

  it('re-previews on AI_MODE_DIFF_CHANGED and confirms the new hash, never the old one', async () => {
    aiModeApi.preview.mockResolvedValueOnce(preview('h1')).mockResolvedValueOnce(preview('h2', 'k-local-2'));
    aiModeApi.apply
      .mockResolvedValueOnce({ kind: 'refused', refusal: { code: 'AI_MODE_DIFF_CHANGED', message: null, reasons: [], status: 409 } })
      .mockResolvedValueOnce({ kind: 'done', changed: true, mode: 'cpu', reconciled: false });
    const { onStale, onApplied } = renderDialog();

    await screen.findByText('indexing: Hosted model → Local model');
    fireEvent.click(confirmButton());

    await screen.findByText(M.errors.AI_MODE_DIFF_CHANGED);
    await screen.findByText('indexing: Hosted model → Second local model');
    expect(aiModeApi.preview).toHaveBeenCalledTimes(2);
    expect(aiModeApi.apply).toHaveBeenCalledTimes(1);
    expect(onStale).toHaveBeenCalled();
    expect(onApplied).not.toHaveBeenCalled();

    fireEvent.click(confirmButton());
    await waitFor(() => expect(aiModeApi.apply).toHaveBeenCalledTimes(2));
    expect(aiModeApi.apply.mock.calls[1][0].confirmDiffHash).toBe('h2');
    await waitFor(() => expect(onApplied).toHaveBeenCalled());
  });

  it('shows a known refusal in its own words', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply.mockResolvedValue({
      kind: 'refused',
      refusal: { code: 'HEALTH_CHECK_FAILED', model: 'Local model', message: 'raw provider text', reasons: [] },
    });
    renderDialog();

    await screen.findByText(M.dialog.roles);
    fireEvent.click(confirmButton());
    await screen.findByText("Local model didn't pass its health check. Nothing was changed.");
    expect(screen.queryByText('raw provider text')).toBeNull();
  });

  it('saved but the services were not told: says so, and Apply sends the same request again to tell them', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply
      .mockResolvedValueOnce({ kind: 'refused', refusal: { code: 'AI_MODE_PUBLISH_FAILED', message: null, reasons: [] } })
      .mockResolvedValueOnce({ kind: 'done', changed: false, mode: 'cpu', reconciled: false });
    const { onStale, onApplied } = renderDialog();

    await screen.findByText(M.dialog.roles);
    fireEvent.click(confirmButton());
    await screen.findByText(M.errors.AI_MODE_PUBLISH_FAILED);
    expect(onStale).toHaveBeenCalled();

    fireEvent.click(confirmButton());
    await screen.findByText(new RegExp(M.dialog.doneUnchanged.replace(/\./g, '\\.')));
    expect(aiModeApi.apply.mock.calls[1][0]).toEqual(aiModeApi.apply.mock.calls[0][0]);
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: false, mode: 'cpu', reconciled: false });
  });

  it('names the model a failed health check reports by its key', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply.mockResolvedValue({
      kind: 'refused',
      refusal: { code: 'HEALTH_CHECK_FAILED', modelKey: 'k-local-2', message: null, reasons: [] },
    });
    renderDialog();

    await screen.findByText(M.dialog.roles);
    fireEvent.click(confirmButton());
    await screen.findByText("Second local model didn't pass its health check. Nothing was changed.");
  });

  it('words contract values and keeps unknown ones as unavailable with their raw ids', async () => {
    const base = preview('h1');
    aiModeApi.preview.mockResolvedValue({
      ...base,
      diff: {
        ...base.diff,
        policy: [
          { key: 'agentChatMode', from: 'agent', to: 'quick', liveness: 'live' },
          { key: 'sideCalls', from: ['intent', 'planner'], to: [], liveness: 'live' },
          { key: 'rerankerClass', from: 'admin', to: 'tpu_huge', liveness: 'unavailable', rawLiveness: 'eventually' },
        ],
      },
    });
    renderDialog();

    await screen.findByText(M.dialog.policy);
    expect(screen.getByText(`${M.settings.agentChatMode}: ${M.values.agentChatMode.agent} → ${M.values.agentChatMode.quick}`)).toBeTruthy();
    expect(screen.getByText(`${M.settings.sideCalls}: ${M.values.sideCalls.intent}, ${M.values.sideCalls.planner} → ${M.values.none}`)).toBeTruthy();
    expect(screen.getByText(`${M.settings.rerankerClass}: ${M.values.rerankerClass.admin} → ${M.unavailable}`)).toBeTruthy();
    expect(screen.getAllByTestId('ai-mode-raw-id').map((node) => node.textContent)).toEqual(['tpu_huge', 'eventually']);
  });

  it('shows an unknown progress step as unavailable with its raw id', async () => {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply.mockImplementation((_body, handlers) => {
      handlers.onProgress({ step: 'unavailable', rawStep: 'warming', message: null });
      return new Promise(() => undefined);
    });
    renderDialog();

    await screen.findByText(M.dialog.roles);
    fireEvent.click(confirmButton());
    expect(await screen.findByText(M.unavailable)).toBeTruthy();
    expect(screen.getByTestId('ai-mode-raw-id').textContent).toBe('warming');
  });

  it('shows an unknown preview refusal as unavailable with the server sentence, and retries', async () => {
    aiModeApi.preview
      .mockRejectedValueOnce(
        new AiModeRefusalError({ code: 'unavailable', rawCode: 'AI_MODE_NEW_THING', message: 'Ask again later.', reasons: [] }),
      )
      .mockResolvedValueOnce(preview('h1'));
    renderDialog();

    await screen.findByText('Ask again later.');
    expect(screen.getByText(M.errors.unavailable)).toBeTruthy();
    expect(screen.getByTestId('ai-mode-raw-id').textContent).toBe('AI_MODE_NEW_THING');
    expect(screen.queryByRole('button', { name: M.dialog.confirm })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: M.retry }));
    await screen.findByText(M.dialog.roles);
    expect(aiModeApi.apply).not.toHaveBeenCalled();
  });
});

/**
 * After the stream is lost the server may still be working (it keeps going once it is past the
 * health checks, and behind a proxy it may not even see the client leave). The dialog must not
 * guess: it reads the stored mode until it knows, and says "not saved" only with evidence.
 */
describe('ModeDiffDialog after a lost connection', () => {
  const CLOUD = { stored: { mode: 'cloud', overrides: {}, contractVersion: 1 }, effective: { mode: 'cloud' } };
  /** The stored document after our save, named as the preview names it. */
  const CPU = { stored: { mode: 'cpu', overrides: {}, contractVersion: 1 }, effective: { mode: 'cpu' }, docDigest: 'digest-after-our-save' };
  /** What a preview of the same request shows once the save has landed: nothing left to move. */
  const LANDED: AiModePreview = {
    diffHash: 'h-after',
    docDigest: 'digest-after-our-save',
    diff: { roles: [], defaults: [], blocked: [], policy: [], unresolved: [] },
  };

  async function flush(ms = 0) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  async function applyAndLoseTheStream() {
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply.mockResolvedValue({ kind: 'interrupted', cause: 'idle', message: null });
    const handlers = renderDialog();
    await flush();
    fireEvent.click(confirmButton());
    await flush();
    return handlers;
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('says the result is not known yet and keeps checking until a late save lands', async () => {
    // The save lands about ten seconds after the client gave up, as seen on a stalled proxy.
    let landed = false;
    aiModeApi.getStatus.mockImplementation(async () => (landed ? CPU : CLOUD));
    const { onApplied } = await applyAndLoseTheStream();

    // The settings are still the ones the confirmed preview was computed on (same digest).
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();
    expect(screen.queryByText(/wasn't saved|not in effect/)).toBeNull();

    await flush(AI_MODE_RECHECK_INTERVAL_MS);
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();
    expect(onApplied).not.toHaveBeenCalled();

    landed = true;
    aiModeApi.preview.mockResolvedValue(LANDED);
    await flush(AI_MODE_RECHECK_INTERVAL_MS);
    expect(screen.getByText(/Private · CPU is now the AI mode\./)).toBeTruthy();
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: true, mode: 'cpu', reconciled: true });
    expect(aiModeApi.getStatus.mock.calls.length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText(/not in effect/)).toBeNull();
  });

  it('says not saved only once the settings moved past the confirmed preview, and names the mode in effect', async () => {
    aiModeApi.getStatus.mockResolvedValue(CLOUD);
    const { onApplied, onStale } = await applyAndLoseTheStream();
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();

    // Another save changes the document: the compare-and-set pinned to the old one can no longer land.
    aiModeApi.preview.mockResolvedValue({ ...preview('h9'), docDigest: 'digest-after-another-save' });
    await flush(AI_MODE_RECHECK_INTERVAL_MS);

    expect(screen.getByText(M.dialog.notSaved.replace('{{mode}}', 'Cloud models'))).toBeTruthy();
    expect(onApplied).not.toHaveBeenCalled();
    expect(onStale).toHaveBeenCalled();
    const calls = aiModeApi.getStatus.mock.calls.length;
    await flush(AI_MODE_RECHECK_TIMEOUT_MS);
    expect(aiModeApi.getStatus.mock.calls.length).toBe(calls);
  });

  it('reports saved when the save lands between the mode read and the settings read', async () => {
    aiModeApi.getStatus.mockResolvedValueOnce(CLOUD).mockResolvedValue(CPU);
    aiModeApi.preview.mockResolvedValue(preview('h1'));
    aiModeApi.apply.mockResolvedValue({ kind: 'interrupted', cause: 'dropped', message: null });
    const { onApplied } = renderDialog();
    await flush();
    // Our own save moves the document too, and leaves nothing to move.
    aiModeApi.preview.mockResolvedValue(LANDED);
    fireEvent.click(confirmButton());
    await flush();

    expect(screen.getByText(/Private · CPU is now the AI mode\./)).toBeTruthy();
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: true, mode: 'cpu', reconciled: true });
    expect(screen.queryByText(/not in effect/)).toBeNull();
  });

  it('still not known after the time limit: says so, offers Check again, and that looks again', async () => {
    aiModeApi.getStatus.mockResolvedValue(CLOUD);
    const { onApplied, onStale } = await applyAndLoseTheStream();

    await flush(AI_MODE_RECHECK_TIMEOUT_MS + AI_MODE_RECHECK_INTERVAL_MS);
    expect(screen.getByText(M.dialog.interrupted)).toBeTruthy();
    expect(screen.queryByText(/not in effect/)).toBeNull();
    expect(onStale).toHaveBeenCalled();
    expect(onApplied).not.toHaveBeenCalled();
    const calls = aiModeApi.getStatus.mock.calls.length;
    await flush(AI_MODE_RECHECK_INTERVAL_MS * 3);
    expect(aiModeApi.getStatus.mock.calls.length).toBe(calls);

    aiModeApi.getStatus.mockResolvedValue(CPU);
    aiModeApi.preview.mockResolvedValue(LANDED);
    fireEvent.click(screen.getByRole('button', { name: M.dialog.checkAgain }));
    await flush();
    expect(screen.getByText(/Private · CPU is now the AI mode\./)).toBeTruthy();
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: true, mode: 'cpu', reconciled: true });
  });

  it('does not take failed reads as evidence', async () => {
    aiModeApi.getStatus.mockRejectedValue(new Error('offline'));
    const { onApplied } = await applyAndLoseTheStream();
    aiModeApi.preview.mockRejectedValue(new Error('offline'));

    await flush(AI_MODE_RECHECK_TIMEOUT_MS + AI_MODE_RECHECK_INTERVAL_MS);
    expect(screen.getByText(M.dialog.interrupted)).toBeTruthy();
    expect(screen.queryByText(/not in effect/)).toBeNull();
    expect(onApplied).not.toHaveBeenCalled();
  });

  it('a request for the stored mode is saved only once its moves are stored, not on the mode alone', async () => {
    // The mode is already Private · CPU; the request re-points a model added since. The stream drops during
    // the health check, before the compare-and-set: the stored mode matches, but nothing has moved.
    aiModeApi.getStatus.mockResolvedValue(CPU);
    const { onApplied } = await applyAndLoseTheStream();

    expect(screen.getByText(M.dialog.checking)).toBeTruthy();
    await flush(AI_MODE_RECHECK_INTERVAL_MS * 2);
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();
    expect(onApplied).not.toHaveBeenCalled();

    aiModeApi.preview.mockResolvedValue(LANDED);
    await flush(AI_MODE_RECHECK_INTERVAL_MS);
    expect(screen.getByText(/Private · CPU is now the AI mode\./)).toBeTruthy();
    expect(onApplied).toHaveBeenCalledWith({ kind: 'done', changed: true, mode: 'cpu', reconciled: true });
  });

  it('does not pair a mode read with a preview of a later document: another admin switching to Cloud is not CPU saved', async () => {
    // The mode read still shows CPU with a remote default; then another admin picks Cloud and makes the default local,
    // so a CPU preview of that later document has nothing left to move.
    aiModeApi.getStatus
      .mockResolvedValueOnce({ ...CPU, docDigest: 'digest-before-the-other-save' })
      .mockResolvedValue({ ...CLOUD, docDigest: 'digest-other-admin' });
    aiModeApi.preview.mockResolvedValueOnce(preview('h1')).mockResolvedValue({ ...LANDED, docDigest: 'digest-other-admin' });
    aiModeApi.apply.mockResolvedValue({ kind: 'interrupted', cause: 'dropped', message: null });
    const { onApplied } = renderDialog();
    await flush();
    fireEvent.click(confirmButton());
    await flush();

    expect(onApplied).not.toHaveBeenCalled();
    expect(screen.queryByText(/Private · CPU is now the AI mode\./)).toBeNull();
    expect(screen.getByText(M.dialog.notSaved.replace('{{mode}}', 'Cloud models'))).toBeTruthy();
  });

  it('does not pair a preview with a mode read of a later document either', async () => {
    // The preview (nothing left to move) and the second mode read (CPU) come from two different documents.
    aiModeApi.getStatus
      .mockResolvedValueOnce(CLOUD)
      .mockResolvedValue({ ...CPU, docDigest: 'digest-later-still' });
    const { onApplied } = await applyAndLoseTheStream();
    aiModeApi.preview.mockResolvedValue({ ...LANDED, docDigest: 'digest-in-between' });
    await flush(AI_MODE_RECHECK_INTERVAL_MS);

    expect(onApplied).not.toHaveBeenCalled();
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();
  });

  it('stops checking when the dialog is unmounted', async () => {
    aiModeApi.getStatus.mockResolvedValue(CLOUD);
    const { onApplied, onStale } = await applyAndLoseTheStream();
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();

    cleanup();
    const calls = aiModeApi.getStatus.mock.calls.length + aiModeApi.preview.mock.calls.length;
    await flush(AI_MODE_RECHECK_TIMEOUT_MS + AI_MODE_RECHECK_INTERVAL_MS);
    expect(aiModeApi.getStatus.mock.calls.length + aiModeApi.preview.mock.calls.length).toBe(calls);
    expect(onApplied).not.toHaveBeenCalled();
    expect(onStale).not.toHaveBeenCalled();
  });

  it('can be closed while checking: the checks stop and the page reads the mode itself', async () => {
    aiModeApi.getStatus.mockResolvedValue(CLOUD);
    const { onClose, onStale } = await applyAndLoseTheStream();
    expect(screen.getByText(M.dialog.checking)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: M.dialog.close }));
    expect(onClose).toHaveBeenCalled();
    expect(onStale).toHaveBeenCalled();
    const calls = aiModeApi.getStatus.mock.calls.length;
    await flush(AI_MODE_RECHECK_INTERVAL_MS * 4);
    expect(aiModeApi.getStatus.mock.calls.length).toBe(calls);
  });
});
