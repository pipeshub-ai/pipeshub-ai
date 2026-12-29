'use client';

import React, { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { Switch, Text, Tooltip } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { IconTile } from '@/app/components/ui/icon-tile';
import { SettingsItem } from '../../components/settings-section';
import type { AuthMethodMeta, AuthMethodState, ConfigurableMethod, ConfigStatus } from '../types';

// ========================================
// Types
// ========================================

interface AuthMethodRowProps {
  meta: AuthMethodMeta;
  state: AuthMethodState;
  isEditing: boolean;
  configStatus: ConfigStatus;
  smtpConfigured: boolean;
  onToggle: (type: string) => void;
  onConfigure: (type: ConfigurableMethod) => void;
}

// ========================================
// Component
// ========================================

export function AuthMethodRow({
  meta,
  state,
  isEditing,
  configStatus,
  smtpConfigured,
  onToggle,
  onConfigure,
}: AuthMethodRowProps) {
  const { t } = useTranslation();
  const canHover = useCanHover();
  const switchId = useId();
  const isConfigurable = meta.configurable;
  const isConfigured = isConfigurable
    ? configStatus[state.type as keyof ConfigStatus] ?? false
    : true;

  // ── Derive disabled state ────────────────────────────────
  let toggleDisabled = !isEditing;
  let disabledReason = '';

  // A method that is on can always be turned off, even when it can't work any more.
  if (isEditing && !state.enabled) {
    if (meta.requiresSmtp && !smtpConfigured) {
      toggleDisabled = true;
      disabledReason = t('workspace.authentication.disabledReasons.requiresSmtp');
    } else if (isConfigurable && !isConfigured) {
      toggleDisabled = true;
      disabledReason = t('workspace.authentication.disabledReasons.notConfigured');
    }
  }

  // Not the `disabled` prop: a method that is on keeps its colour while the page is not being edited.
  const toggle = (
    <Switch
      id={switchId}
      checked={state.enabled}
      onCheckedChange={toggleDisabled ? undefined : () => onToggle(state.type)}
      style={toggleDisabled ? { pointerEvents: 'none' } : undefined}
      {...(toggleDisabled && { tabIndex: -1, 'aria-disabled': true })}
    />
  );

  return (
    <SettingsItem
      icon={
        meta.iconType === 'image' ? (
          <IconTile>
            <img src={meta.icon} alt="" style={{ width: 16, height: 16, objectFit: 'contain' }} />
          </IconTile>
        ) : (
          <IconTile icon={meta.icon} />
        )
      }
      title={meta.label}
      htmlFor={switchId}
      description={
        <>
          {meta.description}
          {disabledReason && !canHover && (
            <Text as="div" size="1" mt="1">
              {disabledReason}
            </Text>
          )}
        </>
      }
    >
      {isConfigurable && (
        <Badge tone={isConfigured ? 'success' : 'neutral'}>
          {isConfigured
            ? t('workspace.authentication.badges.configured')
            : t('workspace.authentication.badges.notConfigured')}
        </Badge>
      )}
      {isConfigurable && (
        <IconButton
          icon="settings"
          size="md"
          tooltip={t('workspace.authentication.configure')}
          aria-label={`${t('workspace.authentication.configure')}: ${meta.label}`}
          onClick={() => onConfigure(state.type as ConfigurableMethod)}
        />
      )}
      {disabledReason ? (
        <Tooltip content={disabledReason}>
          <span style={{ display: 'inline-flex', alignItems: 'center' }}>{toggle}</span>
        </Tooltip>
      ) : (
        toggle
      )}
    </SettingsItem>
  );
}
