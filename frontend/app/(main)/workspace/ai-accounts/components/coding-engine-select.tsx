'use client';

import React, { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { engineName, reasonKey } from '../access-copy';
import type { CodingEngineOption } from '../types';

const selectStyle: React.CSSProperties = {
  backgroundColor: 'var(--gray-2)',
  color: 'var(--gray-12)',
  border: '1px solid var(--gray-5)',
  borderRadius: 'var(--radius-2)',
  padding: '0 8px',
  height: '36px',
  fontSize: '14px',
  width: '100%',
  maxWidth: 420,
  outline: 'none',
  appearance: 'auto',
};

export interface CodingEngineChoice {
  value: string;
  label: string;
}

/** Why an engine cannot be used now, in the pickers' words (the server's code; a generic one if unknown). */
export function useEngineReason(): (reason: string | null) => string {
  const { t } = useTranslation();
  return (reason) => {
    const code = reason ?? 'unknown';
    return t(`aiAccounts.codingEngine.reasons.${code}`, { defaultValue: t(reasonKey(code)) });
  };
}

/**
 * One coding-engine choice (ENGPICK): the fixed choices around the engines
 * the org allows. A native select, so a disabled
 * engine is announced with its reason, which is part of the option's text.
 */
export function CodingEngineSelect({
  label,
  helper,
  value,
  leading,
  engines,
  trailing = [],
  onChange,
  disabled = false,
  error = null,
  audience = 'member',
}: {
  label: string;
  helper: string;
  value: string;
  leading: readonly CodingEngineChoice[];
  engines: readonly CodingEngineOption[];
  trailing?: readonly CodingEngineChoice[];
  onChange: (value: string) => void;
  disabled?: boolean;
  error?: string | null;
  /** Who reads it: an admin is told how to turn engines on, anyone else to ask their admin. */
  audience?: 'admin' | 'member';
}) {
  const id = useId();
  return (
    <Flex direction="column" gap="1">
      <Text as="label" htmlFor={id} size="2" weight="bold">
        {label}
      </Text>
      <select
        id={id}
        value={value}
        aria-describedby={`${id}-helper${error ? ` ${id}-error` : ''}`}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        style={selectStyle}
      >
        <CodingEngineOptions value={value} leading={leading} engines={engines} trailing={trailing} />
      </select>
      <Text id={`${id}-helper`} size="1" color="gray">
        {helper}
      </Text>
      <NotInstalled engines={engines} />
      <RunsOff engines={engines} audience={audience} />
      {error && (
        <Text id={`${id}-error`} size="1" role="alert" style={{ color: 'var(--red-11)' }}>
          {error}
        </Text>
      )}
    </Flex>
  );
}

/**
 * An engine the server has no image for is not a setting anyone can turn on here: it says who installs it and how
 * (`engine-build.sh KIND` on the server), so the person reading it can act or pass it on.
 */
function NotInstalled({ engines }: { engines: readonly CodingEngineOption[] }) {
  const { t } = useTranslation();
  const missing = engines.filter((engine) => !engine.available && engine.reason === 'engine_unavailable');
  if (missing.length === 0) return null;
  return (
    <>
      {missing.map((engine) => (
        <Text key={engine.kind} size="1" color="gray" data-testid={`engine-not-installed-${engine.kind}`}>
          {engine.kind === 'claude_code' && engine.version
            ? // Claude Code is never pulled: it is built from the admin's own claude binary at the release's version.
              t('aiAccounts.codingEngine.notInstalledClaudeCode', {
                engine: engineName(engine.kind),
                version: engine.version,
                command: 'deployment/sandbox-images/claude-code/build.sh',
              })
            : t('aiAccounts.codingEngine.notInstalledHow', {
                engine: engineName(engine.kind),
                command: `deployment/sandbox-images/engine-build.sh ${engine.kind}`,
              })}
        </Text>
      ))}
    </>
  );
}

/**
 * Live workers run no engines (`HARNESS_ENGINE_RUNS` off): one switch on the server turns them all on, which only
 * whoever runs the server can do, so an admin reads the fix and anyone else is told to ask.
 */
function RunsOff({ engines, audience }: { engines: readonly CodingEngineOption[]; audience: 'admin' | 'member' }) {
  const { t } = useTranslation();
  if (!engines.some((engine) => !engine.available && engine.reason === 'engine_runs_off')) return null;
  return (
    <Text size="1" color="gray" data-testid="engine-runs-off">
      {t(audience === 'admin' ? 'aiAccounts.codingEngine.runsOffAdmin' : 'aiAccounts.codingEngine.runsOffMember')}
    </Text>
  );
}

/** The options of a coding-engine select: an engine the org cannot use now is disabled with its reason in its text. */
export function CodingEngineOptions({
  value,
  leading,
  engines,
  trailing = [],
}: {
  value: string;
  leading: readonly CodingEngineChoice[];
  engines: readonly CodingEngineOption[];
  trailing?: readonly CodingEngineChoice[];
}) {
  const reasonOf = useEngineReason();
  const fixed = [...leading, ...trailing];
  const listed = engines.some((engine) => engine.kind === value) || fixed.some((c) => c.value === value);
  return (
    <>
      {leading.map((choice) => (
        <option key={choice.value} value={choice.value}>
          {choice.label}
        </option>
      ))}
      {engines.map((engine) => (
        <option key={engine.kind} value={engine.kind} disabled={!engine.available}>
          {engine.available ? engineName(engine.kind) : `${engineName(engine.kind)} – ${reasonOf(engine.reason)}`}
        </option>
      ))}
      {trailing.map((choice) => (
        <option key={choice.value} value={choice.value}>
          {choice.label}
        </option>
      ))}
      {!listed && (
        // A stored engine the org no longer allows stays visible, never silently swapped.
        <option value={value} disabled>
          {`${engineName(value)} – ${reasonOf('engine_profile_widening')}`}
        </option>
      )}
    </>
  );
}
