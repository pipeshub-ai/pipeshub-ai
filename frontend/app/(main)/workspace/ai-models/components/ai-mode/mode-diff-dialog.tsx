'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Badge, Box, Button, Callout, Dialog, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { AiModeApi, AiModeRefusalError } from '../../api';
import {
  isAiModeDiffEmpty,
  type AiModeApplyOutcome,
  type AiModeDiff,
  type AiModeOverrides,
  type AiModePreview,
  type AiModeProgress,
  type AiModeRefusal,
  type AiModeStatus,
} from '../../ai-mode-types';
import {
  aiModeLivenessTerm,
  aiModeName,
  aiModeRefusalTerm,
  aiModeSettingLabel,
  aiModeStepTerm,
  aiModeValueTerm,
} from '../../ai-mode-i18n';
import { AiModeRawId } from './ai-mode-term';

type Phase = 'previewing' | 'ready' | 'previewFailed' | 'applying' | 'checking' | 'unknown' | 'done' | 'failed';

/** After a lost connection, how often the stored mode is read again, and for how long. */
export const AI_MODE_RECHECK_INTERVAL_MS = 5_000;
/** Past the health check's own two-minute limit, so a job still running can land inside it. */
export const AI_MODE_RECHECK_TIMEOUT_MS = 180_000;

type Recheck = { kind: 'saved' } | { kind: 'notSaved'; mode: string } | { kind: 'pending' };

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Whether a diff moves a role or a default: the part a save stores beside the mode. */
const movesModels = (diff: AiModeDiff) => diff.roles.length > 0 || diff.defaults.length > 0;

/** Same keys and values, whatever the key order. */
function sameOverrides(a: AiModeOverrides, b: AiModeOverrides): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const key of keys) if (JSON.stringify(a[key]) !== JSON.stringify(b[key])) return false;
  return true;
}

export interface ModeDiffDialogProps {
  open: boolean;
  mode: string;
  overrides: AiModeOverrides;
  contractVersion: number;
  /** modelKey → the name the admin knows the model by. */
  modelNames: ReadonlyMap<string, string>;
  onClose: () => void;
  /** The job finished with `done`. */
  onApplied: (outcome: Extract<AiModeApplyOutcome, { kind: 'done' }>) => void;
  /** What is stored may differ from what the page shows: read it again. */
  onStale: () => void;
}

function DiffSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Flex direction="column" gap="1">
      <Text size="2" weight="medium">{title}</Text>
      <Flex direction="column" gap="1" asChild>
        <ul style={{ margin: 0, paddingLeft: 'var(--space-4)' }}>{children}</ul>
      </Flex>
    </Flex>
  );
}

export function ModeDiffDialog({
  open,
  mode,
  overrides,
  contractVersion,
  modelNames,
  onClose,
  onApplied,
  onStale,
}: ModeDiffDialogProps) {
  const { t } = useTranslation();
  const [phase, setPhase] = useState<Phase>('previewing');
  const [preview, setPreview] = useState<AiModePreview | null>(null);
  const [refusal, setRefusal] = useState<AiModeRefusal | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [progress, setProgress] = useState<AiModeProgress | null>(null);
  const [result, setResult] = useState<Extract<AiModeApplyOutcome, { kind: 'done' }> | null>(null);
  /** Set only with evidence: the document moved past the one the save was pinned to. */
  const [notSavedMode, setNotSavedMode] = useState<string | null>(null);
  /** The confirmed preview: the save is pinned to its document digest and makes its moves. */
  const [confirmed, setConfirmed] = useState<AiModePreview | null>(null);
  const previewCall = useRef(0);
  const checkCall = useRef(0);
  const mounted = useRef(true);

  const runPreview = useCallback(async () => {
    const call = ++previewCall.current;
    setPhase('previewing');
    setPreview(null);
    setRefusal(null);
    try {
      const next = await AiModeApi.preview({ mode, overrides, contractVersion });
      if (call !== previewCall.current) return;
      setPreview(next);
      setPhase('ready');
    } catch (err: unknown) {
      if (call !== previewCall.current) return;
      setRefusal(err instanceof AiModeRefusalError ? err.refusal : { code: 'unavailable', message: null, reasons: [] });
      setPhase('previewFailed');
    }
  }, [mode, overrides, contractVersion]);

  useEffect(() => {
    if (!open) {
      previewCall.current += 1;
      checkCall.current += 1;
      return;
    }
    setNotice(null);
    setProgress(null);
    setResult(null);
    setNotSavedMode(null);
    void runPreview();
  }, [open, runPreview]);

  // Leaving the page while a save is checked stops the checks (closing does it through `!open`).
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      previewCall.current += 1;
      checkCall.current += 1;
    };
  }, []);

  const isTarget = useCallback(
    (status: AiModeStatus | null) =>
      !!status?.stored && status.stored.mode === mode && sameOverrides(status.stored.overrides ?? {}, overrides),
    [mode, overrides],
  );

  /**
   * One look at what is stored. Saved: the stored mode is the request and, when the confirmed preview
   * moved roles or defaults, a fresh preview of the same document (equal digests) has none left to move
   * (the mode alone may have been stored before this save). Not saved: the document is no longer the one the save was pinned to
   * (its compare-and-set can never land) and it does not hold the request. Anything else, including
   * a failed read, is not known yet: the server keeps working after the client leaves, so the save
   * may still land.
   */
  const recheck = useCallback(
    async (pinned: AiModePreview | null): Promise<Recheck> => {
      const pinnedDigest = pinned?.docDigest ?? '';
      const needsMoves = !!pinned && movesModels(pinned.diff);
      // The mode and the moves count only when both reads saw one document: another save between them could
      // otherwise pair this request's mode with another change's moves.
      const landed = (status: AiModeStatus | null, now: AiModePreview | null) =>
        isTarget(status) &&
        (!needsMoves || (!!now && !movesModels(now.diff) && !!status?.docDigest && status.docDigest === now.docDigest));
      const status = await AiModeApi.getStatus().catch(() => null);
      if (landed(status, null)) return { kind: 'saved' };
      if (!pinnedDigest && !isTarget(status)) return { kind: 'pending' };
      const now = await AiModeApi.preview({ mode, overrides, contractVersion }).catch(() => null);
      if (landed(status, now)) return { kind: 'saved' };
      if (!pinnedDigest || !now?.docDigest || now.docDigest === pinnedDigest) return { kind: 'pending' };
      // The save may have landed between the two reads: read the mode again before saying no.
      const after = await AiModeApi.getStatus().catch(() => null);
      if (landed(after, now)) return { kind: 'saved' };
      if (!after || isTarget(after)) return { kind: 'pending' };
      return { kind: 'notSaved', mode: after.effective.mode };
    },
    [isTarget, mode, overrides, contractVersion],
  );

  const settle = useCallback(
    async (pinned: AiModePreview | null) => {
      if (!mounted.current) return;
      const call = ++checkCall.current;
      setPhase('checking');
      setNotSavedMode(null);
      setRefusal(null);
      const deadline = Date.now() + AI_MODE_RECHECK_TIMEOUT_MS;
      for (;;) {
        const verdict = await recheck(pinned);
        if (call !== checkCall.current) return;
        if (verdict.kind === 'saved') {
          const saved = { kind: 'done', changed: true, mode, reconciled: true } as const;
          setResult(saved);
          setPhase('done');
          onApplied(saved);
          return;
        }
        if (verdict.kind === 'notSaved') {
          setNotSavedMode(verdict.mode);
          setPhase('failed');
          onStale();
          return;
        }
        if (Date.now() >= deadline) {
          setPhase('unknown');
          onStale();
          return;
        }
        await wait(AI_MODE_RECHECK_INTERVAL_MS);
        if (call !== checkCall.current) return;
      }
    },
    [recheck, mode, onApplied, onStale],
  );

  const close = () => {
    if (phase === 'checking' || phase === 'unknown') {
      // Stop looking; the page reads what is stored instead.
      checkCall.current += 1;
      onStale();
    }
    onClose();
  };

  const confirm = async () => {
    if (!preview) return;
    const confirmedNow = preview;
    setConfirmed(confirmedNow);
    setPhase('applying');
    setNotice(null);
    setProgress(null);
    const outcome = await AiModeApi.apply(
      { mode, overrides, contractVersion, confirmDiffHash: confirmedNow.diffHash },
      { onProgress: setProgress },
    );
    if (!mounted.current) return;
    if (outcome.kind === 'done') {
      setResult(outcome);
      setPhase('done');
      onApplied(outcome);
      return;
    }
    if (outcome.kind === 'refused' && outcome.refusal.code === 'AI_MODE_DIFF_CHANGED') {
      // Someone changed the AI model settings after this preview: show the new diff, ask again.
      setNotice(t('workspace.aiModels.aiMode.errors.AI_MODE_DIFF_CHANGED'));
      onStale();
      await runPreview();
      return;
    }
    if (outcome.kind === 'interrupted') {
      // The stream went quiet or dropped before it said how the job ended: find out from what is stored.
      await settle(confirmedNow);
      return;
    }
    setRefusal(outcome.refusal);
    setPhase('failed');
    onStale();
  };

  const nameOf = (key: string | null) => (key ? (modelNames.get(key) ?? key) : t('workspace.aiModels.aiMode.values.none'));
  const busy = phase === 'previewing' || phase === 'applying' || phase === 'checking';
  const refusalTerm = refusal
    ? aiModeRefusalTerm(t, refusal.model || !refusal.modelKey ? refusal : { ...refusal, model: nameOf(refusal.modelKey) })
    : null;
  const stepTerm = progress ? aiModeStepTerm(t, progress) : null;
  const diff = preview?.diff;

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        // The job runs to its end once the save has started; the dialog stays until it reports.
        if (!next && phase !== 'applying') close();
      }}
    >
      <Dialog.Content style={{ maxWidth: 600 }} aria-describedby={undefined}>
        <Dialog.Title>{t('workspace.aiModels.aiMode.dialog.title', { mode: aiModeName(t, mode) })}</Dialog.Title>

        <Flex direction="column" gap="3">
          {notice ? (
            <Callout.Root color="amber" size="1" role="status">
              <Callout.Icon><MaterialIcon name="sync_problem" size={16} /></Callout.Icon>
              <Callout.Text>{notice}</Callout.Text>
            </Callout.Root>
          ) : null}

          {phase === 'previewing' ? (
            <Flex align="center" gap="2">
              <Spinner size={16} />
              <Text size="2" color="gray">{t('workspace.aiModels.aiMode.dialog.loading')}</Text>
            </Flex>
          ) : null}

          {(phase === 'previewFailed' || phase === 'failed') && (refusalTerm || notSavedMode) ? (
            <Callout.Root color="red" size="1" role="alert">
              <Callout.Icon><MaterialIcon name="error_outline" size={16} /></Callout.Icon>
              <Flex direction="column" gap="1">
                <Callout.Text>
                  {notSavedMode
                    ? t('workspace.aiModels.aiMode.dialog.notSaved', { mode: aiModeName(t, notSavedMode) })
                    : refusalTerm.text}
                </Callout.Text>
                {refusal && refusal.code === 'unavailable' && refusal.message && !notSavedMode ? (
                  <Text size="1">{refusal.message}</Text>
                ) : null}
                {refusalTerm && !notSavedMode ? <AiModeRawId term={refusalTerm} /> : null}
              </Flex>
            </Callout.Root>
          ) : null}

          {phase === 'unknown' ? (
            <Callout.Root color="amber" size="1" role="status">
              <Callout.Icon><MaterialIcon name="help_outline" size={16} /></Callout.Icon>
              <Callout.Text>{t('workspace.aiModels.aiMode.dialog.interrupted')}</Callout.Text>
            </Callout.Root>
          ) : null}

          {diff && (phase === 'ready' || phase === 'applying') ? (
            <Flex direction="column" gap="3" data-testid="ai-mode-diff">
              {diff.roles.length > 0 ? (
                <DiffSection title={t('workspace.aiModels.aiMode.dialog.roles')}>
                  {diff.roles.map((row) => (
                    <li key={`role-${row.role}`}>
                      <Text size="2">
                        {t('workspace.aiModels.aiMode.dialog.change', { name: row.role, from: nameOf(row.from), to: nameOf(row.to) })}
                      </Text>
                    </li>
                  ))}
                </DiffSection>
              ) : null}
              {diff.defaults.length > 0 ? (
                <DiffSection title={t('workspace.aiModels.aiMode.dialog.defaults')}>
                  {diff.defaults.map((row) => (
                    <li key={`default-${row.modelType}`}>
                      <Text size="2">
                        {t('workspace.aiModels.aiMode.dialog.change', { name: row.modelType, from: nameOf(row.from), to: nameOf(row.to) })}
                      </Text>
                    </li>
                  ))}
                </DiffSection>
              ) : null}
              {diff.blocked.length > 0 ? (
                <DiffSection title={t('workspace.aiModels.aiMode.dialog.blocked')}>
                  {diff.blocked.map((row) => (
                    <li key={`blocked-${row.modelType}-${row.modelKey}`}>
                      <Text size="2">{row.name || nameOf(row.modelKey)}</Text>
                    </li>
                  ))}
                </DiffSection>
              ) : null}
              {diff.policy.length > 0 ? (
                <DiffSection title={t('workspace.aiModels.aiMode.dialog.policy')}>
                  {diff.policy.map((row) => {
                    const label = aiModeSettingLabel(t, row.key);
                    const from = aiModeValueTerm(t, row.key, row.from);
                    const to = aiModeValueTerm(t, row.key, row.to);
                    const liveness = aiModeLivenessTerm(t, row.liveness, row.rawLiveness);
                    return (
                      <li key={`policy-${row.key}`}>
                        <Flex align="center" gap="2" wrap="wrap">
                          <Text size="2">
                            {t('workspace.aiModels.aiMode.dialog.change', { name: label.text, from: from.text, to: to.text })}
                          </Text>
                          <AiModeRawId term={label} />
                          <AiModeRawId term={from} />
                          <AiModeRawId term={to} />
                          <Badge size="1" color="gray" variant="soft">{liveness.text}</Badge>
                          <AiModeRawId term={liveness} />
                        </Flex>
                      </li>
                    );
                  })}
                </DiffSection>
              ) : null}
              {/* A role falls back to the default chat model; a type's default with nothing local has no fallback. */}
              {(
                [
                  ['unresolved', diff.unresolved.filter((row) => row.role !== null)],
                  ['unresolvedDefaults', diff.unresolved.filter((row) => row.role === null)],
                ] as const
              ).map(([key, rows]) =>
                rows.length > 0 ? (
                  <DiffSection key={key} title={t(`workspace.aiModels.aiMode.dialog.${key}`)}>
                    {rows.map((row) => (
                      <li key={`${key}-${row.modelType}-${row.role ?? ''}`}>
                        <Text size="2">
                          {t('workspace.aiModels.aiMode.dialog.unresolvedRow', { name: row.role ?? row.modelType, model: nameOf(row.modelKey) })}
                        </Text>
                      </li>
                    ))}
                  </DiffSection>
                ) : null,
              )}
              {isAiModeDiffEmpty(diff) ? (
                <Text size="2" color="gray">{t('workspace.aiModels.aiMode.dialog.noChanges')}</Text>
              ) : null}
              <Text size="1" color="gray">{t('workspace.aiModels.aiMode.propagation')}</Text>
            </Flex>
          ) : null}

          {phase === 'applying' ? (
            <Flex align="center" gap="2" role="status" aria-live="polite">
              <Spinner size={16} />
              <Text size="2" color="gray">{stepTerm ? stepTerm.text : t('workspace.aiModels.aiMode.dialog.applying')}</Text>
              {stepTerm ? <AiModeRawId term={stepTerm} /> : null}
            </Flex>
          ) : null}

          {phase === 'checking' ? (
            <Flex align="center" gap="2" role="status" aria-live="polite">
              <Spinner size={16} />
              <Text size="2" color="gray">{t('workspace.aiModels.aiMode.dialog.checking')}</Text>
            </Flex>
          ) : null}

          {phase === 'done' && result ? (
            <Callout.Root color="green" size="1" role="status">
              <Callout.Icon><MaterialIcon name="check_circle" size={16} /></Callout.Icon>
              <Callout.Text>
                {result.changed
                  ? t('workspace.aiModels.aiMode.dialog.done', { mode: aiModeName(t, result.mode ?? mode) })
                  : t('workspace.aiModels.aiMode.dialog.doneUnchanged')}{' '}
                {t('workspace.aiModels.aiMode.propagation')}
              </Callout.Text>
            </Callout.Root>
          ) : null}
        </Flex>

        <Box mt="4">
          <Flex justify="end" gap="2" wrap="wrap">
            {phase === 'done' || phase === 'failed' || phase === 'checking' || phase === 'unknown' ? (
              <>
                <Button type="button" variant="soft" color="gray" onClick={close}>
                  {t('workspace.aiModels.aiMode.dialog.close')}
                </Button>
                {phase === 'unknown' ? (
                  <Button type="button" onClick={() => void settle(confirmed)}>
                    {t('workspace.aiModels.aiMode.dialog.checkAgain')}
                  </Button>
                ) : null}
                {/* Saved, but the services were not told: the same request again tells them and changes nothing. */}
                {phase === 'failed' && refusal?.code === 'AI_MODE_PUBLISH_FAILED' && preview ? (
                  <Button type="button" onClick={() => void confirm()}>
                    {t('workspace.aiModels.aiMode.dialog.confirm')}
                  </Button>
                ) : null}
              </>
            ) : (
              <>
                <Button type="button" variant="soft" color="gray" disabled={phase === 'applying'} onClick={onClose}>
                  {t('workspace.aiModels.aiMode.dialog.cancel')}
                </Button>
                {phase === 'previewFailed' ? (
                  <Button type="button" onClick={() => void runPreview()}>
                    {t('workspace.aiModels.aiMode.retry')}
                  </Button>
                ) : (
                  <Button type="button" disabled={busy || !preview} onClick={() => void confirm()}>
                    {phase === 'applying' ? <Spinner size={14} /> : null}
                    {t('workspace.aiModels.aiMode.dialog.confirm')}
                  </Button>
                )}
              </>
            )}
          </Flex>
        </Box>
      </Dialog.Content>
    </Dialog.Root>
  );
}
