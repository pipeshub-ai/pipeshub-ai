'use client';

import React from 'react';
import Image from 'next/image';
import { LoadingButton } from '@/app/components/ui/loading-button';

// ─── Types ────────────────────────────────────────────────────────────────────

export type AuthProviderType = 'sso' | 'google' | 'microsoft' | 'github';

const PROVIDER_CONFIG: Record<
  AuthProviderType,
  { label: string; icon: React.ReactNode }
> = {
  /** SSO has no logo — fallback label when `samlProviderName` is not provided. */
  sso: {
    label: 'Sign in with SSO',
    icon: null,
  },
  google: {
    label: 'Continue with Google',
    icon: (
      <Image
        src="/login-page-assets/providers/google-fill.svg"
        alt="Google"
        width={18}
        height={18}
      />
    ),
  },
  microsoft: {
    label: 'Continue with Microsoft',
    icon: (
      <Image
        src="/login-page-assets/providers/microsoft.svg"
        alt="Microsoft"
        width={18}
        height={18}
      />
    ),
  },
  github: {
    label: 'Continue with GitHub',
    icon: (
      <Image
        src="/icons/auth-config/github.svg"
        alt="GitHub"
        width={18}
        height={18}
      />
    ),
  },
};

// ─── Props ────────────────────────────────────────────────────────────────────

export interface ProviderButtonProps {
  provider: AuthProviderType;
  onClick: () => void;
  disabled?: boolean;
  loading?: boolean;
  /** Render as accent-filled primary button instead of outline. */
  primary?: boolean;
  /**
   * When `provider` is `sso`, IdP display name from initAuth (e.g. `authProviders.saml.samlPlatform` — "OKTA").
   * Renders as "Continue with {name}".
   */
  samlProviderName?: string;
}

/**
 * Reads SAML IdP label from initAuth `authProviders.saml` (`samlPlatform`).
 */
export function getSamlProviderNameFromAuthProviders(
  authProviders?: Record<string, unknown>,
): string | undefined {
  const saml = authProviders?.saml;
  if (!saml || typeof saml !== 'object') return undefined;
  const raw = (saml as Record<string, unknown>).samlPlatform;
  if (typeof raw !== 'string') return undefined;
  const t = raw.trim();
  return t || undefined;
}

// ─── Component ────────────────────────────────────────────────────────────────

/**
 * ProviderButton — a single configurable button for a sign-in provider,
 * showing its logo. SSO has none; its label uses `samlProviderName` when
 * provided ("Continue with OKTA"). Default style is outline; set `primary`
 * for accent-filled.
 */
export default function ProviderButton({
  provider,
  onClick,
  disabled = false,
  loading = false,
  primary = false,
  samlProviderName,
}: ProviderButtonProps) {
  const { icon, label: defaultLabel } = PROVIDER_CONFIG[provider];
  const label =
    provider === 'sso' && samlProviderName?.trim()
      ? `Continue with ${samlProviderName.trim()}`
      : defaultLabel;
  return (
    <LoadingButton
      type="button"
      size="3"
      variant={primary ? 'solid' : 'outline'}
      disabled={disabled}
      loading={loading}
      loadingLabel="Connecting…"
      style={{
        width: '100%',
        fontWeight: 500,
        ...(primary
          ? { backgroundColor: 'var(--accent-9)', color: 'white' }
          : { color: 'var(--gray-12)', borderColor: 'var(--gray-a6)' }),
      }}
      onClick={onClick}
    >
      {icon}
      {label}
    </LoadingButton>
  );
}
