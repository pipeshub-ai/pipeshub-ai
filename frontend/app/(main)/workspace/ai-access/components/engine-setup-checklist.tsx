'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Code, Flex, Link as RadixLink, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Link } from '@/lib/navigation';
import { Fold } from '@/app/components/ui/fold';
import { SettingsSection } from '../../components/settings-section';
import { useToastStore } from '@/lib/store/toast-store';
import { i18n } from '@/lib/i18n';
import { engineName } from '../../ai-accounts/access-copy';
import { enginesNotOk, setupCounts } from '../../ai-accounts/engine-setup';
import type { EngineSetup, SetupCheck, SetupCheckId, SetupFix, SetupReasonCode, SetupState } from '../../ai-accounts/types';

// Literal keys, so `i18n:keys` checks every one.
const NAMES: Readonly<Record<SetupCheckId, () => string>> = {
  engine_sandbox: () => i18n.t('aiAccounts.codingEngine.setup.names.engine_sandbox'),
  engine_runs: () => i18n.t('aiAccounts.codingEngine.setup.names.engine_runs'),
  isolation: () => i18n.t('aiAccounts.codingEngine.setup.names.isolation'),
  images: () => i18n.t('aiAccounts.codingEngine.setup.names.images'),
  models: () => i18n.t('aiAccounts.codingEngine.setup.names.models'),
  labs: () => i18n.t('aiAccounts.codingEngine.setup.names.labs'),
};

const MISSING: Readonly<Record<SetupCheckId, (engines: string) => string>> = {
  engine_sandbox: () => i18n.t('aiAccounts.codingEngine.setup.missing.engine_sandbox'),
  engine_runs: () => i18n.t('aiAccounts.codingEngine.setup.missing.engine_runs'),
  isolation: (engines) => i18n.t('aiAccounts.codingEngine.setup.missing.isolation', { engines }),
  images: (engines) => i18n.t('aiAccounts.codingEngine.setup.missing.images', { engines }),
  models: (engines) => i18n.t('aiAccounts.codingEngine.setup.missing.models', { engines }),
  labs: () => i18n.t('aiAccounts.codingEngine.setup.missing.labs'),
};

/**
 * A reason the state alone does not say: no sandbox by the server's own setting (not set up, so nothing to re-check),
 * a check waiting on it, or a broker that could not be reached (an outage, which a re-check may clear).
 */
const REASONS: Readonly<Record<SetupReasonCode, () => string>> = {
  code_execution_off: () => i18n.t('aiAccounts.codingEngine.setup.reason.code_execution_off'),
  no_sandbox_broker: () => i18n.t('aiAccounts.codingEngine.setup.reason.no_sandbox_broker'),
  needs_engine_sandbox: () => i18n.t('aiAccounts.codingEngine.setup.reason.needs_engine_sandbox'),
  broker_unreachable: () => i18n.t('aiAccounts.codingEngine.setup.reason.broker_unreachable'),
};

/** A check's name, in the reader's language. */
export const setupCheckName = (id: SetupCheckId): string => NAMES[id]();

/** Engine names as one phrase in the reader's language ("A, B and C"). */
export function engineList(kinds: readonly string[]): string {
  const names = kinds.map(engineName);
  try {
    return new Intl.ListFormat(i18n.language, { style: 'long', type: 'conjunction' }).format(names);
  } catch {
    return names.join(', ');
  }
}

const MARKS: Readonly<Record<SetupState, { icon: string; color: string }>> = {
  ok: { icon: 'check_circle', color: 'var(--green-11)' },
  action_needed: { icon: 'warning', color: 'var(--amber-11)' },
  // Not a failure: its source could not be read, so it is neither ok nor to fix.
  unknown: { icon: 'help_outline', color: 'var(--gray-11)' },
};

/**
 * ENGINE-SETUP for an org admin: one row per check, each failing one with its own fix, and Re-check, which asks the
 * server anew and updates the rows in place. Once every check passes it folds to one green line that opens the rows.
 */
export function EngineSetupChecklist({
  setup,
  onRecheck,
}: {
  setup: EngineSetup;
  /** Reads the view with `?fresh=1`; rejects when it could not. */
  onRecheck: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [checking, setChecking] = useState(false);
  const [failed, setFailed] = useState(false);
  const { ok, total } = setupCounts(setup);

  const recheck = async () => {
    setChecking(true);
    setFailed(false);
    try {
      await onRecheck();
    } catch {
      setFailed(true);
    } finally {
      setChecking(false);
    }
  };

  const recheckButton = (
    <Button type="button" size="1" variant="soft" color="gray" disabled={checking} onClick={() => void recheck()} data-testid="engine-setup-recheck">
      <MaterialIcon name="refresh" size={14} />
      {t(checking ? 'aiAccounts.codingEngine.setup.rechecking' : 'aiAccounts.codingEngine.setup.recheck')}
    </Button>
  );

  const checklist = (
    <Box data-testid="engine-setup-checklist">
      {failed && (
        <Text as="p" size="1" role="alert" mb="3" style={{ color: 'var(--red-11)' }}>
          {t('aiAccounts.codingEngine.setup.recheckFailed')}
        </Text>
      )}
      <div className="hairline-rows" aria-live="polite">
        {setup.checks.map((check) => (
          <CheckRow key={check.id} check={check} />
        ))}
      </div>
    </Box>
  );
  const title = t('aiAccounts.codingEngine.setup.title');

  return (
    <div id="engine-setup" role="region" aria-label={title}>
      {setup.ready ? (
        <SettingsSection>
          <div>
            <Flex align="center" gap="2" wrap="wrap" data-testid="engine-setup-ready" style={{ minHeight: 32 }}>
              <MaterialIcon name="check_circle" size={16} color="var(--green-11)" />
              <Text size="2" style={{ color: 'var(--green-11)', flex: 1, minWidth: 0 }}>
                {t('aiAccounts.codingEngine.setup.ready', { engines: engineList(setup.readyEngines) })}
              </Text>
              {open && recheckButton}
              <Button type="button" size="1" variant="soft" color="gray" aria-expanded={open} onClick={() => setOpen(!open)}>
                {t(open ? 'aiAccounts.codingEngine.setup.hideChecks' : 'aiAccounts.codingEngine.setup.showChecks')}
              </Button>
            </Flex>
            <Fold open={open}>
              <Box pt="4">{checklist}</Box>
            </Fold>
          </div>
        </SettingsSection>
      ) : (
        <SettingsSection
          title={title}
          rightAction={
            <Flex align="center" gap="3">
              <Text size="1" color="gray" data-testid="engine-setup-count">
                {t('aiAccounts.codingEngine.setup.count', { ok, total })}
              </Text>
              {recheckButton}
            </Flex>
          }
        >
          {checklist}
        </SettingsSection>
      )}
    </div>
  );
}

function CheckRow({ check }: { check: SetupCheck }) {
  const { t } = useTranslation();
  const mark = MARKS[check.state];
  const line =
    check.state === 'ok'
      ? null
      : check.reasonCode === 'broker_unreachable' && check.id !== 'engine_sandbox'
        ? // The install hint once, on the engine sandbox row; the rows it also leaves unknown only say so.
          t('aiAccounts.codingEngine.setup.reason.broker_unreachable_short')
        : check.reasonCode !== undefined
          ? REASONS[check.reasonCode]()
          : check.state === 'action_needed'
            ? MISSING[check.id](engineList(enginesNotOk(check)))
            : t('aiAccounts.codingEngine.setup.unknown');
  return (
    <Flex gap="2" align="start" data-testid={`engine-setup-check-${check.id}`} data-state={check.state}>
      <Box style={{ paddingTop: 2 }}>
        <MaterialIcon name={mark.icon} size={16} color={mark.color} label={stateLabel(check.state)} />
      </Box>
      <Flex direction={{ initial: 'column', sm: 'row' }} gap={{ initial: '1', sm: '4' }} style={{ flex: 1, minWidth: 0 }}>
        <Box width={{ initial: 'auto', sm: '200px' }} flexShrink="0">
          <Text size="2" weight="medium">
            {setupCheckName(check.id)}
          </Text>
        </Box>
        {line && (
          <Flex direction="column" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '20px' }}>
              {line}
            </Text>
            {check.state === 'action_needed' && check.fix && <Fix check={check.id} fix={check.fix} />}
          </Flex>
        )}
      </Flex>
    </Flex>
  );
}

const stateLabel = (state: SetupState): string =>
  state === 'ok'
    ? i18n.t('aiAccounts.codingEngine.setup.state.ok')
    : state === 'action_needed'
      ? i18n.t('aiAccounts.codingEngine.setup.state.action_needed')
      : i18n.t('aiAccounts.codingEngine.setup.state.unknown');

/** A failing check's own fix: a command to copy, a page of the app, or a guide. */
function Fix({ check, fix }: { check: SetupCheckId; fix: SetupFix }) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  if (fix.kind === 'server_command') {
    const copy = async () => {
      try {
        await navigator.clipboard.writeText(fix.value);
        addToast({ variant: 'success', title: t('aiAccounts.codingEngine.setup.copied') });
      } catch {
        // eslint-disable-next-line api-errors/no-toast-without-error -- a clipboard write failed in the browser, not an API call
        addToast({ variant: 'error', title: t('aiAccounts.codingEngine.setup.copyFailed') });
      }
    };
    return (
      <Flex align="center" gap="2" wrap="wrap">
        <Code size="1" variant="soft" style={{ wordBreak: 'break-all' }}>
          {fix.value}
        </Code>
        <Button type="button" size="1" variant="soft" color="gray" onClick={() => void copy()}>
          <MaterialIcon name="content_copy" size={14} />
          {t('aiAccounts.codingEngine.setup.copyCommand')}
        </Button>
      </Flex>
    );
  }
  if (fix.kind === 'app_link') {
    const label =
      check === 'models'
        ? t('aiAccounts.codingEngine.setup.addModel')
        : check === 'labs'
          ? t('aiAccounts.codingEngine.setup.turnOn')
          : t('aiAccounts.codingEngine.setup.openPage');
    return (
      <Box>
        <Button asChild size="1" variant="soft">
          <Link href={fix.value}>{label}</Link>
        </Button>
      </Box>
    );
  }
  return (
    <Text size="1">
      <RadixLink href={fix.value} target="_blank" rel="noopener noreferrer">
        {t('aiAccounts.codingEngine.setup.readGuide')}
      </RadixLink>
    </Text>
  );
}
