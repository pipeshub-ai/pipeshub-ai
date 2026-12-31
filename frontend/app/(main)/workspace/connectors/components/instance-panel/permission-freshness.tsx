'use client';

import { useId, useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/app/components/ui/Select';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { ConnectorsApi } from '../../api';
import type { ProcessedError } from '@/lib/api/api-error';
import { serverReason } from '../../utils/failure-messages';
import type { ConnectorInstance, PermissionFilter, PermissionFilterMode, PermissionStatus } from '../../types';

const MAX_WARNINGS = 5;
const MAX_NAMES = 10;
const REFRESH_MS = 30_000;
/** The background sweep clears this one by itself; when it cannot, the server adds `sweep_failing`, which does need someone. */
const REBUILDING = 'needs_full_pass';
const FILTER_MODES: PermissionFilterMode[] = ['inherit', 'legacy', 'scopes'];

/** The server sends codes; each is worded by one of these keys under `attention.`, and anything else by `other`. */
const ATTENTION_KEY: Record<string, string> = {
  pending_unreadable: 'unreadable',
  open_write_expired: 'unfinished',
  open_write_unleased: 'unfinished',
  open_writes_unreadable: 'unfinished',
  writes_unreadable: 'unfinished',
  stale_points: 'stale',
  sweep_failing: 'sweep',
};

/** The icon font renders its name as text, so it is hidden from screen readers: the sentence beside it carries the meaning. */
function Icon({ name, color }: { name: string; color: string }) {
  return (
    <span aria-hidden="true" style={{ display: 'inline-flex' }}>
      <MaterialIcon name={name} size={16} color={color} />
    </span>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Flex direction="column" gap="1">
      <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>{label}</Text>
      {children}
    </Flex>
  );
}

type Warning = PermissionStatus['warnings'][number];

/** One warning of the connector, worded by its code; a code this build does not know is worded as hidden items. */
function WarningText({ warning }: { warning: Warning }) {
  const { t } = useTranslation();
  const [allNames, setAllNames] = useState(false);
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.access.attention.${key}`, o);

  if (warning.code === 'github_people_unread') return <Text size="2">{k('peopleUnread')}</Text>;
  if (warning.code === 'github_people_not_linked') {
    const people = warning.people ?? [];
    const count = warning.items ?? people.length;
    const shown = allNames ? people : people.slice(0, MAX_NAMES);
    const names = shown.join(', ');
    return (
      <Flex direction="column" gap="1">
        <Text size="2">{k('people', { count })}</Text>
        {shown.length > 0 && (
          <Text size="2" style={{ overflowWrap: 'anywhere' }}>
            {shown.length < count ? k('peopleNamesFirst', { shown: shown.length, names }) : k('peopleNames', { names })}
          </Text>
        )}
        {shown.length < people.length && (
          <Button size="1" variant="ghost" style={{ alignSelf: 'start', minHeight: 44 }} onClick={() => setAllNames(true)}>
            {k('showAll', { count: people.length - shown.length })}
          </Button>
        )}
        <Text size="2">{k('peopleFix')}</Text>
      </Flex>
    );
  }
  return (
    <Text size="2">
      {warning.container && warning.items ? k('warning', { items: warning.items, container: warning.container }) : k('warningNoContainer')}
      {warning.fix?.permission && warning.fix?.vendor && ` ${k('fix', { permission: warning.fix.permission, vendor: warning.fix.vendor })}`}
    </Text>
  );
}

/** The admin-only permission status of a team connector; Overview and Settings share it through SWR's cache. */
function usePermissionStatus(instance: ConnectorInstance) {
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const id = isAdmin && instance.scope === 'team' ? instance._key : undefined;
  const swr = useSWR<PermissionStatus>(
    id ? ['connector-permission-status', id] : null,
    () => ConnectorsApi.getPermissionStatus(id as string),
    { refreshInterval: REFRESH_MS }
  );
  return { id, ...swr };
}

/**
 * Admin-only notice on a connector's Overview, shown only when permissions need someone: folders hidden while an
 * update finishes, items hidden because the sync account cannot read their permissions, people the sync could not link,
 * or a last refresh that failed (access removed in the source may still be open here). A rebuild that finishes on its own is a grey note. When all is current it renders nothing; the last sync and its
 * time are on the connector card, and "Sync now" is in Records status.
 */
export function PermissionFreshness({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const { id, data } = usePermissionStatus(instance);
  const [showAll, setShowAll] = useState(false);

  // shortcut: a failed status read stays quiet, since it is nothing an admin can act on here; surface it if reads start failing for real
  if (!id || !data) return null;
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.access.${key}`, o);
  const { pending, warnings, state, lastPermissionSync } = data;
  const attention = data.attention.filter((code) => code !== REBUILDING);
  const rebuilding = attention.length < data.attention.length && !attention.includes('sweep_failing');
  const problems = attention.length + warnings.length;
  const pendingFine = !pending.unreadable && (state !== 'overflow' || rebuilding) && pending.roots === 0;
  // While a new sync runs the server's outcome is "running", so the notice goes away as soon as someone tries again.
  const refreshFailed = lastPermissionSync.outcome === 'failed';
  const calm = pendingFine && problems === 0 && !refreshFailed;
  if (calm && !rebuilding) return null;
  const shown = showAll ? warnings : warnings.slice(0, MAX_WARNINGS);

  return (
    <Callout.Root color={calm ? 'gray' : 'amber'} variant="surface" size="1" data-testid="permission-freshness" aria-label={k('refresh.label')} role="region">
      <Callout.Icon>
        <Icon name="lock_clock" color={calm ? 'var(--gray-11)' : 'var(--amber-11)'} />
      </Callout.Icon>
      <Flex direction="column" gap="3" style={{ minWidth: 0 }}>
        {refreshFailed && <Text size="2">{k('refresh.failed')}</Text>}
        {!pendingFine && (
          <Row label={k('pending.label')}>
            <Text size="2">
              {pending.unreadable ? k('pending.unknown')
                : state === 'overflow' ? k('pending.overflow')
                  : k('pending.some', { count: pending.roots })}
            </Text>
          </Row>
        )}
        {problems > 0 && (
          <Row label={k('attention.label', { count: problems })}>
            <Flex asChild direction="column" gap="2" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              <ul>
                {attention.map((code) => (
                  <li key={code}>
                    <Text size="2">{k(`attention.${ATTENTION_KEY[code] ?? 'other'}`)}</Text>
                  </li>
                ))}
                {shown.map((w, i) => (
                  <li key={`${w.code}-${i}`}>
                    <WarningText warning={w} />
                  </li>
                ))}
              </ul>
            </Flex>
            {warnings.length > MAX_WARNINGS && !showAll && (
              <Button size="1" variant="ghost" style={{ alignSelf: 'start', minHeight: 44 }} onClick={() => setShowAll(true)}>
                {k('attention.showAll', { count: warnings.length - MAX_WARNINGS })}
              </Button>
            )}
          </Row>
        )}
        {rebuilding && <Text size="2">{k('attention.rebuild')}</Text>}
      </Flex>
    </Callout.Root>
  );
}

/**
 * Admin-only "How search checks access" field for a connector's Settings tab. Hidden while it cannot change anything:
 * faster search is blocked on this deployment and the connector is not set to it.
 */
export function PermissionFilterSetting({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const uid = useId();
  const { id, data, mutate } = usePermissionStatus(instance);
  const [savingMode, setSavingMode] = useState(false);
  const [saveFailed, setSaveFailed] = useState(false);
  /** The server's reason and reference for a failed change; the call is quiet, so it is read only here. */
  const [saveDetail, setSaveDetail] = useState('');
  /** The blockers of a refused change (409), worded instead of the generic failure. */
  const [refused, setRefused] = useState<PermissionFilter['blockers'] | null>(null);
  /** The mode the last change stored: a switch to faster search waits for a background pass, any other mode applies at once. */
  const [saved, setSaved] = useState<PermissionFilterMode | null>(null);

  const filter = data?.filter;
  const blocked = (filter?.blockers.length ?? 0) > 0;
  if (!id || !filter || (blocked && filter.mode !== 'scopes')) return null;
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.access.${key}`, o);
  const filterLabelId = `${uid}-filter`;
  const filterHelpId = `${uid}-filter-help`;

  const chooseMode = async (mode: PermissionFilterMode) => {
    setSavingMode(true);
    setSaveFailed(false);
    setSaveDetail('');
    setRefused(null);
    setSaved(null);
    try {
      await ConnectorsApi.setPermissionFilter(id, mode);
      setSaved(mode);
      await mutate();
    } catch (e) {
      const body = ((e as ProcessedError)?.originalError as { response?: { data?: { blockers?: unknown } } } | undefined)?.response?.data;
      const blockers = (e as ProcessedError)?.statusCode === 409 && Array.isArray(body?.blockers) ? (body.blockers as PermissionFilter['blockers']) : null;
      setRefused(blockers && blockers.length ? blockers : null);
      setSaveDetail(blockers && blockers.length ? '' : serverReason(e));
      setSaveFailed(true);
      void mutate();      // the stored mode may differ from what the card showed
    } finally {
      setSavingMode(false);
    }
  };

  return (
    <Flex direction="column" gap="2" data-testid="permission-filter-setting">
      <Text size="2" weight="medium" id={filterLabelId} style={{ color: 'var(--gray-12)' }}>{k('filter.label')}</Text>
      <Select value={filter.mode} onValueChange={(v) => void chooseMode(v as PermissionFilterMode)} disabled={savingMode}>
        <SelectTrigger aria-labelledby={filterLabelId} aria-describedby={filterHelpId} aria-busy={savingMode} style={{ minHeight: 44, alignSelf: 'start' }} />
        <SelectContent>
          {FILTER_MODES.map((mode) => (
            <SelectItem key={mode} value={mode} disabled={mode === 'scopes' && blocked && filter.mode !== 'scopes'}>
              {k(`filter.mode.${mode}`)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <Flex direction="column" gap="1" id={filterHelpId}>
        <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>{k(`filter.effective.${filter.effective}`, { connector: instance.name })}</Text>
        {filter.blockers.map((code) => (
          <Text size="1" key={code} style={{ color: 'var(--gray-11)' }}>{k(`filter.blocker.${code}`)}</Text>
        ))}
        {filter.effective !== 'scopes' && (saved === 'scopes' || (!blocked && filter.mode === 'scopes')) && (
          <Text size="1" role={saved === 'scopes' ? 'status' : undefined} style={{ color: 'var(--gray-11)' }}>
            {k('filter.waiting', { connector: instance.name })}
          </Text>
        )}
        {saved && saved !== 'scopes' && <Text size="1" role="status" style={{ color: 'var(--gray-11)' }}>{k('filter.applies')}</Text>}
        {saveFailed && (
          <Flex direction="column" gap="1" role="alert">
            {refused
              ? refused.map((code) => <Text size="1" color="red" key={code}>{k(`filter.blocker.${code}`)}</Text>)
              : (
                <>
                  <Text size="1" color="red">{k('filter.saveError')}</Text>
                  {saveDetail && <Text size="1" color="red">{saveDetail}</Text>}
                </>
              )}
          </Flex>
        )}
      </Flex>
    </Flex>
  );
}
