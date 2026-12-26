'use client';

import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Switch, Text } from '@radix-ui/themes';
import { useToastStore } from '@/lib/store/toast-store';
import { ModelAccountsApi, isAccountsError, toAccountsError } from '../../ai-accounts/api';
import { failureText } from '../../ai-accounts/failure-text';
import { SettingsSection } from '../../components/settings-section';
import { CodingEngineSelect } from '../../ai-accounts/components/coding-engine-select';
import { EngineIsolationNotice } from '../../ai-accounts/components/engine-isolation-notice';
import { LoadState, type Load } from '../../ai-accounts/components/load-state';
import { ENGINE_SETUP_READ } from '../../ai-accounts/engine-setup';
import type { CodingEngineView } from '../../ai-accounts/types';
import { EngineCards } from './engine-cards';
import { EngineSetupChecklist } from './engine-setup-checklist';

const K = 'aiAccounts.codingEngine';
const NONE = 'none';

/** Dispatched on `window` by a setting that changes which engines the org allows: the card reads them again. */
export const CODING_ENGINES_CHANGED = 'pipeshub:coding-engines-changed';

/** Tells the workspace banner what this page just read, so it follows a re-check. */
const announce = (view: CodingEngineView) => {
  window.dispatchEvent(new CustomEvent<CodingEngineView>(ENGINE_SETUP_READ, { detail: view }));
};

/**
 * "Default coding engine for the org" (ENGPICK): the engine default-chat
 * Agent-mode turns hand code and file work to unless a person chose another.
 * Saved on change; the server refuses an engine the org cannot use now.
 * Three cards: first the setup checklist (ENGINE-SETUP), folded to one line once every
 * check passes, then the engines with their states,
 * then the default itself and whether turns hand long work to the engine on their own (DEEPROUTE).
 */
export function OrgCodingEngine() {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const [load, setLoad] = useState<Load<CodingEngineView>>({ status: 'loading' });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [routeError, setRouteError] = useState<string | null>(null);

  // Every change to the shown view takes the next generation. A read applies its settings only if nothing replaced
  // the view since it started: a save that finished first is newer, so the read brings only its setup checks, which
  // a save does not answer and does not change.
  const generation = useRef(0);
  const applyRead = useCallback((view: CodingEngineView, started: number) => {
    if (started === generation.current) {
      generation.current += 1;
      setLoad({ status: 'ready', data: view });
    } else {
      setLoad((prev) => (prev.status === 'ready' ? { status: 'ready', data: { ...prev.data, setup: view.setup } } : prev));
    }
    announce(view);
  }, []);

  const read = useCallback(async () => {
    const started = generation.current;
    setLoad({ status: 'loading' });
    try {
      applyRead(await ModelAccountsApi.codingEngine(), started);
    } catch (caught) {
      if (started === generation.current) {
        setLoad({ status: 'error', error: isAccountsError(caught) ? caught : toAccountsError(caught) });
      }
    }
  }, [applyRead]);

  useEffect(() => {
    void read();
    const reread = () => void read();
    window.addEventListener(CODING_ENGINES_CHANGED, reread);
    return () => window.removeEventListener(CODING_ENGINES_CHANGED, reread);
  }, [read]);

  /** Re-check: the server asks its sources anew, and the rows update in place (no loading state). */
  const recheck = async () => {
    const started = generation.current;
    applyRead(await ModelAccountsApi.codingEngine({ fresh: true }), started);
  };

  // A save answers no setup (only `GET` does): the checklist keeps the one it read.
  const saved = (view: CodingEngineView) => {
    generation.current += 1;
    setLoad((prev) => ({
      status: 'ready',
      data: view.setup == null && prev.status === 'ready' ? { ...view, setup: prev.data.setup } : view,
    }));
  };

  const choose = async (value: string) => {
    setSaving(true);
    setError(null);
    try {
      saved(await ModelAccountsApi.putOrgCodingEngine(value === NONE ? null : value));
      addToast({ variant: 'success', title: t(`${K}.orgSaved`) });
    } catch (caught) {
      setError(failureText(t, caught, t('aiAccounts.common.failed')));
    } finally {
      setSaving(false);
    }
  };

  const route = async (on: boolean) => {
    setSaving(true);
    setRouteError(null);
    try {
      saved(await ModelAccountsApi.putOrgAutoRoute(on));
      addToast({ variant: 'success', title: t(`${K}.autoRoute.saved`) });
    } catch (caught) {
      setRouteError(failureText(t, caught, t('aiAccounts.common.failed')));
    } finally {
      setSaving(false);
    }
  };

  if (load.status !== 'ready') {
    return (
      <SettingsSection title={t(`${K}.title`)}>
        <LoadState load={load} onRetry={() => void read()}>
          {() => null}
        </LoadState>
      </SettingsSection>
    );
  }
  const view = load.data;
  return (
    <Flex direction="column" gap="5">
      {view.setup && <EngineSetupChecklist setup={view.setup} onRecheck={recheck} />}
      <EngineIsolationNotice view={view} />
      {view.setup && <EngineCards view={view} />}
      <SettingsSection title={t(`${K}.title`)}>
        <CodingEngineSelect
          inline
          label={t(`${K}.orgLabel`)}
          helper={t(`${K}.orgHelper`)}
          value={view.orgDefault ?? NONE}
          leading={[{ value: NONE, label: t(`${K}.none`) }]}
          engines={view.engines}
          onChange={(value) => void choose(value)}
          disabled={saving}
          error={error}
          audience="admin"
          setup={view.setup ? 'checklist' : undefined}
        />
        <AutoRouteSwitch checked={view.autoRoute} disabled={saving} error={routeError} onChange={(on) => void route(on)} />
      </SettingsSection>
    </Flex>
  );
}

/** DEEPROUTE: "Hand long work to the coding engine", the org's switch (on by default). */
export function AutoRouteSwitch({
  checked,
  disabled,
  error,
  onChange,
}: {
  checked: boolean;
  disabled: boolean;
  error: string | null;
  onChange: (on: boolean) => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  return (
    <Flex align="center" justify="between" gap="6" style={{ minHeight: 44 }}>
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Text as="label" htmlFor={id} size="2" weight="medium">
          {t(`${K}.autoRoute.label`)}
        </Text>
        <Text id={`${id}-help`} as="p" size="1" style={{ color: error ? 'var(--red-11)' : 'var(--slate-11)' }}>
          {error ?? t(`${K}.autoRoute.helper`)}
        </Text>
      </Box>
      <Switch
        id={id}
        aria-describedby={`${id}-help`}
        checked={checked}
        disabled={disabled}
        onCheckedChange={onChange}
        data-testid="org-auto-route"
      />
    </Flex>
  );
}
