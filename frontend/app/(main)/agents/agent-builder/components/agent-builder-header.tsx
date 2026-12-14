'use client';

import React, { useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  Avatar,
  Badge,
  Box,
  Flex,
  Text,
  TextField,
  Button,
  Switch,
  IconButton,
  Separator,
  Tooltip,
  DropdownMenu,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { PermissionLockIcon } from '@/config';
import { useTranslation } from 'react-i18next';
import type { AgentVersioning } from '../../types';
import { AgentVersionStatus } from './agent-version-status';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { userDisplayName } from '@/lib/utils/formatters';
import { useIsBelowDesktop, useIsMobile } from '@/lib/hooks/use-is-mobile';
import { touchTarget } from '@/app/components/ui/responsive';
import { ServiceAgentIdentityControl } from './service-agent-identity-control';

export function AgentBuilderHeader(props: {
  agentName: string;
  onAgentNameChange: (v: string) => void;
  /** Inline validation message for the name field (e.g. empty on save). */
  agentNameError?: string | null;
  agentNameInputRef?: React.RefObject<HTMLInputElement | null>;
  saving: boolean;
  /** Creates a new agent (which publishes its version 1). */
  onSave: () => void;
  /** Editing: keeps the edits a draft that chats do not run yet (OWD-14). */
  onSaveDraft?: () => void;
  /** Editing: asks to publish the edits as the next version. */
  onPublish?: () => void;
  onOpenVersions?: () => void;
  /** The agent's published versions; absent for a new agent or when they could not be read. */
  versioning?: AgentVersioning | null;
  /** Edits chats do not run yet, saved to the draft or only in the editor. */
  unpublished?: boolean;
  /**
   * Whether agents have versions here (ADR-OPS-08): only with the agent harness on for the org. Without them an edit
   * is saved as the agent chats run, behind one "Save changes", as in a release without the harness.
   */
  versioned?: boolean;
  /** Called when the back chevron is clicked; parent handles dirty-check logic. */
  onGoBack?: () => void;
  /** True when there are unsaved changes; disables the save button when false (edit mode only). */
  isDirty?: boolean;
  shareWithOrg: boolean;
  onShareWithOrgChange: (v: boolean) => void;
  /** When true, the flow and palette structure are read-only (e.g. existing agent with `can_edit` false). */
  isFlowStructureLocked: boolean;
  /** False when the opened agent exists and `can_edit` is false (save / convert disabled). */
  canPersist: boolean;
  /** True while deprecated tools remain on the flow canvas (blocks save). */
  saveBlockedByDeprecatedTools?: boolean;
  /** Any other reason save is blocked, shown as the save button's tooltip. */
  saveBlockedReason?: string;
  isServiceAccount: boolean;
  /** The service account this agent searches as, by `userId`; null means its creator. */
  serviceAccountUserId?: string | null;
  onServiceAccountUserIdChange?: (next: string | null) => void;
  editing: boolean;
  /** An existing agent is still loading or failed to load: name, share, convert and save are off. */
  loading?: boolean;
  /** Open service-account confirmation (create or convert). */
  onEnableServiceAccount?: () => void;
  serviceAccountPermissionDenied?: boolean;
  /**
   * The viewer may see which identity this service agent searches as, but not
   * change it. Separate from `serviceAccountPermissionDenied` because an owner
   * who is not an administrator may still convert an agent, and only an
   * administrator may choose the account it then searches as.
   */
  serviceAccountIdentityPermissionDenied?: boolean;
  /** When editing, show meatball → delete (opens confirmation in parent). */
  canDeleteAgent?: boolean;
  deletePermissionDenied?: boolean;
  onRequestDeleteAgent?: () => void;
  /** Editing: opens "Export configuration" (C4.08), for anyone who can open the agent. */
  onExport?: () => void;
  sharePermissionDenied?: boolean;
  /** MongoDB user ID from agent.createdBy — resolved via by-ids for display. */
  createdBy?: string | null;
  onShare?: () => void;
  hideShareControls?: boolean;
  /** The convert tooltip leaves out organization-wide sharing, for builds that share service agents with chosen people instead. */
  hideOrgAccess?: boolean;
  /** Extra settings rendered under the agent name. */
  nameFieldExtra?: React.ReactNode;
}) {
  const router = useRouter();
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isBelowDesktop = useIsBelowDesktop();
  const {
    agentName,
    onAgentNameChange,
    agentNameError = null,
    agentNameInputRef,
    saving,
    onSave,
    onSaveDraft,
    onPublish,
    onOpenVersions,
    versioning = null,
    unpublished = false,
    versioned = true,
    onGoBack,
    isDirty = true,
    shareWithOrg,
    onShareWithOrgChange,
    isFlowStructureLocked,
    canPersist,
    saveBlockedByDeprecatedTools = false,
    saveBlockedReason,
    isServiceAccount,
    serviceAccountUserId = null,
    onServiceAccountUserIdChange,
    editing,
    loading = false,
    onEnableServiceAccount,
    serviceAccountPermissionDenied = false,
    serviceAccountIdentityPermissionDenied = false,
    canDeleteAgent = false,
    deletePermissionDenied = false,
    onRequestDeleteAgent,
    onExport,
    createdBy = null,
    onShare,
    hideShareControls = false,
    hideOrgAccess = false,
    sharePermissionDenied = false,
    nameFieldExtra,
  } = props;

  const [agentMenuTriggerHovered, setAgentMenuTriggerHovered] = useState(false);
  const creator = useUserDirectoryEntry(createdBy);
  const creatorName = userDisplayName(creator);
  const creatorAvatarUrl = creator?.profilePicture;

  const showDeleteOption = Boolean(editing && canDeleteAgent && onRequestDeleteAgent);
  const showConvertOption = Boolean(!isServiceAccount && onEnableServiceAccount);
  const showExportOption = Boolean(editing && onExport);
  const convertLabel = editing
    ? t('agentBuilder.agentMenuConvertToServiceAgent')
    : t('agentBuilder.agentMenuCreateAsServiceAgent');
  // On phones the share control lives in the … menu; below desktop the service-agent action does too,
  // since the header row is too narrow for it beside the name field.
  const showShareInMenu = isMobile && !hideShareControls;
  const showConvertInMenu = isBelowDesktop && showConvertOption;
  const convertDisabled = saving || loading || serviceAccountPermissionDenied;
  const showAgentMenu = showDeleteOption || showExportOption || showShareInMenu || showConvertInMenu;

  return (
    <Flex
      align="center"
      justify="between"
      gap="3"
      wrap="wrap"
      px="4"
      py="3"
      style={{
        flexShrink: 0,
        borderBottom: '1px solid var(--gray-5)',
        background: 'var(--color-panel)',
        boxShadow: 'var(--shadow-1)',
      }}
    >
      <Flex align="center" gap="3" style={{ minWidth: 0, flex: 1 }}>
        <IconButton
          type="button"
          variant="ghost"
          color="gray"
          size="2"
          onClick={() => (onGoBack ? onGoBack() : router.push('/agents/'))}
          aria-label={t('agentBuilder.goBack')}
        >
          <MaterialIcon name="chevron_left" size={22} color="var(--olive-11)" />
        </IconButton>
        <Separator orientation="vertical" size="2" style={{ height: 28 }} />
        <Box style={isMobile ? { minWidth: 0, flex: 1 } : { flexShrink: 0 }}>
          <Text
            size="1"
            weight="medium"
            mb="1"
            style={{ color: 'var(--olive-11)', textTransform: 'uppercase', letterSpacing: '0.05em' }}
          >
            {t('agentBuilder.agentName')}
          </Text>
          <Flex align="center" gap="3" wrap="wrap">
            {/* A full row on a phone, so the version status wraps below instead of squeezing the field. */}
            <Box style={{ minWidth: 0, flexShrink: 0, maxWidth: '100%', flex: isMobile ? '1 0 100%' : undefined }}>
              <TextField.Root
                ref={agentNameInputRef}
                value={agentName}
                onChange={(e) => onAgentNameChange(e.target.value)}
                placeholder={t('agentBuilder.agentNamePlaceholder')}
                disabled={isFlowStructureLocked || loading}
                size="2"
                aria-invalid={agentNameError ? true : undefined}
                color={agentNameError ? 'red' : undefined}
                style={{ width: isMobile ? '100%' : 200, maxWidth: '100%' }}
              >
                <TextField.Slot side="left">
                  <MaterialIcon name="smart_toy" size={18} color="var(--olive-11)" />
                </TextField.Slot>
              </TextField.Root>
              {agentNameError ? (
                <Text size="1" mt="1" style={{ color: 'var(--red-11)' }}>
                  {agentNameError}
                </Text>
              ) : null}
              {nameFieldExtra}
              {creatorName ? (
                <Flex align="center" gap="1" mt="1">
                  <Text size="1" style={{ color: 'var(--olive-11)' }}>
                    {t('agentBuilder.createdBy')}
                  </Text>
                  <Avatar
                    size="1"
                    fallback={creatorName.charAt(0).toUpperCase()}
                    src={creatorAvatarUrl}
                    radius="full"
                    style={{ width: 16, height: 16, flexShrink: 0 }}
                  />
                  <Text
                    size="1"
                    style={{
                      color: 'var(--olive-11)',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                      maxWidth: 160,
                    }}
                  >
                    {creatorName}
                  </Text>
                </Flex>
              ) : null}
            </Box>
            {versioned ? (
              <AgentVersionStatus editing={editing} versioning={versioning} unpublished={unpublished} />
            ) : null}
            {isServiceAccount ? (
              <Tooltip content={t('agentBuilder.serviceAgentBadgeTooltip')}>
                <Badge
                  size="2"
                  color="jade"
                  variant="soft"
                  style={{
                    flexShrink: 0,
                    cursor: 'default',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    whiteSpace: 'nowrap',
                  }}
                >
                  <MaterialIcon name="admin_panel_settings" size={16} style={{ color: 'var(--accent-11)' }} />
                  {t('agentBuilder.serviceAgentBadge')}
                </Badge>
              </Tooltip>
            ) : null}
          </Flex>
        </Box>
      </Flex>
      <Flex align="center" gap="3" wrap="wrap" style={{ flexShrink: 0, maxWidth: '100%', marginLeft: 'auto' }}>
        {showAgentMenu ? (
          <DropdownMenu.Root modal={false}>
            <DropdownMenu.Trigger>
              <button
                type="button"
                aria-label={t('agentBuilder.agentActionsMenuAria')}
                onClick={(e) => e.stopPropagation()}
                onMouseEnter={() => setAgentMenuTriggerHovered(true)}
                onMouseLeave={() => setAgentMenuTriggerHovered(false)}
                className="touch-hit"
                style={{
                  appearance: 'none',
                  border: 'none',
                  background: agentMenuTriggerHovered ? 'var(--olive-5)' : 'transparent',
                  borderRadius: 'var(--radius-1)',
                  padding: 2,
                  minWidth: 32,
                  minHeight: 32,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  cursor: 'pointer',
                  flexShrink: 0,
                }}
              >
                <MaterialIcon name="more_horiz" size={18} color="var(--slate-11)" />
              </button>
            </DropdownMenu.Trigger>
            <DropdownMenu.Content side="bottom" align="end" sideOffset={4} style={{ minWidth: 140 }}>
              {showExportOption ? (
                <DropdownMenu.Item
                  onClick={(e) => {
                    e.stopPropagation();
                    onExport?.();
                  }}
                >
                  <Flex align="center" gap="2">
                    <MaterialIcon name="file_download" size={16} color="var(--slate-11)" />
                    <Text size="2">{t('agentTransfer.export.menuItem')}</Text>
                  </Flex>
                </DropdownMenu.Item>
              ) : null}
              {showConvertInMenu ? (
                <IconMenuItem
                  icon="admin_panel_settings"
                  textValue={convertLabel}
                  disabled={convertDisabled}
                  onClick={() => onEnableServiceAccount?.()}
                >
                  {convertLabel}
                  {serviceAccountPermissionDenied && <PermissionLockIcon />}
                </IconMenuItem>
              ) : null}
              {showShareInMenu && onShare ? (
                <IconMenuItem
                  icon="ios_share"
                  textValue={t('agentBuilder.share')}
                  disabled={sharePermissionDenied}
                  onClick={() => onShare()}
                >
                  {t('agentBuilder.share')}
                  {sharePermissionDenied && <PermissionLockIcon />}
                </IconMenuItem>
              ) : null}
              {showShareInMenu && !onShare ? (
                <DropdownMenu.CheckboxItem
                  checked={shareWithOrg || isServiceAccount}
                  onCheckedChange={onShareWithOrgChange}
                  disabled={isFlowStructureLocked || loading || isServiceAccount || sharePermissionDenied}
                >
                  <Flex align="center" gap="2">
                    <MaterialIcon name="groups" size={16} color="var(--text-secondary)" />
                    <Text size="2">{t('agentBuilder.shareWithOrg')}</Text>
                  </Flex>
                </DropdownMenu.CheckboxItem>
              ) : null}
              {showDeleteOption ? (
                <IconMenuItem
                  icon="delete"
                  textValue={t('chat.deleteAgent')}
                  color="red"
                  onClick={(e) => {
                    e.stopPropagation();
                    if (deletePermissionDenied) return;
                    onRequestDeleteAgent?.();
                  }}
                  disabled={deletePermissionDenied}
                >
                  {t('chat.deleteAgent')}
                  {deletePermissionDenied && <PermissionLockIcon />}
                </IconMenuItem>
              ) : null}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        ) : null}
        {!hideShareControls && !isMobile && (onShare ? (
          <Button
            variant="outline"
            size="2"
            disabled={sharePermissionDenied}
            onClick={() => {
              if (sharePermissionDenied) return;
              onShare();
            }}
            style={{ cursor: sharePermissionDenied ? 'not-allowed' : 'pointer' }}
          >
            <Flex align="center" gap="2">
              <MaterialIcon name="ios_share" size={16} />
              <Text size="2">{t('agentBuilder.share')}</Text>
              {sharePermissionDenied && <PermissionLockIcon />}
            </Flex>
          </Button>
        ) : (
          <Tooltip
            content={
              isServiceAccount
                ? t('agentBuilder.serviceAgentShareTooltip')
                : t('agentBuilder.shareWithOrgTooltip')
            }
          >
            {/* A label around the words and the switch: the words name the switch, and a click on them toggles it. */}
            <Flex
              asChild
              align="center"
              gap="2"
              px="2"
              py="1"
              style={{
                borderRadius: 'var(--radius-2)',
                border: '1px solid var(--gray-5)',
                background: 'var(--gray-2)',
              }}
            >
              <label>
                <MaterialIcon name="groups" size={18} color="var(--olive-11)" />
                <Text size="2" style={{ color: 'var(--olive-12)' }}>
                  {t('agentBuilder.shareWithOrg')}
                </Text>
                <Switch
                  checked={shareWithOrg || isServiceAccount}
                  onCheckedChange={onShareWithOrgChange}
                  disabled={isFlowStructureLocked || loading || isServiceAccount || sharePermissionDenied}
                />
              </label>
            </Flex>
          </Tooltip>
        ))}
        {isServiceAccount && onServiceAccountUserIdChange ? (
          <ServiceAgentIdentityControl
            value={serviceAccountUserId}
            onChange={onServiceAccountUserIdChange}
            disabled={isFlowStructureLocked || loading || saving}
            permissionDenied={
              serviceAccountPermissionDenied || serviceAccountIdentityPermissionDenied
            }
          />
        ) : null}
        {showConvertOption && !showConvertInMenu ? (
          <Tooltip
            content={
              editing
                ? t(hideOrgAccess ? 'agentBuilder.convertToServiceAgentTooltipNoOrg' : 'agentBuilder.convertToServiceAgentTooltip')
                : t(
                    hideOrgAccess
                      ? 'agentBuilder.convertToServiceAgentTooltipNewAgentNoOrg'
                      : 'agentBuilder.convertToServiceAgentTooltipNewAgent'
                  )
            }
          >
            <Button
              type="button"
              variant="soft"
              color="jade"
              size="2"
              disabled={convertDisabled}
              onClick={() => {
                if (serviceAccountPermissionDenied) return;
                onEnableServiceAccount?.();
              }}
              style={{ flexShrink: 0, whiteSpace: 'nowrap' }}
            >
              <Flex align="center" gap="2">
                <MaterialIcon name="admin_panel_settings" size={16} />
                {convertLabel}
                {serviceAccountPermissionDenied && <PermissionLockIcon />}
              </Flex>
            </Button>
          </Tooltip>
        ) : null}
        {(() => {
          const blocked = saveBlockedByDeprecatedTools || Boolean(saveBlockedReason);
          const blockedTooltip = saveBlockedByDeprecatedTools ? t('agentBuilder.removeDeprecatedTools') : saveBlockedReason;
          const withBlockedTooltip = (button: React.ReactElement, key: string) =>
            blocked ? (
              <Tooltip key={key} content={blockedTooltip}>
                <span style={{ display: 'inline-flex', cursor: 'not-allowed' }}>{button}</span>
              </Tooltip>
            ) : (
              <React.Fragment key={key}>{button}</React.Fragment>
            );

          if (!editing) {
            const createLabel = saving ? t('agentBuilder.saving') : t('agentBuilder.createAgent');
            return withBlockedTooltip(
              <Button
                size="2"
                onClick={onSave}
                disabled={saving || loading || !canPersist || blocked}
                aria-label={isMobile ? createLabel : undefined}
                style={isMobile ? touchTarget(true) : { minWidth: 132 }}
              >
                <Flex align="center" gap="2">
                  <MaterialIcon name={saving ? 'hourglass_empty' : 'save'} size={18} />
                  {isMobile ? null : createLabel}
                </Flex>
              </Button>,
              'create',
            );
          }

          if (!versioned) {
            const saveLabel = saving ? t('agentBuilder.saving') : t('agentBuilder.saveChanges');
            return withBlockedTooltip(
              <Button
                size="2"
                onClick={onSaveDraft}
                disabled={saving || loading || !canPersist || blocked || !isDirty}
                aria-label={isMobile ? saveLabel : undefined}
                style={isMobile ? touchTarget(true) : { minWidth: 132 }}
              >
                <Flex align="center" gap="2">
                  <MaterialIcon name={saving ? 'hourglass_empty' : 'save'} size={18} />
                  {isMobile ? null : saveLabel}
                </Flex>
              </Button>,
              'save',
            );
          }

          const canPublish = isDirty || Boolean(versioning?.unpublishedChanges);
          return (
            <>
              <Tooltip content={t('agentVersions.versionsTooltip')}>
                <Button type="button" variant="outline" color="gray" size="2" onClick={onOpenVersions}>
                  <Flex align="center" gap="2">
                    <MaterialIcon name="history" size={18} />
                    {t('agentVersions.versions')}
                  </Flex>
                </Button>
              </Tooltip>
              {withBlockedTooltip(
                <Button
                  type="button"
                  variant="soft"
                  size="2"
                  onClick={onSaveDraft}
                  disabled={saving || loading || !canPersist || blocked || !isDirty}
                  title={t('agentVersions.saveDraftTooltip')}
                >
                  <Flex align="center" gap="2">
                    <MaterialIcon name="save" size={18} />
                    {t('agentVersions.saveDraft')}
                  </Flex>
                </Button>,
                'draft',
              )}
              {withBlockedTooltip(
                <Button
                  type="button"
                  size="2"
                  onClick={onPublish}
                  disabled={saving || loading || !canPersist || blocked || !canPublish}
                  title={canPublish ? t('agentVersions.publishTooltip') : t('agentVersions.nothingToPublish')}
                  style={{ minWidth: 112 }}
                >
                  <Flex align="center" gap="2">
                    <MaterialIcon name={saving ? 'hourglass_empty' : 'publish'} size={18} />
                    {saving ? t('agentBuilder.saving') : t('agentVersions.publish')}
                  </Flex>
                </Button>,
                'publish',
              )}
            </>
          );
        })()}
      </Flex>
    </Flex>
  );
}
