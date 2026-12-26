'use client';

import React from 'react';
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
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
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
  /** A saved agent: opens a chat with it. */
  onOpenInChat?: () => void;
}) {
  const router = useRouter();
  const { t } = useTranslation();
  const isMobile = useIsMobile();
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
    onOpenInChat,
  } = props;

  const creator = useUserDirectoryEntry(createdBy);
  const creatorName = userDisplayName(creator);
  const creatorAvatarUrl = creator?.profilePicture;

  const showDeleteOption = Boolean(editing && canDeleteAgent && onRequestDeleteAgent);
  const showConvertOption = Boolean(!isServiceAccount && onEnableServiceAccount);
  const showExportOption = Boolean(editing && onExport);
  const convertLabel = editing
    ? t('agentBuilder.agentMenuConvertToServiceAgent')
    : t('agentBuilder.agentMenuCreateAsServiceAgent');
  // On phones the share control lives in the … menu. Converting to a service agent is a rare, one-way step:
  // it always lives there, so the header keeps one row of everyday actions.
  const showShareInMenu = isMobile && !hideShareControls;
  const showConvertInMenu = showConvertOption;
  const convertDisabled = saving || loading || serviceAccountPermissionDenied;
  const showAgentMenu = showDeleteOption || showExportOption || showShareInMenu || showConvertInMenu;

  const showMeta = Boolean(nameFieldExtra || creatorName);

  return (
    <Flex
      align="center"
      justify="between"
      gap="3"
      wrap="wrap"
      px="3"
      py="2"
      style={{
        flexShrink: 0,
        minHeight: 60,
        borderBottom: '1px solid var(--olive-4)',
        background: 'var(--color-panel)',
      }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
        <IconButton
          type="button"
          variant="ghost"
          color="gray"
          size="2"
          onClick={() => (onGoBack ? onGoBack() : router.push('/agents/'))}
          aria-label={t('agentBuilder.goBack')}
          style={{ margin: 0, flexShrink: 0 }}
        >
          <MaterialIcon name="arrow_back" size={20} color="var(--olive-11)" />
        </IconButton>
        {/* The name is the page title: no label above it; the meta line (handle, creator) sits under it. */}
        <Flex direction="column" gap="1" style={isMobile ? { minWidth: 0, flex: 1 } : { minWidth: 0 }}>
          <Flex align="center" gap="2" wrap="wrap">
            {/* A full row on a phone, so the version status wraps below instead of squeezing the field. */}
            <Box style={{ minWidth: 0, flexShrink: 0, maxWidth: '100%', flex: isMobile ? '1 0 100%' : undefined }}>
              <TextField.Root
                ref={agentNameInputRef}
                value={agentName}
                onChange={(e) => onAgentNameChange(e.target.value)}
                placeholder={t('agentBuilder.agentNamePlaceholder')}
                aria-label={t('agentBuilder.agentName')}
                disabled={isFlowStructureLocked || loading}
                size="2"
                aria-invalid={agentNameError ? true : undefined}
                color={agentNameError ? 'red' : undefined}
                className="agent-builder-name-field"
                style={{ width: isMobile ? '100%' : 240, maxWidth: '100%' }}
              />
              {agentNameError ? (
                <Text as="p" size="1" mt="1" style={{ color: 'var(--red-11)' }}>
                  {agentNameError}
                </Text>
              ) : null}
            </Box>
            {versioned ? (
              <AgentVersionStatus editing={editing} versioning={versioning} unpublished={unpublished} />
            ) : null}
            {isServiceAccount ? (
              <Tooltip content={t('agentBuilder.serviceAgentBadgeTooltip')}>
                <Badge
                  size="1"
                  color="jade"
                  variant="soft"
                  style={{
                    flexShrink: 0,
                    cursor: 'default',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 4,
                    whiteSpace: 'nowrap',
                  }}
                >
                  <MaterialIcon name="admin_panel_settings" size={14} style={{ color: 'var(--accent-11)' }} />
                  {t('agentBuilder.serviceAgentBadge')}
                </Badge>
              </Tooltip>
            ) : null}
          </Flex>
          {showMeta ? (
            <Flex align="center" gap="3" wrap="wrap" style={{ minWidth: 0, paddingLeft: 2 }}>
              {nameFieldExtra}
              {creatorName ? (
                <Flex align="center" gap="1" style={{ minWidth: 0 }}>
                  <Text size="1" style={{ color: 'var(--olive-11)', whiteSpace: 'nowrap' }}>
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
            </Flex>
          ) : null}
        </Flex>
      </Flex>
      <Flex align="center" gap="2" wrap="wrap" style={{ flexShrink: 0, maxWidth: '100%', marginLeft: 'auto' }}>
        {onOpenInChat ? (
          isMobile ? (
            <IconButton type="button" variant="soft" color="gray" size="2" aria-label={t('agentBuilder.openInChat')} onClick={onOpenInChat}>
              <MaterialIcon name="chat" size={18} />
            </IconButton>
          ) : (
            <Button type="button" variant="soft" color="gray" size="2" onClick={onOpenInChat}>
              <MaterialIcon name="chat" size={16} />
              {t('agentBuilder.openInChat')}
            </Button>
          )
        ) : null}
        {showAgentMenu ? (
          <DropdownMenu.Root modal={false}>
            <DropdownMenu.Trigger>
              <IconButton
                type="button"
                variant="soft"
                color="gray"
                size="2"
                aria-label={t('agentBuilder.agentActionsMenuAria')}
                onClick={(e) => e.stopPropagation()}
                className="touch-hit"
                style={{ flexShrink: 0 }}
              >
                <MaterialIcon name="more_horiz" size={18} />
              </IconButton>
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
                <Tooltip
                  side="left"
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
                  <IconMenuItem
                    icon="admin_panel_settings"
                    textValue={convertLabel}
                    disabled={convertDisabled}
                    onClick={() => {
                      // A disabled menu item can still receive a click; it must not open the confirmation.
                      if (convertDisabled) return;
                      onEnableServiceAccount?.();
                    }}
                  >
                    {convertLabel}
                    {serviceAccountPermissionDenied && <PermissionLockIcon />}
                  </IconMenuItem>
                </Tooltip>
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
        {!hideShareControls || (isServiceAccount && onServiceAccountUserIdChange) ? (
          <Separator orientation="vertical" size="1" style={{ height: 20, marginInline: 2 }} />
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
