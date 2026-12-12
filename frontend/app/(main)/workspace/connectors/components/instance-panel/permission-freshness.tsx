'use client';

import { useId, useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Heading, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/app/components/ui/Select';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { ConnectorsApi } from '../../api';
import type { ProcessedError } from '@/lib/api/api-error';
import { serverReason } from '../../utils/failure-messages';
import type { ConnectorInstance, PermissionFilter, PermissionFilterMode, PermissionStatus } from '../../types';

const MAX_WARNINGS = 5;
const REFRESH_MS = 30_000;
const FILTER_MODES: PermissionFilterMode[] = ['inherit', 'legacy', 'scopes'];

/** The server sends codes; each is worded by one of these keys under `attention.`, and anything else by `other`. */
const ATTENTION_KEY: Record<string, string> = {
  pending_unreadable: 'unreadable',
  needs_full_pass: 'rebuild',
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

/** Whole minutes as the largest clean unit, so the sentence reads "within 6 hours", not "360 minutes". */
function useSpan() {
  const { t } = useTranslation();
  return (minutes: number) => {
    if (minutes >= 1440 && minutes % 1440 === 0) return t('workspace.connectors.access.span.days', { count: minutes / 1440 });
    if (minutes >= 60 && minutes % 60 === 0) return t('workspace.connectors.access.span.hours', { count: minutes / 60 });
    return t('workspace.connectors.access.span.minutes', { count: Math.max(1, Math.round(minutes)) });
  };
}

/** A team connector's permission status, for an admin only; one request shared by everything that reads it. */
export function usePermissionStatus(instance: ConnectorInstance) {
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const id = isAdmin && instance.scope === 'team' ? instance._key : undefined;
  const swr = useSWR<PermissionStatus>(
    id ? ['connector-permission-status', id] : null,
    () => ConnectorsApi.getPermissionStatus(id as string),
    { refreshInterval: REFRESH_MS }
  );
  return { id, ...swr };
}

/** How many permission problems a status carries: what the list below shows. */
export function permissionProblemCount(data: PermissionStatus | undefined): number {
  return data ? data.attention.length + data.warnings.length : 0;
}

/** The permission problems that need a person, worded for the reader. */
export function PermissionProblemList({ data }: { data: PermissionStatus }) {
  const { t } = useTranslation();
  const [showAll, setShowAll] = useState(false);
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.access.${key}`, o);
  const { attention, warnings } = data;
  const shown = showAll ? warnings : warnings.slice(0, MAX_WARNINGS);
  return (
    <>
      <Flex asChild direction="column" gap="2" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
        <ul>
          {attention.map((code) => (
            <li key={code}>
              <Flex gap="2" align="start">
                <Icon name="warning" color="var(--amber-11)" />
                <Text size="2">{k(`attention.${ATTENTION_KEY[code] ?? 'other'}`)}</Text>
              </Flex>
            </li>
          ))}
          {shown.map((w, i) => (
            <li key={`${w.code}-${i}`}>
              <Flex gap="2" align="start">
                <Icon name="warning" color="var(--amber-11)" />
                <Text size="2">
                  {w.container && w.items ? k('attention.warning', { items: w.items, container: w.container }) : k('attention.warningNoContainer')}
                  {w.fix?.permission && w.fix?.vendor && ` ${k('attention.fix', { permission: w.fix.permission, vendor: w.fix.vendor })}`}
                </Text>
              </Flex>
            </li>
          ))}
        </ul>
      </Flex>
      {warnings.length > MAX_WARNINGS && !showAll && (
        <Button size="1" variant="ghost" style={{ alignSelf: 'start', minHeight: 44 }} onClick={() => setShowAll(true)}>
          {k('attention.showAll', { count: warnings.length - MAX_WARNINGS })}
        </Button>
      )}
    </>
  );
}

/** Admin-only card on a connector's Overview: how fast permission changes reach PipesHub, and what is waiting or needs a person. */
export function PermissionFreshness({
  instance,
  onSyncNow,
  syncBusy = false,
  showProblems = true,
}: {
  instance: ConnectorInstance;
  onSyncNow?: () => void;
  syncBusy?: boolean;
  /** False where the overview lists the problems with everything else that needs attention. */
  showProblems?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const span = useSpan();
  const uid = useId();
  const { id, data, error, isLoading, mutate } = usePermissionStatus(instance);
  const [savingMode, setSavingMode] = useState(false);
  const [saveFailed, setSaveFailed] = useState(false);
  /** The server's reason and reference for a failed change; the call is quiet, so it is read only here. */
  const [saveDetail, setSaveDetail] = useState('');
  /** The blockers of a refused change (409), worded instead of the generic failure. */
  const [refused, setRefused] = useState<PermissionFilter['blockers'] | null>(null);
  const [saved, setSaved] = useState(false);

  if (!id) return null;
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.access.${key}`, o);
  const when = (iso: string) =>
    new Intl.DateTimeFormat(i18n.language, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(iso));
  const headingId = `${uid}-h`;
  const filterLabelId = `${uid}-filter`;
  const filterHelpId = `${uid}-filter-help`;

  const chooseMode = async (mode: PermissionFilterMode) => {
    setSavingMode(true);
    setSaveFailed(false);
    setSaveDetail('');
    setRefused(null);
    setSaved(false);
    try {
      await ConnectorsApi.setPermissionFilter(id as string, mode);
      setSaved(true);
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

  const body = () => {
    if (isLoading) {
      return <Text size="2" role="status" style={{ color: 'var(--gray-11)' }}>{k('loading')}</Text>;
    }
    if (error || !data) {
      // The read is quiet, so the reason the server gave is shown with the card's own sentence.
      const detail = error ? serverReason(error) : '';
      return (
        <Flex align="center" gap="3" wrap="wrap" role="alert">
          <Flex direction="column" gap="1">
            <Text size="2" color="red">{k('loadError')}</Text>
            {detail && <Text size="2" color="red">{detail}</Text>}
          </Flex>
          <Button size="2" variant="soft" style={{ minHeight: 44 }} onClick={() => void mutate()}>
            {k('retry')}
          </Button>
        </Flex>
      );
    }
    const { lastPermissionSync: last, pending, state } = data;
    const refresh =
      state === 'running' ? 'running'
        : state === 'never' ? 'never'
          : last.outcome === 'failed' ? 'failed'
            : last.outcome === 'stopped' || last.outcome === 'skipped' ? 'incomplete'
              : 'succeeded';
    const filter = data.filter;
    const blocked = (filter?.blockers.length ?? 0) > 0;
    const problems = permissionProblemCount(data);

    return (
      <Flex direction="column" gap="4">
        <Flex align="center" justify="between" gap="3" wrap="wrap">
          <Text size="2">
            {data.reachWithinMinutes
              ? k('reach', { connector: instance.name, interval: span(data.reachWithinMinutes) })
              : k('reachUnknown', { connector: instance.name })}
          </Text>
          {onSyncNow && (
            <Button size="1" variant="soft" className="touch-hit" style={{ cursor: syncBusy ? 'default' : 'pointer' }} onClick={onSyncNow} disabled={syncBusy} aria-busy={syncBusy}>
              {k('syncNow')}
            </Button>
          )}
        </Flex>

        <Row label={k('refresh.label')}>
          <Flex gap="2" align="start">
            {(refresh === 'failed' || refresh === 'incomplete') && <Icon name="error" color="var(--red-11)" />}
            <Text size="2" color={refresh === 'failed' ? 'red' : undefined}>
              {k(`refresh.${refresh}`, { when: last.finishedAt ? when(last.finishedAt) : '' })}
            </Text>
          </Flex>
        </Row>

        <Row label={k('pending.label')}>
          {pending.unreadable ? (
            <Text size="2">{k('pending.unknown')}</Text>
          ) : state === 'overflow' ? (
            <Text size="2">{k('pending.overflow')}</Text>
          ) : pending.roots === 0 ? (
            <Text size="2">{k('pending.none')}</Text>
          ) : (
            <Text size="2">{k('pending.some', { count: pending.roots })}</Text>
          )}
        </Row>

        {filter && (
          <Flex direction="column" gap="1">
            <Text size="1" weight="medium" id={filterLabelId} style={{ color: 'var(--gray-11)' }}>{k('filter.label')}</Text>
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
              <Text size="2">{k(`filter.effective.${filter.effective}`, { connector: instance.name })}</Text>
              {filter.blockers.map((code) => (
                <Text size="2" key={code} style={{ color: 'var(--gray-11)' }}>{k(`filter.blocker.${code}`)}</Text>
              ))}
              {!blocked && filter.mode === 'scopes' && filter.effective === 'legacy' && (
                <Text size="2" style={{ color: 'var(--gray-11)' }}>{k('filter.waiting', { connector: instance.name })}</Text>
              )}
              {saved && <Text size="2" role="status" style={{ color: 'var(--gray-11)' }}>{k('filter.applies')}</Text>}
              {saveFailed && (
                <Flex direction="column" gap="1" role="alert">
                  {refused
                    ? refused.map((code) => <Text size="2" color="red" key={code}>{k(`filter.blocker.${code}`)}</Text>)
                    : (
                      <>
                        <Text size="2" color="red">{k('filter.saveError')}</Text>
                        {saveDetail && <Text size="2" color="red">{saveDetail}</Text>}
                      </>
                    )}
                </Flex>
              )}
            </Flex>
          </Flex>
        )}

        {showProblems && (
          <Row label={k('attention.label', { count: problems })}>
            {problems === 0 ? <Text size="2">{k('attention.none')}</Text> : <PermissionProblemList data={data} />}
          </Row>
        )}
      </Flex>
    );
  };

  return (
    <Box asChild>
      <section aria-labelledby={headingId} data-testid="permission-freshness">
        <Flex direction="column" gap="3">
          <Heading as="h3" id={headingId} size="3">{k('title')}</Heading>
          {body()}
        </Flex>
      </section>
    </Box>
  );
}
