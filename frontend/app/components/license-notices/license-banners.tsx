'use client';

import React, { useState } from 'react';
import NextLink from 'next/link';
import { useTranslation } from 'react-i18next';
import { Box, Callout, Flex, IconButton, Link, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { daysUntil, formatDay, reminderStep, useLicenseNotice, type ConnectorNotice } from './use-license-notice';

const LICENSE_PAGE = '/workspace/license/';
const DISMISSED_KEY = 'pipeshub.license.graceReminderDismissed';
/** Holds the seat count the "all seats in use" banner was dismissed at: it comes back when the seats change. */
const SEATS_FULL_DISMISSED_KEY = 'pipeshub.license.seatsFullDismissed';
/** Holds the end of the key whose "your license ended" banner was dismissed: another key's end shows it again. */
const ENDED_DISMISSED_KEY = 'pipeshub.license.endedDismissed';

const readDismissed = (key: string): string | null => {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
};

function Banner({
  color,
  icon,
  children,
  onDismiss,
}: {
  color: 'amber' | 'red' | 'blue' | 'gray';
  icon: string;
  children: React.ReactNode;
  onDismiss?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Callout.Root color={color} size="1" role="status" style={{ borderRadius: 0 }}>
      <Callout.Icon>
        <MaterialIcon name={icon} size={16} />
      </Callout.Icon>
      <Flex align="start" justify="between" gap="2" style={{ width: '100%' }}>
        <Box style={{ minWidth: 0 }}>{children}</Box>
        {onDismiss && (
          <IconButton size="1" variant="ghost" color="gray" onClick={onDismiss} aria-label={t('licenseNotices.dismiss')}>
            <MaterialIcon name="close" size={16} />
          </IconButton>
        )}
      </Flex>
    </Callout.Root>
  );
}

const LicensePageLink = ({ children }: { children: React.ReactNode }) => (
  <Link asChild size="2" weight="medium">
    <NextLink href={LICENSE_PAGE}>{children}</NextLink>
  </Link>
);

function syncWord(t: (key: string) => string, status: string | null): string {
  if (status === 'QUEUED') return t('licenseNotices.restoring.queued');
  if (status === 'SYNCING' || status === 'FULL_SYNCING') return t('licenseNotices.restoring.syncing');
  return t('licenseNotices.restoring.waiting');
}

/**
 * The license notices above every page, each only when it applies: a development key (everyone),
 * the upgrade grace countdown, limited connectors or else a license that has ended, and all seats in use or users over
 * them (admins), and restoring access (admins, and members whose results are short of a connector someone else created).
 */
export function LicenseBanners() {
  const { t, i18n } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const notice = useLicenseNotice();
  const [dismissed, setDismissed] = useState(() => readDismissed(DISMISSED_KEY));
  const [fullDismissed, setFullDismissed] = useState(() => readDismissed(SEATS_FULL_DISMISSED_KEY));
  const [endedDismissed, setEndedDismissed] = useState(() => readDismissed(ENDED_DISMISSED_KEY));
  if (!notice) return null;

  // The upgrade grace's end, or else the end of the key in force when permission sync stops with it.
  const ending = notice.upgradeGrace ? null : notice.syncEnding;
  const graceEnd = notice.upgradeGrace?.endsAt ?? ending?.endsAt;
  const graceKey = notice.upgradeGrace?.key ?? 'missing';
  const keyDate = notice.upgradeGrace?.keyDate ?? '';
  const day = (iso: string) => formatDay(iso, i18n.language);
  const daysLeft = graceEnd ? daysUntil(graceEnd) : 0;
  const reminder = graceEnd ? `${graceEnd}|${reminderStep(daysLeft)}` : null;
  const showGrace = isAdmin && reminder !== null && dismissed !== reminder;
  const { limited, restoring, items } = notice.connectors;
  const restoringItems: ConnectorNotice[] = (items ?? []).filter((c) => c.state === 'restoring');

  const remember = (key: string, value: string) => {
    try {
      window.localStorage.setItem(key, value);
    } catch {
      // Not remembered: it shows again on the next page load.
    }
  };
  const dismissGrace = () => {
    if (reminder) remember(DISMISSED_KEY, reminder);
    setDismissed(reminder);
  };

  const banners: React.ReactNode[] = [];
  if (notice.notForProduction) {
    banners.push(
      <Banner key="dev" color="amber" icon="construction">
        <Text size="2">{t('licenseNotices.developmentKey')}</Text>
      </Banner>,
    );
  }
  if (showGrace) {
    banners.push(
      <Banner key="grace" color={daysLeft <= 3 ? 'red' : 'amber'} icon="schedule" onDismiss={dismissGrace}>
        <Text size="2">
          {ending ? (
            <>
              {t(ending.keyEnded ? 'licenseNotices.syncEndingKeyEnded' : 'licenseNotices.syncEndingKeyEnds', {
                ended: day(ending.keyDate),
                date: day(graceEnd),
              })}{' '}
              <LicensePageLink>{t('licenseNotices.openLicensePage')}</LicensePageLink>
            </>
          ) : graceKey === 'startsLater' ? (
            t(notice.upgradeGrace?.keyIncludesSync ? 'licenseNotices.graceKeyStartsLater' : 'licenseNotices.graceKeyWithoutSync', {
              start: day(keyDate),
              date: day(graceEnd),
            })
          ) : graceKey === 'ended' ? (
            <>
              {t('licenseNotices.graceKeyEnded', { ended: day(keyDate), date: day(graceEnd) })}{' '}
              <LicensePageLink>{t('licenseNotices.openLicensePage')}</LicensePageLink>
            </>
          ) : (
            <>
              {t('licenseNotices.grace', { count: daysLeft, date: day(graceEnd) })}{' '}
              <LicensePageLink>{t('licenseNotices.installKey')}</LicensePageLink>
            </>
          )}
        </Text>
      </Banner>,
    );
  }
  if (isAdmin && limited > 0) {
    banners.push(
      <Banner key="limited" color="red" icon="lock">
        <Text size="2">
          {t('licenseNotices.limited', { count: limited })}{' '}
          <LicensePageLink>{t('licenseNotices.installKey')}</LicensePageLink>
        </Text>
      </Banner>,
    );
  }
  const ended = notice.ended?.keyDate;
  // The banner for limited connectors already says that no key allows them.
  if (isAdmin && ended && limited === 0 && endedDismissed !== ended) {
    const dismissEnded = () => {
      remember(ENDED_DISMISSED_KEY, ended);
      setEndedDismissed(ended);
    };
    banners.push(
      <Banner key="ended" color="red" icon="lock" onDismiss={dismissEnded}>
        <Text size="2">
          {t('licenseNotices.ended', { date: day(ended) })}{' '}
          <LicensePageLink>{t('licenseNotices.openLicensePage')}</LicensePageLink>
        </Text>
      </Banner>,
    );
  }
  const seats = notice.seatLimit;
  if (isAdmin && seats && seats.over > 0) {
    banners.push(
      <Banner key="seats" color={seats.refusing ? 'red' : 'amber'} icon="group">
        <Text size="2">
          {seats.refusing
            ? t('licenseNotices.seatsRefusing')
            : t('licenseNotices.seatsOver', { used: seats.used, seats: seats.seats, date: day(seats.refuseFrom ?? '') })}{' '}
          <LicensePageLink>{t('licenseNotices.openLicensePage')}</LicensePageLink>
        </Text>
      </Banner>,
    );
  }
  if (isAdmin && seats && seats.used === seats.seats && fullDismissed !== String(seats.seats)) {
    const dismissFull = () => {
      remember(SEATS_FULL_DISMISSED_KEY, String(seats.seats));
      setFullDismissed(String(seats.seats));
    };
    banners.push(
      <Banner key="seatsFull" color="amber" icon="group" onDismiss={dismissFull}>
        <Text size="2">
          {t('licenseNotices.seatsFull', { seats: seats.seats })}{' '}
          <LicensePageLink>{t('licenseNotices.openLicensePage')}</LicensePageLink>
        </Text>
      </Banner>,
    );
  }
  if (restoring > 0) {
    banners.push(
      <Banner key="restoring" color="blue" icon="sync">
        <Text size="2" as="div">
          {isAdmin ? t('licenseNotices.restoring.admin', { count: restoring }) : t('licenseNotices.restoring.member')}
        </Text>
        {isAdmin && restoringItems.length > 0 && (
          <Text size="1" as="div" style={{ color: 'var(--slate-11)', marginTop: 2 }}>
            {restoringItems.map((c) => `${c.name}: ${syncWord(t, c.status)}`).join(' · ')}
          </Text>
        )}
      </Banner>,
    );
  }
  if (!banners.length) return null;
  return (
    <Flex direction="column" data-testid="license-banners" style={{ flexShrink: 0 }}>
      {banners}
    </Flex>
  );
}
