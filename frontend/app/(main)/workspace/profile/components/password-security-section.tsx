'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Box, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsSection } from './settings-section';

// ========================================
// Types
// ========================================

export interface PasswordSecuritySectionProps {
  onChangePasswordClick: () => void;
  /** null while the status is loading; the action button is hidden until known */
  hasPassword: boolean | null;
  /** The status request failed; a retry button replaces the action button */
  statusFailed?: boolean;
  onRetryStatus?: () => void;
  /** Mails the link for setting a first password */
  onSetPasswordClick: () => void;
}

// ========================================
// Component
// ========================================

export function PasswordSecuritySection({
  onChangePasswordClick,
  hasPassword,
  statusFailed,
  onRetryStatus,
  onSetPasswordClick,
}: PasswordSecuritySectionProps) {
  const { t } = useTranslation();

  return (
    <SettingsSection title={t('workspace.profile.passwordSecurity.title')}>
      <Flex align="center" justify="between" style={{ width: '100%' }}>

        {/* Left: icon + label + description */}
        <Flex align="center" gap="3">
          <Flex
            align="center"
            justify="center"
            style={{
              width: 36,
              height: 36,
              borderRadius: 'var(--radius-2)',
              backgroundColor: 'var(--fill-hover)',
              flexShrink: 0,
            }}
          >
            <MaterialIcon name="lock" size={18} color="var(--text-secondary)" />
          </Flex>
          <Box>
            <Text
              size="2"
              weight="medium"
              style={{ color: 'var(--text-primary)', display: 'block' }}
            >
              {t('workspace.profile.passwordSecurity.accountPassword')}
            </Text>
            {hasPassword === false && (
              <Text
                size="1"
                style={{
                  color: 'var(--text-secondary)',
                  display: 'block',
                  marginTop: 2,
                }}
              >
                {t('workspace.profile.passwordSecurity.setPasswordDescription')}
              </Text>
            )}
          </Box>
        </Flex>

        {hasPassword === null && statusFailed && (
          <Button intent="secondary" type="button" onClick={onRetryStatus}>
            {t('message.tryAgain')}
          </Button>
        )}
        {hasPassword !== null && (
        <Button
          intent="secondary"
          type="button"
          onClick={hasPassword ? onChangePasswordClick : onSetPasswordClick}
        >
          {t(
            hasPassword
              ? 'workspace.profile.passwordSecurity.changePassword'
              : 'workspace.profile.passwordSecurity.setPassword'
          )}
        </Button>
        )}

      </Flex>
    </SettingsSection>
  );
}
