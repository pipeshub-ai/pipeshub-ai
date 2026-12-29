'use client';

import React, { useCallback, useEffect, useState } from 'react';
import useSWR from 'swr';
import { Flex, Select, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { SettingsItem, SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { ShimmerBar } from '@/app/components/data-display/page-skeletons';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { AI_MODEL_KEYS, AIModelsApi } from '../api';
import type { ConfiguredModel, ModelRoleAssignment } from '../types';
import { MODEL_ROLE_NAMES } from '../types';

const EMPTY_ROLES: Record<string, ModelRoleAssignment> = {};

/**
 * The model that reads images (scanned pages, image files, text inside pictures), by the indexing service's rule
 * (`any_model_reads_images` in `app/utils/llm.py`): the indexing model when it reads images, else the default `llm`
 * model when it does, else the first `llm` model that does. Models in the older buckets count only as the indexing model.
 */
export function imageReadingModel(
  models: ConfiguredModel[],
  indexingModelKey?: string
): ConfiguredModel | undefined {
  const readsImages = (m: ConfiguredModel) => Boolean(m.isMultimodal || m.configuration?.isMultimodal);
  const indexing = models.find((m) => m.modelKey === indexingModelKey);
  if (indexing && readsImages(indexing)) return indexing;
  const vision = models.filter((m) => m.modelType === 'llm' && readsImages(m));
  return vision.find((m) => m.isDefault) ?? vision[0];
}

interface ModelRolesSectionProps {
  configuredModels: Record<string, ConfiguredModel[]>;
  /**
   * 'settings' (default) — compact single-row card for the workspace settings page.
   * 'onboarding' — two-role side-by-side layout with context, shown during setup.
   */
  variant?: 'settings' | 'onboarding';
  /**
   * When true (onboarding variant), pulses the card border and shows an error
   * hint to prompt the user to make an explicit selection.
   */
  highlighted?: boolean;
  /**
   * Fires once the user makes their first explicit indexing-role selection.
   * In onboarding, this unblocks the Next button.
   */
  onAcknowledgedChange?: (acknowledged: boolean) => void;
}

function modelLabel(model: ConfiguredModel): string {
  if (model.modelFriendlyName) return model.modelFriendlyName;
  const raw = model.configuration?.model;
  if (typeof raw === 'string' && raw) return raw;
  return model.provider;
}

const INDEXING_ELIGIBLE_MODEL_TYPES = ['llm', 'slm', 'reasoning', 'multiModal'] as const;

export function ModelRolesSection({
  configuredModels,
  variant = 'settings',
  highlighted = false,
  onAcknowledgedChange,
}: ModelRolesSectionProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const { data: rolesData, isLoading: loading, mutate: mutateRoles } = useSWR(
    AI_MODEL_KEYS.roles,
    () => AIModelsApi.getRoles(),
    SWR_POLICY.sessionStable,
  );
  const roles = rolesData?.modelRoles ?? EMPTY_ROLES;
  const [saving, setSaving] = useState(false);
  /**
   * Whether the user has explicitly interacted with the dropdown.
   * In onboarding variant the dropdown starts with no value until acknowledged.
   */
  const [acknowledged, setAcknowledged] = useState(false);

  const acknowledge = useCallback(() => {
    if (!acknowledged) {
      setAcknowledged(true);
      onAcknowledgedChange?.(true);
    }
  }, [acknowledged, onAcknowledgedChange]);

  // An assignment saved in an earlier session counts as acknowledged, so the user is not blocked.
  // A failed roles read is non-fatal: the indexing role falls back to the default model.
  useEffect(() => {
    if (rolesData?.modelRoles?.[MODEL_ROLE_NAMES.INDEXING]) {
      setAcknowledged(true);
      onAcknowledgedChange?.(true);
    }
  }, [rolesData]);

  const indexingCandidates: ConfiguredModel[] = INDEXING_ELIGIBLE_MODEL_TYPES.flatMap(
    (mt) => (configuredModels[mt] ?? []).map((m) => ({ ...m, modelType: mt }))
  );

  // The default LLM — used to show the query model name in onboarding view
  const allLlms: ConfiguredModel[] = INDEXING_ELIGIBLE_MODEL_TYPES.flatMap(
    (mt) => (configuredModels[mt] ?? []).map((m) => ({ ...m, modelType: mt }))
  );
  const defaultLlm = allLlms.find((m) => m.isDefault) ?? allLlms[0];

  const indexingAssignment = roles[MODEL_ROLE_NAMES.INDEXING];
  const assignedIndexingModel = indexingAssignment
    ? indexingCandidates.find((m) => m.modelKey === indexingAssignment.modelKey)
    : undefined;

  // Unassigned, indexing falls back to the `llm` bucket's default only (`get_llm`): an older bucket's model is the
  // indexing model only when the role names it.
  const llmModels = indexingCandidates.filter((m) => m.modelType === 'llm');
  const indexingModelForImages = assignedIndexingModel ?? llmModels.find((m) => m.isDefault) ?? llmModels[0];
  const imageReader = imageReadingModel(indexingCandidates, indexingModelForImages?.modelKey);
  const imageNotice =
    indexingCandidates.length === 0 ? null : !imageReader ? (
      <Flex align="start" gap="1" data-testid="image-reader-missing">
        <MaterialIcon name="warning" size={13} style={{ color: 'var(--amber-11)', marginTop: 2 }} />
        <Text size="1" style={{ color: 'var(--amber-11)', lineHeight: '1.5' }}>
          {t('workspace.aiModels.roles.noImageReader')}
        </Text>
      </Flex>
    ) : imageReader.modelKey !== indexingModelForImages?.modelKey ? (
      <Text size="1" data-testid="image-reader-other" style={{ color: 'var(--text-secondary)', lineHeight: '1.5' }}>
        {t('workspace.aiModels.roles.imageReaderOther', { model: modelLabel(imageReader) })}
      </Text>
    ) : null;

  const handleIndexingRoleChange = useCallback(
    async (value: string) => {
      // Mark as acknowledged on first explicit interaction
      acknowledge();

      const updatedRoles: Record<string, ModelRoleAssignment> = { ...roles };

      if (value === '__default__') {
        delete updatedRoles[MODEL_ROLE_NAMES.INDEXING];
      } else {
        const candidate = indexingCandidates.find((m) => m.modelKey === value);
        if (!candidate) return;
        updatedRoles[MODEL_ROLE_NAMES.INDEXING] = {
          modelType: candidate.modelType,
          modelKey: candidate.modelKey,
        };
      }

      setSaving(true);
      try {
        await AIModelsApi.updateRoles(updatedRoles);
        await mutateRoles({ ...rolesData, modelRoles: updatedRoles }, { revalidate: false });
        toast.success(t('workspace.aiModels.roles.toastSaved'));
      } catch (err: unknown) {
        toastApiFailure(err, t('workspace.aiModels.roles.toastSaveError'));
      } finally {
        setSaving(false);
      }
    },
    [roles, rolesData, mutateRoles, indexingCandidates, t, acknowledge]
  );

  // In onboarding variant the select has no value until the user acknowledges;
  // this forces the placeholder to display and signals that a choice is required.
  const selectValue =
    variant === 'onboarding' && !acknowledged
      ? undefined
      : (indexingAssignment?.modelKey ?? '__default__');

  const indexingSelect = (
    <Select.Root
      value={selectValue}
      onValueChange={(v) => void handleIndexingRoleChange(v)}
      disabled={saving || indexingCandidates.length === 0}
      size="2"
    >
      <Select.Trigger
        style={{ minWidth: isMobile ? 0 : 190, width: isMobile ? '100%' : undefined, maxWidth: '100%', cursor: 'pointer' }}
        placeholder={t('workspace.aiModels.roles.selectModel')}
      />
      <Select.Content>
        <Select.Item value="__default__">
          {t('workspace.aiModels.roles.useDefaultModel')}
        </Select.Item>
        {indexingCandidates.length > 0 && <Select.Separator />}
        {indexingCandidates.map((model) => (
          <Select.Item key={model.modelKey} value={model.modelKey}>
            <Text as="span" truncate title={modelLabel(model)} style={{ display: 'block', maxWidth: 'min(60vw, 360px)' }}>
              {modelLabel(model)}
            </Text>
          </Select.Item>
        ))}
      </Select.Content>
    </Select.Root>
  );

  // ── Onboarding variant ─────────────────────────────────────────────────────
  if (variant === 'onboarding') {
    return (
      <Card
        padding="none"
        className={highlighted ? 'roles-attention' : undefined}
        style={{
          borderColor: highlighted ? 'var(--amber-7)' : undefined,
          overflow: 'hidden',
          transition: 'border-color var(--motion-control) var(--motion-ease)',
        }}
      >
        {/* Header */}
        <Flex
          align="center"
          gap="2"
          style={{
            padding: '10px 16px',
            borderBottom: highlighted ? '1px solid var(--amber-5)' : '1px solid var(--border-default)',
            background: highlighted ? 'var(--amber-2)' : 'var(--surface-subtle)',
            transition: 'background var(--motion-control) var(--motion-ease)',
          }}
        >
          <MaterialIcon name="tune" size={15} style={{ color: 'var(--text-secondary)' }} />
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.aiModels.roles.onboardingTitle')}
          </Text>
        </Flex>

        {/* Two-role grid */}
        <Flex
          gap="0"
          style={{ width: '100%' }}
          direction={{ initial: 'column', sm: 'row' }}
        >
          {/* ── Query & Chat (read-only) ── */}
          <Flex
            direction="column"
            gap="3"
            style={{
              flex: 1,
              padding: '16px',
              borderRight: isMobile ? undefined : '1px solid var(--border-default)',
              borderBottom: '1px solid var(--border-default)',
            }}
          >
            <Flex align="center" gap="2">
              <IconTile icon="chat" tone="accent" />
              <Flex direction="column" gap="0">
                <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                  {t('workspace.aiModels.roles.queryRole')}
                </Text>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.aiModels.roles.queryRoleSubtitle')}
                </Text>
              </Flex>
            </Flex>

            {/* Shows the configured default model as context */}
            <Flex
              align="center"
              gap="2"
              style={{
                padding: '8px 10px',
                borderRadius: 'var(--radius-2)',
                background: 'var(--surface-subtle)',
                border: '1px solid var(--border-default)',
              }}
            >
              <MaterialIcon name="check_circle" size={14} style={{ color: 'var(--green-11)' }} />
              <Text size="2" style={{ color: 'var(--text-primary)', flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {defaultLlm ? modelLabel(defaultLlm) : t('workspace.aiModels.roles.queryRoleDefault')}
              </Text>
              <Badge tone="success">
                {t('workspace.aiModels.roles.defaultBadge')}
              </Badge>
            </Flex>

            <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: '1.5' }}>
              {t('workspace.aiModels.roles.queryRoleDescription')}
            </Text>
          </Flex>

          {/* ── Indexing (editable) ── */}
          <Flex
            direction="column"
            gap="3"
            style={{
              flex: 1,
              padding: '16px',
              borderBottom: '1px solid var(--border-default)',
            }}
          >
            <Flex align="center" gap="2">
              <IconTile icon="psychology" />
              <Flex direction="column" gap="0">
                <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                  {t('workspace.aiModels.roles.indexingRole')}
                </Text>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.aiModels.roles.indexingRoleSubtitle')}
                </Text>
              </Flex>
            </Flex>

            <Flex align="center" gap="2">
              {saving && <Spinner size={13} />}
              {loading ? <ShimmerBar width={isMobile ? '100%' : 190} height={32} radius="var(--radius-2)" /> : indexingSelect}
            </Flex>

            {highlighted && !acknowledged && (
              <Flex align="center" gap="1">
                <MaterialIcon name="error_outline" size={13} style={{ color: 'var(--amber-11)' }} />
                <Text size="1" style={{ color: 'var(--amber-11)' }}>
                  {t('workspace.aiModels.roles.requiredHint')}
                </Text>
              </Flex>
            )}

            {acknowledged && (
              <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: '1.5' }}>
                {assignedIndexingModel
                  ? t('workspace.aiModels.roles.indexingRoleAssigned', { model: modelLabel(assignedIndexingModel) })
                  : t('workspace.aiModels.roles.indexingRoleFallback')}
              </Text>
            )}

            {imageNotice}
          </Flex>
        </Flex>

        {/* Tip footer */}
        <Flex
          align="center"
          gap="2"
          style={{
            padding: '8px 16px',
            background: highlighted ? 'var(--amber-3)' : 'var(--surface-subtle)',
            borderTop: highlighted ? '1px solid var(--amber-6)' : '1px solid var(--border-default)',
            transition: 'background var(--motion-control) var(--motion-ease)',
          }}
        >
          <MaterialIcon
            name="lightbulb"
            size={13}
            style={{ color: highlighted ? 'var(--amber-11)' : 'var(--text-secondary)' }}
          />
          <Text size="1" style={{ color: highlighted ? 'var(--amber-11)' : 'var(--text-secondary)', lineHeight: '1.5' }}>
            {t('workspace.aiModels.roles.onboardingTip')}
          </Text>
        </Flex>
      </Card>
    );
  }

  // ── Settings variant (default) ─────────────────────────────────────────────
  return (
    <SettingsSection
      gap="2"
      title={t('workspace.aiModels.roles.sectionTitle')}
      description={t('workspace.aiModels.roles.sectionDescription')}
    >
      <SettingsItem
        icon={<IconTile icon="psychology" />}
        title={t('workspace.aiModels.roles.indexingRole')}
        description={t('workspace.aiModels.roles.indexingRoleDescription')}
      >
        {saving && <Spinner size={14} />}
        {loading ? <ShimmerBar width={190} height={32} radius="var(--radius-2)" /> : indexingSelect}
      </SettingsItem>
      {imageNotice}
    </SettingsSection>
  );
}
