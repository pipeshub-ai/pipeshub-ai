'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Badge, Box, Button, Callout, Flex, Heading, Link, Text, TextArea } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useToastStore } from '@/lib/store/toast-store';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { LicenseApi, licenseErrorReason } from './api';
import type { InstallResult, LicenseStatusView, LicenseView, UnpaidSeats } from './types';
import { BuyFlow, CheckoutReturn, DevelopmentFlow, SubscriptionPanel, TrialFlow, type RefusedSeats, type SubscriptionState } from './procurement-flows';
import { installErrorMessage, SALES_EMAIL, STATUS_COLOR, statusLabel, typeLabel, upgradeGraceEnd } from './license-text';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';

/** Where an admin asks for more time on a key: sales can issue one for any term. */

function Detail({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Flex justify="between" gap="3" wrap="wrap">
      <Text size="2" style={{ color: 'var(--slate-11)' }}>{label}</Text>
      <Text as="div" size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>{children}</Text>
    </Flex>
  );
}

/** The key in force (or the one that ended last), or with `pending` a key dated ahead that has not started yet. */
function LicenseDetails({ view, license, pending = false }: { view: LicenseStatusView; license: LicenseView; pending?: boolean }) {
  const { t, i18n } = useTranslation();
  const date = (iso: string) => new Date(iso).toLocaleDateString(i18n.language, { dateStyle: 'medium' });
  return (
    <>
      {pending && (
        <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('workspace.license.startsOn', { date: date(license.startDate) })}
        </Text>
      )}
      <Detail label={t('workspace.license.fields.type')}>
        <Flex gap="2" align="center" wrap="wrap" justify="end">
          {typeLabel(t, license.type)}
          {license.notForProduction && (
            <Badge color="amber" variant="soft">{t('workspace.license.notForProduction')}</Badge>
          )}
        </Flex>
      </Detail>
      <Detail label={t('workspace.license.fields.licensee')}>{license.licensee}</Detail>
      <Detail label={t('workspace.license.fields.seats')}>
        {license.seats === 'unlimited'
          ? t('workspace.license.unlimitedSeats')
          : !pending && view.seatLimit
            ? t('workspace.license.seatsInUse', { used: view.seatLimit.used, seats: license.seats })
            : license.seats}
      </Detail>
      <Detail label={t('workspace.license.fields.endDate')}>{date(license.endDate)}</Detail>
      {(view.status === 'grace' || view.status === 'expiring') && (
        <Detail label={t('workspace.license.fields.graceEndsAt')}>{date(license.graceEndsAt)}</Detail>
      )}
      {!pending && view.upcoming && (
        <Detail label={t('workspace.license.fields.upcoming')}>{date(view.upcoming.startDate)}</Detail>
      )}
    </>
  );
}

export default function LicensePage() {
  const { t, i18n } = useTranslation();
  const router = useRouter();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const fileInput = useRef<HTMLInputElement>(null);

  const [view, setView] = useState<LicenseStatusView | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [keyText, setKeyText] = useState('');
  const [installing, setInstalling] = useState(false);
  const [installError, setInstallError] = useState<string | null>(null);
  // Set by the subscription panel: what it read of the subscription, and the key that was shown then.
  const [subscriptionRead, setSubscriptionRead] = useState<{ licenseId?: string; state: SubscriptionState } | null>(null);
  // A seat change refused as the count paid for had changed, for the subscription panel the newer key opens anew.
  const [refusedSeats, setRefusedSeats] = useState<RefusedSeats>();
  // More seats not paid for yet, kept for that panel too: an older billing service does not name them when read.
  const [unpaidSeats, setUnpaidSeats] = useState<UnpaidSeats | null>(null);
  // Bumped by every edit and file pick, so a file read that finishes late never replaces newer input.
  const inputGeneration = useRef(0);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) router.replace('/workspace/general');
  }, [isProfileInitialized, isAdmin, router]);

  // Bumped by every status read and install, so only the newest answer is shown.
  const shown = useRef(0);
  // Installs answered on this page: two can answer out of order.
  const installs = useRef(0);
  const load = useCallback(async () => {
    const asked = ++shown.current;
    try {
      const status = await LicenseApi.getStatus();
      if (asked !== shown.current) return;
      setView(status);
      setLoadFailed(false);
    } catch {
      if (asked === shown.current) setLoadFailed(true);
    }
  }, []);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === true) void load();
  }, [isProfileInitialized, isAdmin, load]);

  // The banners, connector notices and the plan named in the sidebar and General settings change with the key.
  const keyChanged = () => {
    revalidateSwrNamespace(SWR_NS.licenseNotice);
    revalidateSwrNamespace(SWR_NS.licenseStatus);
  };

  const installed = (result: InstallResult, title: string) => {
    shown.current += 1;
    setView(result.status);
    setRefusedSeats(undefined);
    // A key is in: a first load that failed no longer applies.
    setLoadFailed(false);
    // From the second install on, an earlier one may have answered last: ask the server what is in force now.
    if (++installs.current > 1) void load();
    keyChanged();
    addToast({ variant: 'success', title });
  };

  // Reading the subscription installed a newer key (a renewal or a seat change made elsewhere).
  const renewed = (refused?: RefusedSeats) => {
    setRefusedSeats(refused);
    void load();
    keyChanged();
  };

  const install = async () => {
    setInstallError(null);
    let parsed: unknown;
    try {
      parsed = JSON.parse(keyText);
    } catch {
      setInstallError(t('workspace.license.errors.malformed'));
      return;
    }
    setInstalling(true);
    try {
      const result = await LicenseApi.install(parsed);
      setKeyText('');
      installed(
        result,
        result.alreadyInstalled ? t('workspace.license.toasts.alreadyInstalled') : t('workspace.license.toasts.installed'),
      );
    } catch (error) {
      const reason = licenseErrorReason(error);
      setInstallError(installErrorMessage(t, reason, (error as { message?: string })?.message ?? ''));
      // Its message asks for the installation ID, which the refusal may just have given this install.
      if (reason === 'LICENSE_WRONG_INSTALL') void load();
    } finally {
      setInstalling(false);
    }
  };

  const readFile = async (file: File | undefined) => {
    if (!file) return;
    const generation = ++inputGeneration.current;
    try {
      const text = await file.text();
      if (generation !== inputGeneration.current) return;
      setKeyText(text);
      setInstallError(null);
    } catch {
      // The field keeps what it holds, so the admin can retry or paste the key.
      if (generation === inputGeneration.current) setInstallError(t('workspace.license.errors.fileRead'));
    }
  };

  if (!isProfileInitialized || isAdmin !== true) return null;

  if (!view && !loadFailed) {
    return (
      <Box style={{ height: '100%', overflowY: 'auto' }}>
        <SettingsPageContainer maxWidth={760}>
          {/* aria-busy with a plain label, not role="status": the checkout notice below is the page's status. */}
          <Flex direction="column" gap="5" aria-busy="true" style={{ position: 'relative' }}>
            <SrLabel />
            <Box>
              <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t('workspace.license.title')}
              </Heading>
              <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
                {t('workspace.license.subtitle')}
              </Text>
            </Box>
            <ShimmerBar width="100%" height={160} radius="var(--radius-2)" />
            <ShimmerBar width="100%" height={120} radius="var(--radius-2)" delay={100} />
          </Flex>
        </SettingsPageContainer>
      </Box>
    );
  }

  const date = (iso: string) => new Date(iso).toLocaleDateString(i18n.language, { dateStyle: 'medium' });
  const graceEnd = view && upgradeGraceEnd(view);
  const syncOff = view?.permissionSync?.allowed === false;
  const inForce = !!view && (view.status === 'active' || view.status === 'expiring' || view.status === 'grace');
  // No key in force and none waiting to start: none installed, or the last one ended.
  const noKey = !!view && !inForce && !view.upcoming;
  // A trial is for an install that has never had a key: none valid, none ignored.
  const neverHadKey = !!view && view.status === 'none' && !view.license && !view.upcoming && view.ignored === 0;
  const keyLacksSync = inForce && !view.license?.features.includes('permissionSync');
  // A purchased key, in force or lapsed: its subscription can still be read, changed or settled.
  const purchased = view?.license?.type === 'pro';
  const subscriptionState =
    subscriptionRead?.licenseId === view?.license?.licenseId ? subscriptionRead?.state : undefined;
  // A bought key runs out with the period paid for, and the next one follows by itself: "Ending soon" is only for one
  // that will not. Not while its subscription is still being read either.
  const status =
    view?.status === 'expiring' && purchased && (!subscriptionState || subscriptionState === 'renewing')
      ? 'active'
      : view?.status;
  // A development key is one-time, and never for an install that has paid (a production install): billing refuses both.
  const noDevelopmentKey = !!view?.hadDevelopmentKey || !!view?.hadPurchasedKey;

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer maxWidth={760}>
        <Flex direction="column" gap="5">
          <Box>
            <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.license.title')}
            </Heading>
            <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
              {t('workspace.license.subtitle')}
            </Text>
          </Box>

          {loadFailed && (
            <Callout.Root color="red">
              <Callout.Text>
                <Flex as="span" align="center" justify="between" gap="3" wrap="wrap">
                  {t('workspace.license.loadFailed')}
                  <Button size="1" variant="soft" color="gray" onClick={() => void load()}>
                    {t('action.tryAgain')}
                  </Button>
                </Flex>
              </Callout.Text>
            </Callout.Root>
          )}

          {graceEnd && (
            <Callout.Root color="amber">
              <Callout.Icon><MaterialIcon name="schedule" size={16} /></Callout.Icon>
              <Callout.Text>{t('workspace.license.upgradeGrace', { date: date(graceEnd) })}</Callout.Text>
            </Callout.Root>
          )}

          {syncOff && (noKey || keyLacksSync) && (
            <Callout.Root color="red">
              <Callout.Icon><MaterialIcon name="lock" size={16} /></Callout.Icon>
              <Callout.Text>
                {noKey ? t('workspace.license.permissionSyncOff') : t('workspace.license.keyLacksPermissionSync')}
              </Callout.Text>
            </Callout.Root>
          )}

          <CheckoutReturn onInstalled={installed} />

          {view && status && (
            <SettingsSection
              title={t('workspace.license.statusTitle')}
              rightAction={
                // The key itself is still active, but over its seats for too long nothing it pays for works.
                view.seatLimit?.refusing ? (
                  <Badge color="red" variant="soft">{t('workspace.license.status.overSeats')}</Badge>
                ) : (
                  <Badge color={STATUS_COLOR[status] ?? 'gray'} variant="soft">
                    {statusLabel(t, status)}
                  </Badge>
                )
              }
            >
              {view.license ? (
                <LicenseDetails view={{ ...view, status }} license={view.license} />
              ) : (
                view.upcoming && <LicenseDetails view={view} license={view.upcoming} pending />
              )}
              {view.permissionSync && (
                <Detail label={t('workspace.license.fields.permissionSync')}>
                  {syncOff ? t('workspace.license.off') : t('workspace.license.on')}
                </Detail>
              )}
              {view.installId && (
                <Detail label={t('workspace.license.fields.installId')}>
                  <Text size="1" style={{ fontFamily: 'monospace', wordBreak: 'break-all' }}>{view.installId}</Text>
                </Detail>
              )}
              {(status === 'expiring' || status === 'grace' || status === 'expired') && (
                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                  <Trans
                    i18nKey="workspace.license.needMoreTime"
                    values={{ email: SALES_EMAIL }}
                    components={{ mail: <Link href={`mailto:${SALES_EMAIL}`} /> }}
                  />
                </Text>
              )}
            </SettingsSection>
          )}

          {purchased && (
            <SubscriptionPanel
              key={view?.license?.licenseId}
              keyEndsAt={view?.license?.endDate ?? ''}
              keyEnded={!inForce || view?.status === 'grace'}
              seatsUsed={view?.seatLimit?.used}
              onInstalled={installed}
              refused={refusedSeats}
              unpaid={unpaidSeats}
              onUnpaid={setUnpaidSeats}
              onKeyUpdated={renewed}
              onRead={(state) => setSubscriptionRead({ licenseId: view?.license?.licenseId, state })}
            />
          )}

          {neverHadKey && <TrialFlow onInstalled={installed} />}

          {/* Hidden while a bought key runs; back in its grace once the subscription is read as ended, not while it may renew. */}
          {view && !(inForce && purchased && !(view.status === 'grace' && subscriptionState === 'ended')) && (
            <BuyFlow boughtBefore={view.hadPurchasedKey} people={view.people ?? 0} />
          )}

          {view && !noDevelopmentKey && <DevelopmentFlow onInstalled={installed} />}

          <SettingsSection title={t('workspace.license.installTitle')} description={t('workspace.license.installDescription')}>
            <Flex direction="column" gap="3">
              <TextArea
                aria-label={t('workspace.license.keyLabel')}
                placeholder={t('workspace.license.keyPlaceholder')}
                value={keyText}
                onChange={(e) => {
                  inputGeneration.current += 1;
                  setKeyText(e.target.value);
                }}
                disabled={installing}
                rows={6}
                style={{ fontFamily: 'monospace' }}
              />
              <input
                ref={fileInput}
                type="file"
                accept=".json,.lic,.txt,application/json,text/plain"
                hidden
                data-testid="license-file-input"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  // Cleared, so choosing the same file again after a fix is a change too.
                  e.target.value = '';
                  void readFile(file);
                }}
              />
              {installError && (
                <Callout.Root color="red" role="alert">
                  <Callout.Text>{installError}</Callout.Text>
                </Callout.Root>
              )}
              <Flex gap="2" wrap="wrap">
                <Button variant="outline" color="gray" onClick={() => fileInput.current?.click()} disabled={installing}>
                  <MaterialIcon name="upload_file" size={16} />
                  {t('workspace.license.upload')}
                </Button>
                <Button onClick={() => void install()} disabled={!keyText.trim() || installing} loading={installing}>
                  {t('workspace.license.install')}
                </Button>
              </Flex>
            </Flex>
          </SettingsSection>
        </Flex>
      </SettingsPageContainer>
    </Box>
  );
}
