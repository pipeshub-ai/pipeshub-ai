'use client';

import { overlayWidth } from '@/app/components/ui/responsive';
import React, { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Dialog,
  Flex,
  Text,
  Button,
  Box,
  TextField,
  Spinner,
} from '@radix-ui/themes';
import { DialogHeading } from '@/app/components/ui/dialog-heading';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { ProfileApi, getUserIdFromToken, getUserEmailFromToken } from '@/app/(main)/workspace/profile/api';

// ========================================
// Types
// ========================================

export interface FullNameDialogProps {
  /** Controls visibility — set to true when user has no fullName */
  open: boolean;
  /** Called with the saved fullName so the parent can update the store */
  onSuccess: (fullName: string) => void;
}

// ========================================
// Component
// ========================================

/**
 * FullNameDialog — blocking modal that requires the user to set their full name
 * before continuing. It cannot be dismissed without saving a valid name.
 */
export function FullNameDialog({ open, onSuccess }: FullNameDialogProps) {
  const { t } = useTranslation();
  const inputId = useId();
  const errorId = useId();
  const [fullName, setFullName] = useState('');
  const [error, setError] = useState<string | undefined>(undefined);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // ── Shared dialog content style (matches the project-wide dialog pattern) ──

  const contentStyle: React.CSSProperties = {
    width: overlayWidth(480),
    padding: 'var(--space-5)',
    backgroundColor: 'var(--color-panel-solid)',
    borderRadius: 'var(--radius-5)',
    border: '1px solid var(--olive-a3)',
    boxShadow:
      '0 16px 36px -20px rgba(0, 6, 46, 0.2), 0 16px 64px rgba(0, 0, 85, 0.02), 0 12px 60px rgba(0, 0, 0, 0.15)',
    zIndex: 1000,
    overflow: 'hidden',
  };

  // ── Handlers ─────────────────────────────────────────────────────────────

  const handleSubmit = async () => {
    const trimmed = fullName.trim();
    if (!trimmed) {
      setError(t('fullNameDialog.required'));
      return;
    }
    if (trimmed.length < 2) {
      setError(t('fullNameDialog.tooShort'));
      return;
    }

    setIsSubmitting(true);
    setError(undefined);

    try {
      const userId = getUserIdFromToken();
      const email = getUserEmailFromToken();

      if (!userId) {
        setError(t('fullNameDialog.noUser'));
        return;
      }

      await ProfileApi.updateUser(userId, {
        fullName: trimmed,
        ...(email ? { email } : {}),
      });

      onSuccess(trimmed);
    } catch (err) {
      // The server's reason when it wrote one for a reader (a name it refused), else the generic line.
      setError(isProcessedError(err) ? getUserFacingErrorMessage(err, t('fullNameDialog.saveFailed')) : t('fullNameDialog.saveFailed'));
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !isSubmitting) {
      void handleSubmit();
    }
  };

  // Intentionally prevent closing: onOpenChange is a no-op so Escape / outside
  // clicks cannot dismiss the dialog until the name is saved.
  const handleOpenChange = () => {};

  // ── Render ───────────────────────────────────────────────────────────────

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      {/* Dark overlay — no onClick so the user cannot dismiss by clicking outside */}
      {open && (
        <Box
          style={{
            position: 'fixed',
            inset: 0,
            backgroundColor: 'rgba(28, 32, 36, 0.5)',
            zIndex: 999,
            cursor: 'default',
          }}
        />
      )}

      <Dialog.Content style={contentStyle}>
        <Flex direction="column" gap="4">
          <DialogHeading title={t('fullNameDialog.title')} description={t('fullNameDialog.description')} />

          {/* Full name input */}
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={inputId} size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('fullNameDialog.label')}
            </Text>
            <TextField.Root
              id={inputId}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              placeholder={t('fullNameDialog.placeholder')}
              value={fullName}
              onChange={(e) => {
                setFullName(e.target.value);
                if (error) setError(undefined);
              }}
              onKeyDown={handleKeyDown}
              color={error ? 'red' : undefined}
              disabled={isSubmitting}
              autoFocus
            />
            {error && (
              <Text id={errorId} role="alert" size="1" style={{ color: 'var(--red-a11)' }}>
                {error}
              </Text>
            )}
          </Flex>

          {/* Submit button */}
          <Flex justify="end" style={{ marginTop: 'var(--space-1)' }}>
            <Button
              variant="solid"
              size="2"
              type="button"
              onClick={() => void handleSubmit()}
              disabled={isSubmitting || !fullName.trim()}
              style={{ cursor: isSubmitting ? 'not-allowed' : 'pointer', minWidth: 120 }}
            >
              {isSubmitting ? (
                <Flex align="center" gap="2">
                  <Spinner size="1" />
                  <span>{t('common.saving')}</span>
                </Flex>
              ) : (
                t('fullNameDialog.submit')
              )}
            </Button>
          </Flex>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
