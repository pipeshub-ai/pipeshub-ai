'use client';

import { asArray } from '@/lib/utils/safe';
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  Badge,
  Box,
  Button,
  Checkbox,
  Flex,
  IconButton,
  Text,
  TextField,
} from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { CheckedState } from '@radix-ui/react-checkbox';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { ConfirmationDialog, FormField, FormFieldTextField, WorkspaceRightPanel } from '../../components';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { ServiceTokensApi } from '../api';
import { ServiceTokenMintExtras, ServiceTokenRowExtras } from '@/config';
import { NO_MINT_EXTRAS, type ServiceTokenMintExtrasValue } from './service-token-extras';
import type {
  ServiceAccount,
  ServiceToken,
  ServiceTokenScopeItem,
} from '../types';

/**
 * A token within this many days of expiry is flagged, so the rotation happens
 * because someone noticed rather than because an integration broke.
 */
const EXPIRING_SOON_DAYS = 14;

const EXPIRY_OPTIONS = [30, 90, 365];
const DEFAULT_EXPIRY_DAYS = 90;
/** The longest lifetime the server accepts for a service account token. */
const MAX_EXPIRY_DAYS = 365;
const DAY_MS = 24 * 60 * 60 * 1000;

/** A whole number of days the server will accept, or null. */
function parseCustomDays(value: string): number | null {
  if (!/^\d+$/.test(value.trim())) return null;
  const days = Number(value.trim());
  return days >= 1 && days <= MAX_EXPIRY_DAYS ? days : null;
}

const CREDENTIAL_MONO: React.CSSProperties = {
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
  wordBreak: 'break-all',
};

function daysUntil(iso: string): number {
  const ms = new Date(iso).getTime() - Date.now();
  // Rounded up, so a token minted for 7 days reads 7 rather than 6, and one
  // with hours left is not shown as having none; zero or less means expired.
  return Math.ceil(ms / DAY_MS);
}

function formatDate(value: string | undefined, locale?: string): string | null {
  if (!value) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString(locale, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

export interface ServiceAccountTokensPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  account: ServiceAccount | null;
}

/**
 * The tokens one service account holds, and the way to rotate them.
 *
 * Rotation works by overlap rather than by replacement: mint the new token,
 * move the integration across while both work, then revoke the old one. There
 * is no "rotate" button that does all three, because the middle step happens
 * somewhere this screen cannot see, and a button that revoked the old token
 * immediately would break the integration it was meant to protect.
 */
export function ServiceAccountTokensPanel({
  open,
  onOpenChange,
  account,
}: ServiceAccountTokensPanelProps) {
  const { t, i18n } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);

  const [tokens, setTokens] = useState<ServiceToken[]>([]);
  const [availableScopes, setAvailableScopes] = useState<ServiceTokenScopeItem[]>([]);
  const [isLoading, setIsLoading] = useState(false);

  const [isMinting, setIsMinting] = useState(false);
  const [showMintForm, setShowMintForm] = useState(false);
  const [tokenName, setTokenName] = useState('');
  const [selectedScopes, setSelectedScopes] = useState<string[]>([]);
  const [expiryChoice, setExpiryChoice] = useState<number | 'custom'>(DEFAULT_EXPIRY_DAYS);
  const [customDays, setCustomDays] = useState('');
  const [issuedToken, setIssuedToken] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<ServiceToken | null>(null);
  const [isRevoking, setIsRevoking] = useState(false);
  const [mintExtras, setMintExtras] = useState<ServiceTokenMintExtrasValue>(NO_MINT_EXTRAS);

  // Each list request, and each close, takes the next number: a response to an
  // older one (the previous account's, or one that outlived the panel) is dropped.
  const listRequest = useRef(0);
  // Each open, close or change of account starts a new session. A mint or
  // revoke that ends in a later one neither shows its result nor reloads the
  // list: it would show one account's token, or its list, under another's.
  const session = useRef(0);
  // The account the open panel shows; none while closed. A refresh made for
  // another account (one an earlier session handed out) starts and applies nothing.
  const shownAccountId = useRef<string | undefined>(undefined);

  const refresh = useCallback(async () => {
    if (!account || shownAccountId.current !== account.id) return;
    const request = ++listRequest.current;
    setIsLoading(true);
    try {
      const [tokenList, scopeList] = await Promise.all([
        ServiceTokensApi.list(account.id),
        ServiceTokensApi.getScopes(),
      ]);
      if (request !== listRequest.current || shownAccountId.current !== account.id) return;
      setTokens(tokenList.tokens ?? []);
      setAvailableScopes(scopeList.scopes ?? []);
    } catch (err: unknown) {
      if (request !== listRequest.current) return;
      toastApiFailure(err, t('workspace.serviceAccounts.tokens.loadErrorTitle'));
    } finally {
      if (request === listRequest.current) setIsLoading(false);
    }
  }, [account, addToast, t]);

  // Keyed on the id, not the account object: a new object for the same
  // account must not drop a mint still on its way.
  const sessionAccountId = open ? account?.id : undefined;
  useEffect(() => {
    session.current += 1;
    shownAccountId.current = sessionAccountId;
    // A request from the previous session no longer clears these when it
    // settles, so they would otherwise stay on, and keep the panel from closing.
    setIsMinting(false);
    setIsRevoking(false);
  }, [open, sessionAccountId]);

  useEffect(() => {
    if (!open) {
      // Reopened for another account, the previous account's rows would show
      // under its title, and reach the row extras with its id, until the list loads.
      listRequest.current += 1;
      setTokens([]);
      setIsLoading(false);
      setIsMinting(false);
      setIsRevoking(false);
      setShowMintForm(false);
      setIssuedToken(null);
      setTokenName('');
      setSelectedScopes([]);
      setExpiryChoice(DEFAULT_EXPIRY_DAYS);
      setCustomDays('');
      setCopied(false);
      setRevokeTarget(null);
      setMintExtras(NO_MINT_EXTRAS);
      return;
    }
    void refresh();
  }, [open, refresh]);

  const toggleScope = useCallback((scope: string, checked: CheckedState) => {
    setSelectedScopes((current) =>
      checked === true
        ? [...current, scope]
        : current.filter((s) => s !== scope)
    );
  }, []);

  const expiryDays = expiryChoice === 'custom' ? parseCustomDays(customDays) : expiryChoice;

  const handleMint = useCallback(async () => {
    if (!account || expiryDays === null) return;
    const started = session.current;
    setIsMinting(true);
    try {
      const result = await ServiceTokensApi.create({
        ...mintExtras.fields,
        serviceAccountId: account.id,
        name: tokenName.trim(),
        scopes: selectedScopes,
        expiryDays,
      });
      if (started !== session.current) return;
      setIssuedToken(result.token.accessToken);
      setShowMintForm(false);
      setTokenName('');
      setSelectedScopes([]);
      setMintExtras(NO_MINT_EXTRAS);
      void refresh();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.serviceAccounts.tokens.mintErrorTitle'));
    } finally {
      if (started === session.current) setIsMinting(false);
    }
  }, [account, tokenName, selectedScopes, expiryDays, mintExtras, refresh, addToast, t]);

  const handleRevoke = useCallback(
    async (token: ServiceToken) => {
      if (!account) return;
      const started = session.current;
      setIsRevoking(true);
      try {
        await ServiceTokensApi.revoke(token.id, account.id);
        addToast({
          variant: 'success',
          title: t('workspace.serviceAccounts.tokens.revokeSuccessTitle'),
          duration: 3000,
        });
        if (started !== session.current) return;
        setRevokeTarget(null);
        void refresh();
      } catch (err: unknown) {
        toastApiFailure(err, t('workspace.serviceAccounts.tokens.revokeErrorTitle'));
      } finally {
        if (started === session.current) setIsRevoking(false);
      }
    },
    [account, addToast, t, refresh]
  );

  const copyToken = useCallback(async () => {
    if (!issuedToken) return;
    try {
      await navigator.clipboard.writeText(issuedToken);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard can be unavailable; the token is on screen to copy by hand.
    }
  }, [issuedToken]);

  /**
   * The permissions grouped under the category the scope catalogue gives them,
   * so the picker reads as a few short lists rather than one long one. Order
   * follows the order the server sent, which keeps related permissions
   * together without this screen having an opinion about it.
   */
  const scopeGroups = useMemo(() => {
    const groups = new Map<string, ServiceTokenScopeItem[]>();
    availableScopes.forEach((scope) => {
      const existing = groups.get(scope.category);
      if (existing) {
        existing.push(scope);
      } else {
        groups.set(scope.category, [scope]);
      }
    });
    return Array.from(groups, ([category, scopes]) => ({ category, scopes }));
  }, [availableScopes]);

  const availableScopeNames = useMemo(
    () => availableScopes.map((scope) => scope.name),
    [availableScopes],
  );

  /**
   * Whether every permission on offer is ticked.
   *
   * Asked by membership rather than by comparing lengths, because the two can
   * agree while the contents do not: reloading the panel can replace one
   * permission in the catalogue with another, leaving the same count with a
   * selection that no longer covers it. Counting would then label the control
   * "Clear all" and clear a selection the reader had not finished making.
   */
  const allSelected =
    availableScopeNames.length > 0 &&
    availableScopeNames.every((name) => selectedScopes.includes(name));

  /**
   * One control that selects everything or clears it, matching the personal
   * access token and OAuth application pickers. Granting every permission is
   * still a deliberate act, so this is a shortcut for someone who has decided
   * to do it rather than a default.
   */
  const toggleAllScopes = useCallback(() => {
    setSelectedScopes((current) =>
      availableScopeNames.every((name) => current.includes(name))
        ? []
        : availableScopeNames,
    );
  }, [availableScopeNames]);

  const canMint =
    tokenName.trim().length > 0 && selectedScopes.length > 0 && expiryDays !== null && mintExtras.ready;
  const customDaysInvalid = expiryChoice === 'custom' && customDays.trim() !== '' && expiryDays === null;
  const customDaysMessageId = useId();

  const expiringSoon = useMemo(
    () => tokens.filter((token) => daysUntil(token.expiresAt) <= EXPIRING_SOON_DAYS),
    [tokens]
  );

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={onOpenChange}
      title={account ? account.fullName : t('workspace.serviceAccounts.tokens.title')}
      icon={<MaterialIcon name="key" size={18} />}
      hideFooter
      // A token's value is shown once, in this panel: closing it, or moving
      // by keyboard to another account's tokens, while the token is created
      // would drop the value with no way to read it again.
      closeBlockedReason={
        isMinting ? t('workspace.serviceAccounts.tokens.closeWhileMinting') : undefined
      }
      trapFocus={isMinting}
    >
      <Flex direction="column" gap="4">
        {account && (
          <Text size="1" style={{ color: 'var(--slate-11)', ...CREDENTIAL_MONO }}>
            {account.email}
          </Text>
        )}

        {issuedToken && (
          <Flex
            direction="column"
            gap="2"
            style={{
              backgroundColor: 'var(--amber-2)',
              border: '1px solid var(--amber-6)',
              borderRadius: 'var(--radius-2)',
              padding: 'var(--space-3)',
            }}
          >
            <Text size="2" weight="medium" style={{ color: 'var(--amber-11)' }}>
              {t('workspace.serviceAccounts.tokens.copyNowTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--amber-11)' }}>
              {t('workspace.serviceAccounts.tokens.copyNowBody')}
            </Text>
            <Flex align="center" gap="2">
              <Box
                style={{
                  ...CREDENTIAL_MONO,
                  flex: 1,
                  fontSize: 'var(--font-size-1)',
                  backgroundColor: 'var(--color-panel-solid)',
                  border: '1px solid var(--olive-3)',
                  borderRadius: 'var(--radius-2)',
                  padding: 'var(--space-2)',
                }}
              >
                {issuedToken}
              </Box>
              <IconButton
                size="2"
                variant="soft"
                style={{ cursor: 'pointer' }}
                onClick={() => void copyToken()}
                aria-label={t('workspace.serviceAccounts.tokens.copy')}
              >
                <MaterialIcon name={copied ? 'check' : 'content_copy'} size={16} />
              </IconButton>
            </Flex>
          </Flex>
        )}

        {expiringSoon.length > 0 && !issuedToken && (
          <Flex
            gap="2"
            style={{
              backgroundColor: 'var(--amber-2)',
              border: '1px solid var(--amber-6)',
              borderRadius: 'var(--radius-2)',
              padding: 'var(--space-3)',
            }}
          >
            <MaterialIcon name="schedule" size={16} color="var(--amber-11)" />
            <Text size="1" style={{ color: 'var(--amber-11)' }}>
              {t('workspace.serviceAccounts.tokens.expiringSoon', {
                count: expiringSoon.length,
              })}
            </Text>
          </Flex>
        )}

        {!showMintForm && (
          <Button
            size="2"
            variant="soft"
            style={{ cursor: 'pointer', alignSelf: 'flex-start' }}
            onClick={() => {
              setIssuedToken(null);
              setShowMintForm(true);
            }}
            disabled={account?.isDisabled === true}
          >
            <MaterialIcon name="add" size={16} />
            {t('workspace.serviceAccounts.tokens.newToken')}
          </Button>
        )}

        {account?.isDisabled === true && (
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('workspace.serviceAccounts.tokens.disabledNote')}
          </Text>
        )}

        {showMintForm && (
          <Flex
            direction="column"
            gap="3"
            style={{
              border: '1px solid var(--olive-3)',
              borderRadius: 'var(--radius-2)',
              padding: 'var(--space-3)',
            }}
          >
            <FormField label={t('workspace.serviceAccounts.tokens.nameLabel')} required>
              <FormFieldTextField
                value={tokenName}
                placeholder={t('workspace.serviceAccounts.tokens.namePlaceholder')}
                onChange={(e) => setTokenName(e.target.value)}
              />
            </FormField>

            <FormField label={t('workspace.serviceAccounts.tokens.scopesLabel')} required>
              <Flex align="start" justify="between" gap="3">
                <Text size="1" style={{ color: 'var(--slate-11)' }}>
                  {t('workspace.serviceAccounts.tokens.scopesHelp')}
                </Text>
                {availableScopes.length > 0 && (
                  <Button
                    size="1"
                    variant="ghost"
                    type="button"
                    onClick={toggleAllScopes}
                    style={{ flexShrink: 0 }}
                  >
                    {allSelected
                      ? t('workspace.serviceAccounts.tokens.clearAllScopes')
                      : t('workspace.serviceAccounts.tokens.selectAllScopes')}
                  </Button>
                )}
              </Flex>
              <Flex direction="column" gap="3" style={{ marginTop: 'var(--space-2)' }}>
                {scopeGroups.map((group) => (
                  <Box key={group.category}>
                    <Text
                      size="1"
                      weight="medium"
                      style={{ color: 'var(--slate-11)' }}
                    >
                      {group.category}
                    </Text>
                    <Flex
                      direction="column"
                      gap="2"
                      style={{ marginTop: 'var(--space-1)' }}
                    >
                      {group.scopes.map((scope) => (
                        <Flex key={scope.name} align="start" gap="2" asChild>
                          <label style={{ cursor: 'pointer' }}>
                            <Checkbox
                              checked={selectedScopes.includes(scope.name)}
                              onCheckedChange={(checked) =>
                                toggleScope(scope.name, checked)
                              }
                            />
                            <Box>
                              <Text size="1" style={CREDENTIAL_MONO}>
                                {scope.name}
                              </Text>
                              <Text
                                as="p"
                                size="1"
                                style={{ color: 'var(--slate-11)', margin: 0 }}
                              >
                                {scope.description}
                              </Text>
                            </Box>
                          </label>
                        </Flex>
                      ))}
                    </Flex>
                  </Box>
                ))}
              </Flex>
            </FormField>

            <FormField label={t('workspace.serviceAccounts.tokens.expiryLabel')}>
              <Flex gap="2" wrap="wrap">
                {EXPIRY_OPTIONS.map((days) => (
                  <Button
                    key={days}
                    size="1"
                    variant={expiryChoice === days ? 'solid' : 'soft'}
                    style={{ cursor: 'pointer' }}
                    onClick={() => setExpiryChoice(days)}
                  >
                    {t('workspace.serviceAccounts.tokens.expiryDays', { count: days })}
                  </Button>
                ))}
                <Button
                  size="1"
                  variant={expiryChoice === 'custom' ? 'solid' : 'soft'}
                  style={{ cursor: 'pointer' }}
                  onClick={() => setExpiryChoice('custom')}
                >
                  {t('workspace.serviceAccounts.tokens.expiryCustom')}
                </Button>
              </Flex>
              {expiryChoice === 'custom' && (
                <Flex direction="column" gap="1" style={{ marginTop: 'var(--space-2)' }}>
                  <Flex align="center" gap="2">
                    <TextField.Root
                      type="number"
                      inputMode="numeric"
                      min={1}
                      max={MAX_EXPIRY_DAYS}
                      step={1}
                      autoFocus
                      value={customDays}
                      onChange={(e) => setCustomDays(e.target.value)}
                      aria-label={t('workspace.serviceAccounts.tokens.expiryCustomLabel')}
                      aria-invalid={customDaysInvalid}
                      aria-describedby={customDaysMessageId}
                      color={customDaysInvalid ? 'red' : undefined}
                      style={{ width: 96 }}
                    />
                    <Text size="1" style={{ color: 'var(--slate-11)' }}>
                      {t('workspace.serviceAccounts.tokens.expiryCustomUnit')}
                    </Text>
                  </Flex>
                  <Text
                    id={customDaysMessageId}
                    size="1"
                    role={customDaysInvalid ? 'alert' : undefined}
                    style={{ color: customDaysInvalid ? 'var(--red-11)' : 'var(--slate-11)' }}
                  >
                    {customDaysInvalid
                      ? t('workspace.serviceAccounts.tokens.expiryCustomInvalid', {
                          max: MAX_EXPIRY_DAYS,
                        })
                      : expiryDays !== null
                        ? t('workspace.serviceAccounts.tokens.expiryCustomPreview', {
                            date:
                              formatDate(
                                new Date(Date.now() + expiryDays * DAY_MS).toISOString(),
                                i18n.language,
                              ) ?? '',
                          })
                        : t('workspace.serviceAccounts.tokens.expiryCustomHelp', {
                            max: MAX_EXPIRY_DAYS,
                          })}
                  </Text>
                </Flex>
              )}
            </FormField>

            {account && <ServiceTokenMintExtras serviceAccountId={account.id} onChange={setMintExtras} />}

            <Flex gap="2" justify="end">
              <Button
                size="2"
                variant="outline" color="gray"
                style={{ cursor: 'pointer' }}
                onClick={() => setShowMintForm(false)}
              >
                {t('common.cancel')}
              </Button>
              <Button
                size="2"
                style={{ cursor: 'pointer' }}
                disabled={!canMint}
                loading={isMinting}
                onClick={() => void handleMint()}
              >
                {t('workspace.serviceAccounts.tokens.mint')}
              </Button>
            </Flex>
          </Flex>
        )}

        <Flex direction="column" gap="2">
          <Text size="2" weight="medium">
            {t('workspace.serviceAccounts.tokens.existing')}
          </Text>

          {isLoading && (
            <ListSkeleton variant="two-line" count={2} statusLabel={t('workspace.serviceAccounts.tokens.loading')} />
          )}

          {!isLoading && tokens.length === 0 && (
            <Text size="1" style={{ color: 'var(--slate-11)' }}>
              {t('workspace.serviceAccounts.tokens.none')}
            </Text>
          )}

          {tokens.map((token) => {
            const remaining = daysUntil(token.expiresAt);
            const soon = remaining <= EXPIRING_SOON_DAYS;
            const lastUsed = formatDate(token.lastUsedAt, i18n.language);
            return (
              <Flex
                key={token.id}
                direction="column"
                gap="3"
                style={{
                  border: '1px solid var(--olive-3)',
                  borderRadius: 'var(--radius-2)',
                  padding: 'var(--space-3)',
                }}
              >
              <Flex align="center" justify="between" gap="3">
                <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                  <Flex align="center" gap="2">
                    <Text size="2" weight="medium">
                      {token.name}
                    </Text>
                    {soon && (
                      <Badge color="amber" size="1">
                        {remaining <= 0
                          ? t('workspace.serviceAccounts.tokens.expired')
                          : t('workspace.serviceAccounts.tokens.expiresInDays', {
                              count: remaining,
                            })}
                      </Badge>
                    )}
                  </Flex>
                  <Text size="1" style={{ color: 'var(--slate-11)', ...CREDENTIAL_MONO }}>
                    {asArray(token.scopes).join(', ')}
                  </Text>
                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                    {lastUsed
                      ? t('workspace.serviceAccounts.tokens.lastUsed', { date: lastUsed })
                      : t('workspace.serviceAccounts.tokens.neverUsed')}
                    {' · '}
                    {t('workspace.serviceAccounts.tokens.expiresOn', {
                      date: formatDate(token.expiresAt, i18n.language) ?? '',
                    })}
                  </Text>
                </Flex>
                <IconButton
                  size="2"
                  variant="ghost"
                  color="red"
                  style={{ cursor: 'pointer' }}
                  aria-label={t('workspace.serviceAccounts.tokens.revoke')}
                  onClick={() => setRevokeTarget(token)}
                >
                  <MaterialIcon name="delete" size={16} />
                </IconButton>
              </Flex>
              {account && (
                <ServiceTokenRowExtras
                  serviceAccountId={account.id}
                  token={token}
                  onTokenChange={(updated) =>
                    setTokens((current) => current.map((item) => (item.id === updated.id ? updated : item)))
                  }
                  onRefresh={() => void refresh()}
                />
              )}
              </Flex>
            );
          })}
        </Flex>

        <Flex
          gap="2"
          style={{
            backgroundColor: 'var(--olive-2)',
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-2)',
            padding: 'var(--space-3)',
          }}
        >
          <MaterialIcon name="autorenew" size={16} color="var(--slate-11)" />
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('workspace.serviceAccounts.tokens.rotationHelp')}
          </Text>
        </Flex>
      </Flex>

      <ConfirmationDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRevokeTarget(null);
        }}
        title={t('workspace.serviceAccounts.tokens.revokeTitle')}
        message={t('workspace.serviceAccounts.tokens.revokeDescription', {
          name: revokeTarget?.name ?? '',
        })}
        confirmLabel={t('workspace.serviceAccounts.tokens.revoke')}
        cancelLabel={t('common.cancel')}
        confirmVariant="danger"
        isLoading={isRevoking}
        onConfirm={() => {
          if (revokeTarget) void handleRevoke(revokeTarget);
        }}
      />
    </WorkspaceRightPanel>
  );
}
