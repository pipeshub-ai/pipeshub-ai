'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';

/** Which connection the credentials are for: its mark, name and kind. */
export function CredentialsSubject({
  mark,
  name,
  subtitle,
  badges,
}: {
  mark: React.ReactNode;
  name: string;
  subtitle?: string | null;
  badges: string[];
}) {
  return (
    <Flex align="center" gap="3" style={{ minWidth: 0 }}>
      {mark}
      <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
        <Text size="3" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
          {name}
        </Text>
        {subtitle ? (
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {subtitle}
          </Text>
        ) : null}
        <Flex gap="2" wrap="wrap">
          {badges.map((badge) => (
            <Badge key={badge}>{badge}</Badge>
          ))}
        </Flex>
      </Flex>
    </Flex>
  );
}

const TOOLS_SHOWN = 12;

/** The tools the connection gives, the first twelve until the rest are asked for. */
export function CredentialsTools({ names }: { names: string[] }) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  if (names.length === 0) return null;
  return (
    <Flex direction="column" gap="2">
      <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
        {t('agentBuilder.availableToolsHeading', { count: names.length })}
      </Text>
      <Flex gap="2" wrap="wrap" align="center">
        {(expanded ? names : names.slice(0, TOOLS_SHOWN)).map((name) => (
          <Badge key={name}>{name}</Badge>
        ))}
        {names.length > TOOLS_SHOWN ? (
          <Button intent="link" size="sm" type="button" aria-expanded={expanded} onClick={() => setExpanded((v) => !v)}>
            {expanded ? t('agentBuilder.showFewerTools') : t('agentBuilder.moreItems', { count: names.length - TOOLS_SHOWN })}
          </Button>
        ) : null}
      </Flex>
    </Flex>
  );
}

/** Remove at the start, then close and the one primary action at the end. */
export function CredentialsActions({
  authenticated,
  oauth,
  hasPrimary,
  primaryDisabled = false,
  saving,
  authenticating,
  busy,
  closeDisabled,
  onSave,
  onConnect,
  onRemove,
  onClose,
}: {
  authenticated: boolean;
  oauth: boolean;
  /** False when there is nothing to fill in or sign in to. */
  hasPrimary: boolean;
  primaryDisabled?: boolean;
  saving: boolean;
  authenticating: boolean;
  busy: boolean;
  closeDisabled: boolean;
  onSave: () => void;
  onConnect: () => void;
  onRemove: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  return (
    <>
      {hasPrimary && authenticated ? (
        <Button intent="dangerQuiet" type="button" onClick={onRemove} disabled={busy} style={{ marginInlineEnd: 'auto' }}>
          {oauth ? t('agentBuilder.disconnectOAuth') : t('agentBuilder.removeCredentials')}
        </Button>
      ) : null}
      <Button intent="secondary" type="button" onClick={onClose} disabled={closeDisabled}>
        {authenticated || !hasPrimary ? t('common.close') : t('action.cancel')}
      </Button>
      {!hasPrimary ? null : oauth ? (
        <Button
          type="button"
          onClick={onConnect}
          disabled={busy}
          loading={authenticating}
          loadingLabel={t('agentBuilder.waitingOAuth')}
        >
          {authenticated ? t('agentBuilder.reconnectOAuth') : t('agentBuilder.authenticateOAuth')}
        </Button>
      ) : (
        <Button
          type="button"
          onClick={onSave}
          disabled={primaryDisabled || busy}
          loading={saving}
          loadingLabel={t('agentBuilder.savingCredentials')}
        >
          {authenticated ? t('agentBuilder.updateCredentials') : t('agentBuilder.saveCredentials')}
        </Button>
      )}
    </>
  );
}
