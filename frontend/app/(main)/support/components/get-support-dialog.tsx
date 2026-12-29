'use client';

import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Flex, Tooltip, VisuallyHidden } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { isProcessedError } from '@/lib/api';
import { asSentence, describeFailure } from '@/lib/api/error-description';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { getRecentErrors, installRecentErrorRecorder, type RecentError } from '@/lib/support/recent-errors';
import { useFeedbackDialogStore } from '../../feedback/store';
import { SupportApi } from '../api';
import { areaForPath } from '../areas';
import { useSupportDialogStore } from '../store';
import type { SupportAreaKey, SupportContext, SupportDraft, SupportRow } from '../types';
import { MAIL_DETAILS_SEPARATOR, describeBrowser, newRequestKey } from '../utils';
import { AREA_HINT_ID, AreaStep } from './area-step';
import { DetailsStep, MIN_DESCRIPTION } from './details-step';
import { needsEmailApp, SavedView, useEmailApp, type FinishedRequest, type MailDraft } from './result-step';
import { StepIndicator } from './step-indicator';
import { FormFieldsSkeleton } from '@/app/components/data-display/page-skeletons';
import { appLocale } from '@/lib/utils/app-locale';

type LoadState = 'loading' | 'ready' | 'error';
type Step = 'area' | 'details';

const BLOCKED_REASON_ID = 'support-blocked-reason';

// Rows the server sends in English; shown in the user's language.
const ROW_KEYS: Record<string, { label: string; sentPart: string }> = {
  Workspace: { label: 'support.details.rows.workspace', sentPart: 'support.details.sentParts.workspace' },
  'Signed in as': { label: 'support.details.rows.signedInAs', sentPart: 'support.details.sentParts.identity' },
};

function emptyDraft(): SupportDraft {
  return { area: null, description: '', files: [], includeErrors: true, requestKey: newRequestKey() };
}

function issueLabel(t: TFunction, area: SupportAreaKey): string {
  return area === 'other' ? t('support.issueOther') : t(`support.areas.${area}.label`);
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString(appLocale(), { hour: 'numeric', minute: '2-digit' });
}

export function GetSupportDialog() {
  const openCount = useSupportDialogStore((s) => s.openCount);
  // During render, not in an effect: calls that other components start from
  // their own effects in this same commit have to be watched already.
  useState(installRecentErrorRecorder);

  // A new key per open: nothing typed, picked or attached survives a close.
  return <SupportDialog key={openCount} />;
}

function SupportDialog() {
  const { t, i18n } = useTranslation();
  const isOpen = useSupportDialogStore((s) => s.isOpen);
  const close = useSupportDialogStore((s) => s.close);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const openFeedback = useFeedbackDialogStore((s) => s.open);

  const [draft, setDraft] = useState(emptyDraft);
  const [recentErrors] = useState(getRecentErrors);
  const [context, setContext] = useState<SupportContext | null>(null);
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [reloadKey, setReloadKey] = useState(0);
  const [step, setStep] = useState<Step>('area');
  const [submitting, setSubmitting] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [canEmailInstead, setCanEmailInstead] = useState(false);
  const [finished, setFinished] = useState<FinishedRequest | null>(null);

  const updateDraft = useCallback(
    (patch: Partial<SupportDraft>) => setDraft((current) => ({ ...current, ...patch })),
    [],
  );

  useEffect(() => {
    if (!isOpen) return;
    const controller = new AbortController();
    setLoadState('loading');
    SupportApi.getContext(controller.signal)
      .then((loaded) => {
        setContext(loaded);
        setLoadState('ready');
      })
      .catch(() => {
        if (!controller.signal.aborted) setLoadState('error');
      });
    return () => controller.abort();
  }, [isOpen, reloadKey]);

  const area = draft.area;
  const lastError = recentErrors.at(-1);
  const suggested = lastError ? areaForPath(lastError.path) : null;

  const describeError = (error: RecentError): string => {
    const errorArea = areaForPath(error.path);
    const values = { status: error.status, time: formatTime(error.at) };
    return errorArea
      ? t('support.details.errorLine', { ...values, area: t(`support.areas.${errorArea}.label`) })
      : t('support.details.errorLineUnknown', values);
  };

  const browser = typeof navigator === 'undefined' ? '' : describeBrowser(navigator.userAgent);

  const detailRows: SupportRow[] = area
    ? [
        { label: t('support.details.rows.issue'), value: issueLabel(t, area) },
        ...(context?.details ?? []).map((row) => ({
          label: ROW_KEYS[row.label] ? t(ROW_KEYS[row.label].label) : row.label,
          value: row.value,
        })),
        { label: t('support.details.rows.browser'), value: browser },
      ]
    : [];

  const sentParts = [
    ...(context?.details ?? []).map((row) => (ROW_KEYS[row.label] ? t(ROW_KEYS[row.label].sentPart) : row.label)),
    t('support.details.sentParts.browser'),
    ...(draft.includeErrors && recentErrors.length > 0 ? [t('support.details.sentParts.errors')] : []),
  ];
  const sentSummary = t('support.details.sentWith', {
    list: new Intl.ListFormat(i18n.language, { type: 'conjunction' }).format(sentParts),
  });

  const blockedReason = (): string | null => {
    if (step === 'area') return area ? null : t('support.blocked.area');
    const left = MIN_DESCRIPTION - draft.description.trim().length;
    return left > 0 ? t('support.blocked.description', { min: MIN_DESCRIPTION, left }) : null;
  };
  const blocked = loadState === 'ready' && !finished ? blockedReason() : null;

  // What a stray click outside would lose: typed text, or the ready-made email when nothing has reached support.
  const hasUnsentText = finished
    ? needsEmailApp(finished)
    : draft.description.trim().length > 0 || draft.files.length > 0;

  const emailApp = useEmailApp(finished && needsEmailApp(finished) ? finished.mail : null, draft.files.length, close);

  const buildMail = (reference: string | null): MailDraft => {
    const issue = area ? issueLabel(t, area) : '';
    const workspace = context?.workspaceName ?? '';
    const details = [
      ...(reference ? [`${t('support.result.referenceLabel')}: ${reference}`] : []),
      `${t('support.details.rows.issue')}: ${issue}`,
      ...(context?.details ?? []).map((row) => `${row.label}: ${row.value}`),
      `${t('support.details.rows.browser')}: ${browser}`,
      ...(draft.includeErrors
        ? recentErrors.map((error) => `${error.method} ${error.path} · ${error.status} · ${error.requestId ?? '-'} · ${error.at}`)
        : []),
    ];
    return {
      to: context?.supportEmail ?? '',
      subject: `[Support · ${issue}]${workspace ? ` ${workspace}` : ''}${reference ? ` · ${reference}` : ''}`,
      body: `${draft.description.trim()}${MAIL_DETAILS_SEPARATOR}${details.join('\n')}`,
    };
  };

  // One key per distinct request: a retry of the same one is answered with the first result, an edited one must be sent.
  const [attempt, setAttempt] = useState<{ base: string; fingerprint: string; key: string } | null>(null);

  const send = async () => {
    if (!context || !area || blocked || submitting) return;
    const fingerprint = JSON.stringify([
      area,
      draft.description.trim(),
      draft.includeErrors,
      draft.files.map((file) => `${file.name}:${file.size}:${file.lastModified}`),
    ]);
    const previous = attempt?.base === draft.requestKey ? attempt : null;
    const requestKey = !previous ? draft.requestKey : previous.fingerprint === fingerprint ? previous.key : newRequestKey();
    setAttempt({ base: draft.requestKey, fingerprint, key: requestKey });
    setSubmitting(true);
    setSendError(null);
    setCanEmailInstead(false);
    try {
      const result = await SupportApi.submit({
        area,
        description: draft.description.trim(),
        requestKey,
        recentErrors: draft.includeErrors ? recentErrors : [],
        files: draft.files,
      });
      setFinished({ kind: 'saved', result, mail: buildMail(result.reference) });
    } catch (error) {
      const status = isProcessedError(error) ? error.statusCode : undefined;
      if (status === 429) {
        setFinished({ kind: 'limit', mail: buildMail(null) });
      } else if (status === 400 || status === 413) {
        // Something in the request to fix (a file too big, a missing field): the server says what.
        setSendError(describeFailure(error, t('support.errors.send')));
      } else {
        // The server could not take it: say why when it said so for a reader, and offer email instead.
        const reason = isProcessedError(error) ? describeFailure(error) : '';
        const failed = t('support.errors.send');
        setSendError(reason ? `${asSentence(failed)} ${reason}` : failed);
        setCanEmailInstead(true);
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleOpenChange = (next: boolean) => {
    if (!next && !submitting) close();
  };

  const cancelButton = (
    <Button intent="secondary" onClick={close} disabled={submitting}>
      {t('support.cancel')}
    </Button>
  );

  const primaryButton = (label: string, onClick: () => void) => {
    const button = (
      <Button
        onClick={onClick}
        disabled={blocked !== null}
        loading={submitting}
        loadingLabel={t('support.sending')}
        aria-describedby={blocked ? BLOCKED_REASON_ID : undefined}
        // A disabled button gets no hover events; let the wrapper show the tooltip.
        style={blocked ? { flexGrow: 1, pointerEvents: 'none' } : undefined}
      >
        {label}
      </Button>
    );
    return blocked ? (
      <Tooltip content={blocked}>
        <Flex asChild flexGrow={{ initial: '1', xs: '0' }}>
          <span>
            {button}
            <VisuallyHidden id={BLOCKED_REASON_ID}>{blocked}</VisuallyHidden>
          </span>
        </Flex>
      </Tooltip>
    ) : (
      button
    );
  };

  let title = t('support.title');
  let description: ReactNode;
  let body: ReactNode;
  let footer: ReactNode = cancelButton;
  let isAreaStep = false;
  const saved = finished?.kind === 'saved' && !needsEmailApp(finished) ? finished.result : null;

  if (loadState === 'loading') {
    body = <FormFieldsSkeleton fields={3} />;
  } else if (loadState === 'error' || !context) {
    body = (
      <Notice tone="danger" role="alert">
        {t('support.errors.load')}
      </Notice>
    );
    footer = (
      <>
        {cancelButton}
        <Button onClick={() => setReloadKey((key) => key + 1)}>{t('support.errors.retry')}</Button>
      </>
    );
  } else if (saved) {
    title = saved.outcome === 'pending' ? t('support.result.pendingTitle') : t('support.result.sentTitle');
    body = <SavedView result={saved} />;
    footer = <Button onClick={close}>{t('support.result.done')}</Button>;
  } else if (finished && emailApp) {
    title = t('support.email.title');
    description =
      finished.kind === 'limit'
        ? t('support.email.limit')
        : finished.kind === 'unsaved'
          ? t('support.email.unsaved')
          : finished.result.outcome === 'no_smtp'
            ? t('support.email.noSmtp', { reference: finished.result.reference })
            : t('support.email.failed', { reference: finished.result.reference });
    body = emailApp.body;
    footer = emailApp.footer;
  } else if (step === 'area' || !area) {
    isAreaStep = true;
    body = (
      <Flex direction="column" gap="4">
        <StepIndicator current={1} />
        <AreaStep
          selected={area}
          suggested={suggested}
          suggestionTime={lastError ? formatTime(lastError.at) : null}
          onSelect={(key) => updateDraft({ area: key })}
        />
      </Flex>
    );
    footer = (
      <>
        {/* Feedback is emailed too and refuses to open without SMTP, so the link would close this dialog for nothing. */}
        {context.smtpConfigured && (
          <Flex justify="center" width={{ initial: '100%', xs: 'auto' }} mr={{ initial: '0', xs: 'auto' }}>
            <Button
              intent="link"
              icon="lightbulb"
              onClick={() => {
                close();
                openFeedback();
              }}
            >
              {t('support.areaStep.idea')}
            </Button>
          </Flex>
        )}
        {cancelButton}
        {primaryButton(t('support.continue'), () => setStep('details'))}
      </>
    );
  } else {
    body = (
      <Flex direction="column" gap="4">
        <StepIndicator current={2} />
        <DetailsStep
          area={area}
          draft={draft}
          onChange={updateDraft}
          onChangeArea={() => setStep('area')}
          isAdmin={isAdmin}
          smtpConfigured={context.smtpConfigured}
          supportEmail={context.supportEmail}
          disabled={submitting}
          detailRows={detailRows}
          sentSummary={sentSummary}
          recentErrors={recentErrors}
          describeError={describeError}
        />
        {sendError && (
          <Notice
            tone="danger"
            role="alert"
            action={
              canEmailInstead && (
                <Button
                  intent="link"
                  size="sm"
                  icon="mail"
                  type="button"
                  onClick={() => setFinished({ kind: 'unsaved', mail: buildMail(null) })}
                >
                  {t('support.errors.emailInstead')}
                </Button>
              )
            }
          >
            {sendError}
          </Notice>
        )}
      </Flex>
    );
    footer = (
      <>
        <Button
          intent="secondary"
          onClick={() => setStep('area')}
          disabled={submitting}
          style={{ marginInlineEnd: 'auto' }}
        >
          {t('support.back')}
        </Button>
        {cancelButton}
        {primaryButton(context.smtpConfigured ? t('support.send') : t('support.continue'), () => void send())}
      </>
    );
  }

  return (
    <AppDialog
      open={isOpen}
      onOpenChange={handleOpenChange}
      title={title}
      description={description}
      hideTitle={saved !== null}
      width="lg"
      busy={submitting}
      footer={footer}
      {...(isAreaStep ? { 'aria-describedby': AREA_HINT_ID } : {})}
      // Nothing is kept after closing, so a stray click outside must not throw away what was typed.
      onPointerDownOutside={(event) => {
        if (hasUnsentText) event.preventDefault();
      }}
    >
      {body}
    </AppDialog>
  );
}
