'use client';

import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

export interface ConsentWorkspaceProps {
  /** The workspace the connection is for, as the server named it. */
  name?: string;
  /** Whether the app registered itself, so no workspace owns it. */
  canChoose: boolean;
  /** The consent page's own path and query, to come back to after a sign-in. */
  returnTo: string;
  /** The tab is now signed in to another workspace the person picked. */
  onChosen: () => void;
  disabled: boolean;
}

/** Names the workspace being connected. An account here has one, so there is nothing to pick. */
export function ConsentWorkspace({ name }: ConsentWorkspaceProps) {
  const { t } = useTranslation();
  if (!name) return null;
  return (
    <Text as="div" size="2" color="gray">
      {t('oauthConsent.workspace', { name })}
    </Text>
  );
}
