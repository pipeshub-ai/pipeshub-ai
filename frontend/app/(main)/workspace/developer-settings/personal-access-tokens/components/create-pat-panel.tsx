'use client';

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { CopyButton } from '@/app/components/ui/copy-button';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  KnowledgeLimitChoice,
  isKnowledgeLimitValid,
  knowledgeLimitForApi,
  type KnowledgeLimitValue,
} from '@/app/components/knowledge-limit';
import {
  CopyField,
  FormField,
  LabeledTextField,
  ScopePicker,
  WorkspaceRightPanel,
  useCopyFailedToast,
  useFormValidation,
} from '../../../components';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { PatApi } from '../api';
import type { PatExpiryOption, PatScopeItem } from '../types';
import { defaultPatScopes } from '../default-scopes';

// ========================================
// Constants
// ========================================

const EXPIRY_OPTIONS: { value: PatExpiryOption; labelKey: string }[] = [
  { value: 7, labelKey: 'workspace.personalAccessTokens.create.expiry7Days' },
  { value: 30, labelKey: 'workspace.personalAccessTokens.create.expiry30Days' },
  { value: 90, labelKey: 'workspace.personalAccessTokens.create.expiry90Days' },
  { value: 365, labelKey: 'workspace.personalAccessTokens.create.expiry365Days' },
];

// Not the longest — a token minted without a second thought shouldn't
// default to the widest blast radius.
const DEFAULT_EXPIRY_DAYS: PatExpiryOption = 30;

// ========================================
// Props
// ========================================

export interface CreatePatPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated?: () => void;
}

// ========================================
// Component
// ========================================

export function CreatePatPanel({ open, onOpenChange, onCreated }: CreatePatPanelProps) {
  const { t } = useTranslation();
  const onCopied = useCopyFailedToast();
  const addToast = useToastStore((s) => s.addToast);

  const [name, setName] = useState('');
  const validation = useFormValidation<'name'>({
    name: name.trim() ? undefined : t('workspace.personalAccessTokens.create.errorNameRequired'),
  });
  const resetValidation = validation.reset;
  const [expiryDays, setExpiryDays] = useState<PatExpiryOption>(DEFAULT_EXPIRY_DAYS);
  const [knowledgeLimit, setKnowledgeLimit] = useState<KnowledgeLimitValue>(null);

  const [scopes, setScopes] = useState<PatScopeItem[] | null>(null);
  const [scopesLoading, setScopesLoading] = useState(false);
  // The caught error, worded at render — `t`'s identity changes on a language
  // switch, and depending on `t` in loadScopes below would re-run it while the
  // panel is open, resetting selectedScopes to every scope and discarding the
  // user's picks. Boxed, as a caught value can itself be falsy.
  const [scopesFailure, setScopesFailure] = useState<{ error: unknown } | null>(null);
  const [selectedScopes, setSelectedScopes] = useState<Set<string>>(() => new Set());

  const [isCreating, setIsCreating] = useState(false);
  const [createdToken, setCreatedToken] = useState<{
    accessToken: string;
    pasteBlock: string;
  } | null>(null);

  const sortedScopesByCategory = useMemo(() => {
    if (!scopes) return [] as [string, PatScopeItem[]][];
    const byCategory = new Map<string, PatScopeItem[]>();
    for (const scope of scopes) {
      const list = byCategory.get(scope.category) ?? [];
      list.push(scope);
      byCategory.set(scope.category, list);
    }
    return Array.from(byCategory.entries()).sort(([a], [b]) => a.localeCompare(b));
  }, [scopes]);

  const loadScopes = useCallback(async () => {
    setScopesLoading(true);
    setScopesFailure(null);
    try {
      const data = await PatApi.getScopes();
      setScopes(data.scopes ?? []);
      setSelectedScopes(defaultPatScopes((data.scopes ?? []).map((s) => s.name)));
    } catch (err: unknown) {
      setScopesFailure({ error: err });
    } finally {
      setScopesLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) {
      setName('');
      resetValidation();
      setExpiryDays(DEFAULT_EXPIRY_DAYS);
      setKnowledgeLimit(null);
      setScopes(null);
      setScopesFailure(null);
      setSelectedScopes(new Set());
      setIsCreating(false);
      setCreatedToken(null);
      return;
    }
    void loadScopes();
  }, [open, loadScopes, resetValidation]);

  const handleClose = useCallback(() => {
    onOpenChange(false);
  }, [onOpenChange]);

  const handleCreate = useCallback(async () => {
    const trimmedName = name.trim();
    if (!trimmedName) {
      validation.touch('name');
      return;
    }
    if (selectedScopes.size === 0) {
      return;
    }
    setIsCreating(true);
    try {
      const res = await PatApi.createToken({
        name: trimmedName,
        scopes: Array.from(selectedScopes),
        expiryDays,
        knowledgeLimit: knowledgeLimitForApi(knowledgeLimit),
      });
      const accessToken = res?.token?.accessToken;
      if (!accessToken) {
        addToast({
          variant: 'error',
          title: t('workspace.personalAccessTokens.create.errorCreateTitle'),
          duration: 5000,
        });
        return;
      }
      const origin = getApiBaseUrl() || window.location.origin;
      const pasteBlock = `PIPESHUB_MCP_URL=${origin}/mcp\nPIPESHUB_MCP_TOKEN=${accessToken}`;
      setCreatedToken({ accessToken, pasteBlock });
      onCreated?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.personalAccessTokens.create.errorCreateTitle'));
    } finally {
      setIsCreating(false);
    }
  }, [name, selectedScopes, expiryDays, knowledgeLimit, addToast, t, onCreated]);

  const onPrimaryClick = useCallback(() => {
    if (createdToken) {
      handleClose();
      return;
    }
    void handleCreate();
  }, [createdToken, handleClose, handleCreate]);

  const primaryDisabled =
    createdToken
      ? false
      : !name.trim() || scopesLoading || selectedScopes.size === 0 || !isKnowledgeLimitValid(knowledgeLimit);

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={onOpenChange}
      title={
        createdToken
          ? t('workspace.personalAccessTokens.create.successPanelTitle')
          : t('workspace.personalAccessTokens.create.panelTitle')
      }
      icon={<MaterialIcon name="vpn_key" size={20} color="var(--text-primary)" />}
      primaryLabel={
        createdToken
          ? t('workspace.personalAccessTokens.create.doneButton')
          : t('workspace.personalAccessTokens.create.createButton')
      }
      secondaryLabel={
        createdToken ? null : t('workspace.personalAccessTokens.create.cancel')
      }
      primaryDisabled={primaryDisabled}
      primaryLoading={createdToken ? false : isCreating}
      onPrimaryClick={onPrimaryClick}
      onSecondaryClick={createdToken ? undefined : handleClose}
    >
      {createdToken ? (
        <Flex direction="column" gap="4">
          <Notice tone="success" title={t('workspace.personalAccessTokens.create.successScreenTitle')}>
            {t('workspace.personalAccessTokens.create.successScreenSubtitle')}
          </Notice>
          <FormField
            label={t('workspace.personalAccessTokens.create.tokenLabel')}
            description={t('workspace.personalAccessTokens.create.tokenShownOnceWarning')}
          >
            <CopyField
              value={createdToken.accessToken}
              copyLabel={t('workspace.personalAccessTokens.create.copyTokenAria')}
              reveal={{
                showLabel: t('workspace.personalAccessTokens.create.showTokenAria'),
                hideLabel: t('workspace.personalAccessTokens.create.hideTokenAria'),
              }}
            />
          </FormField>
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.personalAccessTokens.create.pasteBlockLabel')}
            </Text>
            <Card padding="sm" surface="subtle">
              <Flex align="start" gap="2">
                <pre
                  style={{
                    flex: 1,
                    minWidth: 0,
                    margin: 0,
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-all',
                    fontSize: 'var(--font-size-1)',
                    fontFamily: 'var(--code-font-family)',
                  }}
                >
                  {createdToken.pasteBlock}
                </pre>
                <CopyButton
                  type="button"
                  text={createdToken.pasteBlock}
                  label={t('workspace.personalAccessTokens.create.copyPasteBlockAria')}
                  onCopied={onCopied}
                />
              </Flex>
            </Card>
          </Flex>
        </Flex>
      ) : (
        <Flex direction="column" gap="4">
          <Card surface="subtle">
            <FormField
              label={t('workspace.personalAccessTokens.create.nameLabel')}
              required
              error={validation.errorFor('name')}
            >
              <LabeledTextField
                size="2"
                placeholder={t('workspace.personalAccessTokens.create.namePlaceholder')}
                value={name}
                onChange={(e) => setName(e.target.value)}
                onBlur={() => validation.touch('name')}
                style={{ width: '100%' }}
              />
            </FormField>
          </Card>

          <Card surface="subtle">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.personalAccessTokens.create.expiryHeading')}
            </Text>
            <Flex wrap="wrap" gap="3" style={{ marginTop: 'var(--space-2)' }}>
              {EXPIRY_OPTIONS.map((opt) => (
                <Flex key={String(opt.value)} align="center" gap="2">
                  <input
                    type="radio"
                    name="pat-expiry"
                    checked={expiryDays === opt.value}
                    onChange={() => setExpiryDays(opt.value)}
                    id={`pat-expiry-${opt.value}`}
                  />
                  <label htmlFor={`pat-expiry-${opt.value}`}>
                    <Text size="2" style={{ color: 'var(--text-primary)' }}>
                      {t(opt.labelKey)}
                    </Text>
                  </label>
                </Flex>
              ))}
            </Flex>
          </Card>

          <Card surface="subtle">
            <KnowledgeLimitChoice
              appName={t('knowledgeLimit.thisToken')}
              value={knowledgeLimit}
              onChange={setKnowledgeLimit}
              idPrefix="pat"
            />
            <Text as="p" size="1" style={{ color: 'var(--text-secondary)', marginTop: 'var(--space-3)' }}>
              {t('workspace.personalAccessTokens.create.knowledgeLimitLaterHint')}
            </Text>
          </Card>

          <ScopePicker
            heading={t('workspace.personalAccessTokens.create.permissionsHeading')}
            emptyWarning={t('workspace.personalAccessTokens.create.errorScopeRequired')}
            groups={sortedScopesByCategory}
            selected={selectedScopes}
            onChange={setSelectedScopes}
            loading={scopesLoading}
            loadingLabel={t('workspace.personalAccessTokens.create.scopesLoading')}
            error={
              scopesFailure &&
              loadFailureText(t('workspace.personalAccessTokens.create.scopesLoadError'), scopesFailure.error)
            }
            onRetry={() => void loadScopes()}
          />
        </Flex>
      )}
    </WorkspaceRightPanel>
  );
}
