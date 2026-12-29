'use client';

import { rejectedTime } from '@/app/(main)/chat/connect-cards';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Avatar, Flex, Separator, Text } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Card } from '@/app/components/ui/card';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { isPersonalToolset, type BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { formatRelativeTime, shortUserName } from '@/lib/utils/formatters';
import { isNoneAuthType, isOAuthType } from '@/app/(main)/workspace/connectors/utils/auth-helpers';
import { ToolsetToolRulesDialog } from '@/config';
import { ToolsetToolRulesDialog as OwnToolRulesDialog } from './toolset-tool-rules-dialog';

export interface ToolsetInstanceRowCardProps {
  /** Team = admin catalog (org instances); personal = per-user credentials. */
  scope: 'team' | 'personal';
  instance: BuilderSidebarToolset;
  onAuthenticate: () => void;
  onConfigure: () => void;
  /** Admin workspace: open manage OAuth / delete panel. */
  onManage?: () => void;
}

export function ToolsetInstanceRowCard({
  scope,
  instance,
  onAuthenticate,
  onConfigure,
  onManage,
}: ToolsetInstanceRowCardProps) {
  const { t } = useTranslation();
  /** Org instance label — primary in per-instance lists (type detail / admin instances). */
  const primaryTitle =
    (instance.instanceName || '').trim() || instance.displayName || instance.toolsetType || '';
  /** Integration / toolset name for subtitle when it differs from the instance name. */
  const integrationSubtitle = (instance.displayName || instance.toolsetType || '').trim();
  const ok = instance.isAuthenticated;
  const authTypeUpper = (instance.authType || 'NONE').toUpperCase();
  /**
   * End-user sign-in (personal) or org OAuth on the team list. Team + non-OAuth is configured in Manage only
   * (same predicate drives the amber badge and the Authenticate button).
   */
  const showUserAuthFlow =
    !ok &&
    !isNoneAuthType(authTypeUpper) &&
    (isOAuthType(authTypeUpper) || scope === 'personal');

  const enabledBy = useUserDirectoryEntry(instance.createdBy);
  const enabledByName = shortUserName(enabledBy?.name);
  const [toolRulesOpen, setToolRulesOpen] = useState(false);
  // A personal action's rules are its owner's in every edition; an org action's editor is the edition's.
  const RulesDialog = isPersonalToolset(instance) ? OwnToolRulesDialog : ToolsetToolRulesDialog;

  const ts = instance.updatedAtTimestamp ?? instance.createdAtTimestamp;
  const when = ts ? formatRelativeTime(ts) : '';

  const toolTags = (instance.tools || []).map((x) => x.name).filter(Boolean);

  return (
    <Card padding="none">
      {/* Wraps on a narrow screen: the status and buttons move under the name instead of squeezing it out. */}
      <Flex align="center" gap="3" wrap="wrap" style={{ padding: 16, minWidth: 0, rowGap: 'var(--space-3)' }}>
        <IconTile>
          {instance.toolsetType || instance.name ? (
            <ConnectorIcon type={instance.toolsetType || instance.name} size={20} />
          ) : (
            <MaterialIcon name="bolt" size={18} />
          )}
        </IconTile>
        <Flex direction="column" gap="1" style={{ flex: '1 1 10rem', minWidth: 0 }}>
          <Flex align="center" gap="2" style={{ minWidth: 0 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }} truncate>
              {primaryTitle}
            </Text>
            {isPersonalToolset(instance) ? (
              <Badge style={{ flexShrink: 0 }}>
                {t('workspace.actions.personal.yours')}
              </Badge>
            ) : null}
          </Flex>
          {integrationSubtitle && integrationSubtitle.toLowerCase() !== primaryTitle.toLowerCase() ? (
            <Text size="1" color="gray" truncate>
              {integrationSubtitle}
            </Text>
          ) : null}
          {!ok && instance.deauthReason === 'sign_in_rejected' ? (
            <Text size="1" style={{ color: 'var(--amber-11)' }} data-testid="toolset-sign-in-rejected">
              {instance.deauthAt
                ? t('workspace.actions.instanceCard.signInRejectedAt', {
                    item: integrationSubtitle || primaryTitle,
                    time: rejectedTime(new Date(instance.deauthAt).toISOString()),
                  })
                : t('workspace.actions.instanceCard.signInRejected', { item: integrationSubtitle || primaryTitle })}
            </Text>
          ) : null}
        </Flex>
        <Flex
          align="center"
          gap="3"
          wrap="wrap"
          justify="end"
          style={{ marginLeft: 'auto', maxWidth: '100%', rowGap: 'var(--space-2)' }}
        >
          {showUserAuthFlow ? (
            <Badge tone="warning" icon="vpn_key">
              {t('workspace.actions.instanceCard.badgeAuthNeeded')}
            </Badge>
          ) : ok ? (
            <Badge tone="success" dot>
              {t('workspace.actions.instanceCard.badgeAuthenticated')}
            </Badge>
          ) : null}
          {showUserAuthFlow ? (
            <Button intent="secondary" onClick={onAuthenticate}>
              {t('workspace.actions.instanceCard.authenticateCta')}
            </Button>
          ) : null}
          {/* On the team page Manage holds the sign-in too; a personal action keeps both. */}
          {ok && (!onManage || scope === 'personal') ? (
            <Button intent="secondary" onClick={onConfigure}>
              {t('workspace.actions.instanceCard.configureCta')}
            </Button>
          ) : null}
          {onManage ? (
            <IconButton
              intent="secondary"
              size="md"
              type="button"
              aria-label={t('workspace.actions.instanceCard.manage')}
              icon="settings"
              tooltip
              onClick={onManage}
            />
          ) : null}
        </Flex>
      </Flex>

      {toolTags.length > 0 ? (
        <>
          <Separator size="4" m="0" />
          <Flex direction="column" gap="2" px="4" py="3">
            <Flex align="center" justify="between" gap="3" wrap="wrap">
              <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.actions.instanceCard.availableActionsLabel')}
              </Text>
              {/* On the team page they're in Manage. */}
              {scope === 'personal' && instance.instanceId ? (
                <Button intent="quiet" size="sm" icon="rule" type="button" onClick={() => setToolRulesOpen(true)}>
                  {t('workspace.actions.toolRules.open')}
                </Button>
              ) : null}
            </Flex>
            <Flex gap="2" wrap="wrap">
              {toolTags.map((tag) => (
                <Badge key={tag}>
                  {tag}
                </Badge>
              ))}
            </Flex>
          </Flex>
        </>
      ) : null}

      {enabledByName ? (
        <>
          <Separator size="4" m="0" />
          <Flex align="center" gap="3" px="4" py="3">
            <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
              {t('workspace.actions.instanceCard.enabledByLabel')}
            </Text>
            <Flex align="center" gap="2">
              <Avatar
                size="1"
                src={enabledBy?.profilePicture}
                fallback={enabledByName?.[0] ?? '?'}
                radius="full"
              />
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {enabledByName}
              </Text>
              {when ? (
                <Text size="1" color="gray">
                  {when}
                </Text>
              ) : null}
            </Flex>
          </Flex>
        </>
      ) : null}

      {scope === 'personal' && instance.instanceId ? (
        <RulesDialog
          open={toolRulesOpen}
          onOpenChange={setToolRulesOpen}
          instanceId={instance.instanceId}
          instanceName={primaryTitle}
          toolsetType={instance.toolsetType || instance.name}
          personal={isPersonalToolset(instance)}
        />
      ) : null}
    </Card>
  );
}
