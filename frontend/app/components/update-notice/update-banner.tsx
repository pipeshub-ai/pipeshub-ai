'use client';

import React, { useEffect, useRef, useState } from 'react';
import NextLink from 'next/link';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Box, Button, Callout, Code, Flex, IconButton, Link, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { apiClient } from '@/lib/api';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';

/** What GET /api/v1/health/updates answers (backend `UpdateStatus`, libs/utils/update-check.utils.ts). */
export interface UpdateStatus {
  enabled: boolean;
  current: string | null;
  latest: { version: string; name: string; url: string; publishedAt: string | null } | null;
  updateAvailable: boolean;
  checkedAt: string | null;
  upgradeTag: string | null;
  /** The host helper behind "Upgrade now" (backend libs/utils/update-helper.utils.ts). */
  oneClick?: {
    available: boolean;
    requested: boolean;
    report: { state: 'running' | 'succeeded' | 'failed' | 'refused'; version: string } | null;
  };
}

const DISMISSED_KEY = 'pipeshub.update.dismissedVersion';
const PLANS_PAGE = '/workspace/license/';

export const upgradeCommand = (version: string): string => `./install.sh --upgrade --version ${version}`;

// A failure rejects, so SWR keeps the last answer (or shows nothing if there is none).
const fetchStatus = async (): Promise<UpdateStatus> =>
  (await apiClient.get<UpdateStatus>('/api/v1/health/updates', { suppressErrorToast: true })).data;

// While an upgrade is requested or running, ask every 10 s: the page follows it through the restart.
const busy = (d?: UpdateStatus): boolean => d?.oneClick?.requested === true || d?.oneClick?.report?.state === 'running';

const readDismissed = (): string | null => {
  try {
    return window.localStorage.getItem(DISMISSED_KEY);
  } catch {
    return null;
  }
};

/**
 * A newer release, for admins: what's new, the command that upgrades a Docker Compose install, the plans, and
 * "Upgrade now" where the host helper is set up.
 */
export function UpdateBanner() {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const busyRef = useRef(false);
  const { data, mutate } = useSWR(isAdmin ? [SWR_NS.updateStatus] : null, fetchStatus, {
    ...SWR_POLICY.list30s,
    refreshInterval: (d?: UpdateStatus) => (busy(d) ? 10_000 : 0),
    // Below the 10 s poll: list30s's 30 s would answer two polls in three from the last response.
    dedupingInterval: 5_000,
    // SWR stops interval refreshes after an error, and the restart mid-upgrade fails a request or two: keep
    // asking every 10 s while an upgrade is under way, and not otherwise.
    shouldRetryOnError: true,
    onErrorRetry: (_error, _key, _config, revalidate, { retryCount }) => {
      if (busyRef.current) setTimeout(() => void revalidate({ retryCount }), 10_000);
    },
  });
  useEffect(() => {
    busyRef.current = busy(data);
  }, [data]);
  const [dismissed, setDismissed] = useState(readDismissed);
  const [showSteps, setShowSteps] = useState(false);
  const [copiedCommand, setCopiedCommand] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [requestFailed, setRequestFailed] = useState(false);
  // From the click until the status refresh: the cached status still reads idle, so no second request meanwhile.
  const [submitting, setSubmitting] = useState(false);

  const remember = (version: string) => {
    try {
      window.localStorage.setItem(DISMISSED_KEY, version);
    } catch {
      // Not remembered: it shows again on the next page load.
    }
    setDismissed(version);
  };

  // Once the new release runs, nothing is on offer, but the helper can still be finishing (running) or have found
  // the new release unhealthy (failed): say so.
  const last = data?.oneClick?.report;
  const finishing =
    !data?.updateAvailable && last && (last.state === 'running' || last.state === 'failed') && last.version === data?.current
      ? last
      : null;
  if (isAdmin && finishing && dismissed !== finishing.version) {
    return (
      <Callout.Root color="blue" size="1" role="status" data-testid="update-banner" style={{ borderRadius: 0, flexShrink: 0 }}>
        <Callout.Icon>
          <MaterialIcon name="system_update_alt" size={16} />
        </Callout.Icon>
        <Flex align="start" justify="between" gap="2" style={{ width: '100%' }}>
          <Text size="2">
            {t(finishing.state === 'running' ? 'updateNotice.upgrading' : 'updateNotice.upgradeFailed', {
              latest: finishing.version,
            })}
          </Text>
          <IconButton
            size="1"
            variant="ghost"
            color="gray"
            className="touch-hit"
            onClick={() => remember(finishing.version)}
            aria-label={t('updateNotice.dismiss')}
          >
            <MaterialIcon name="close" size={16} />
          </IconButton>
        </Flex>
      </Callout.Root>
    );
  }

  const latest = data?.updateAvailable ? data.latest : null;
  if (!isAdmin || !latest || dismissed === latest.version) return null;
  const command = upgradeCommand(data?.upgradeTag ?? latest.version);

  const dismiss = () => remember(latest.version);

  const upgrade = async () => {
    setConfirming(false);
    setRequestFailed(false);
    setSubmitting(true);
    let accepted = false;
    try {
      await apiClient.post('/api/v1/health/updates/upgrade', { version: latest.version }, { suppressErrorToast: true });
      accepted = true;
    } catch {
      setRequestFailed(true);
    }
    try {
      // Accepted: mark it requested in the cache before asking again, so a status read that fails (the restart can
      // begin within seconds) leaves the banner following the upgrade, and retrying, rather than offering it again.
      if (accepted) await mutate((d) => (d?.oneClick ? { ...d, oneClick: { ...d.oneClick, requested: true } } : d));
      else await mutate();
    } finally {
      setSubmitting(false);
    }
  };

  const oneClick = data?.oneClick;
  // A finished report counts only for the release on offer; a running one is shown whatever newer release appeared.
  const report = oneClick?.report?.version === latest.version ? oneClick.report : null;
  let progress: string | null = null;
  if (oneClick?.requested) progress = t('updateNotice.requested', { latest: latest.version });
  else if (oneClick?.report?.state === 'running')
    progress = t('updateNotice.upgrading', { latest: oneClick.report.version || latest.version });
  else if (report?.state === 'failed') progress = t('updateNotice.upgradeFailed', { latest: latest.version });
  else if (report?.state === 'refused') progress = t('updateNotice.upgradeRefused', { latest: latest.version });

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopiedCommand(command);
    } catch {
      // The command stays on screen to copy by hand.
    }
  };

  return (
    <Callout.Root color="blue" size="1" role="status" data-testid="update-banner" style={{ borderRadius: 0, flexShrink: 0 }}>
      <Callout.Icon>
        <MaterialIcon name="system_update_alt" size={16} />
      </Callout.Icon>
      <Flex align="start" justify="between" gap="2" style={{ width: '100%' }}>
        <Box style={{ minWidth: 0 }}>
          <Text size="2" as="div">
            {t('updateNotice.available', { latest: latest.version, current: data?.current ?? '' })}{' '}
            <Link href={latest.url} target="_blank" rel="noopener noreferrer" size="2" weight="medium">
              {t('updateNotice.whatsNew')}
            </Link>
            {' · '}
            <Link asChild size="2" weight="medium">
              <button type="button" onClick={() => setShowSteps((v) => !v)} aria-expanded={showSteps}>
                {showSteps ? t('updateNotice.hideSteps') : t('updateNotice.howToUpgrade')}
              </button>
            </Link>
            {' · '}
            <Link asChild size="2" weight="medium">
              <NextLink href={PLANS_PAGE}>{t('updateNotice.comparePlans')}</NextLink>
            </Link>
          </Text>
          {oneClick?.available && (
            <Flex align="center" gap="2" mt="2" wrap="wrap" data-testid="update-one-click">
              {progress !== null && <Text size="2">{progress}</Text>}
              {requestFailed && <Text size="2">{t('updateNotice.requestFailed')}</Text>}
              {!busy(data) && !submitting && !confirming && (
                <Button size="1" className="touch-hit" onClick={() => setConfirming(true)}>
                  {t('updateNotice.upgradeNow')}
                </Button>
              )}
              {!busy(data) && confirming && (
                <>
                  <Text size="2">{t('updateNotice.confirmUpgrade')}</Text>
                  <Button size="1" className="touch-hit" onClick={upgrade}>
                    {t('updateNotice.confirm', { latest: latest.version })}
                  </Button>
                  <Button size="1" variant="soft" color="gray" className="touch-hit" onClick={() => setConfirming(false)}>
                    {t('updateNotice.cancel')}
                  </Button>
                </>
              )}
            </Flex>
          )}
          {showSteps && (
            <Box mt="2">
              <Text size="2" as="div">{t('updateNotice.composeSteps')}</Text>
              <Flex align="center" gap="2" mt="1" wrap="wrap">
                <Code size="2" variant="ghost" data-testid="update-command">{command}</Code>
                <Button size="1" variant="soft" className="touch-hit" onClick={copy}>
                  {copiedCommand === command ? t('updateNotice.copied') : t('updateNotice.copy')}
                </Button>
              </Flex>
              <Text size="1" as="div" mt="1" style={{ color: 'var(--slate-11)' }}>
                {t('updateNotice.otherInstalls')}
              </Text>
            </Box>
          )}
        </Box>
        <IconButton size="1" variant="ghost" color="gray" className="touch-hit" onClick={dismiss} aria-label={t('updateNotice.dismiss')}>
          <MaterialIcon name="close" size={16} />
        </IconButton>
      </Flex>
    </Callout.Root>
  );
}
