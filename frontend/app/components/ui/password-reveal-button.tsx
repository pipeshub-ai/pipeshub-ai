'use client';

import { IconButton } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from './MaterialIcon';

interface PasswordRevealButtonProps {
  /** Whether the secret is currently readable. */
  shown: boolean;
  onToggle: () => void;
  disabled?: boolean;
  showLabel?: string;
  hideLabel?: string;
}

/**
 * The eye at the end of a secret field (put it in a `TextField.Slot side="right"`).
 * One look everywhere: a ghost icon button with a hover tint, a 16px icon, a real
 * button for the keyboard and screen readers, and a tap area that grows on touch.
 * The icon names the action: an eye reveals, a crossed eye hides.
 */
export function PasswordRevealButton({ shown, onToggle, disabled, showLabel, hideLabel }: PasswordRevealButtonProps) {
  const { t } = useTranslation();
  const label = shown ? (hideLabel ?? t('auth.common.hidePassword')) : (showLabel ?? t('auth.common.showPassword'));
  return (
    <IconButton
      type="button"
      className="touch-hit"
      variant="ghost"
      color="gray"
      size="1"
      disabled={disabled}
      aria-label={label}
      aria-pressed={shown}
      onClick={onToggle}
      style={{ cursor: disabled ? 'default' : 'pointer', margin: 0 }}
    >
      <MaterialIcon name={shown ? 'visibility_off' : 'visibility'} size={16} color="var(--gray-11)" />
    </IconButton>
  );
}
