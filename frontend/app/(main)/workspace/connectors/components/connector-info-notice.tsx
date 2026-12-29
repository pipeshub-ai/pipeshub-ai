'use client';

import React from 'react';
import Link from 'next/link';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { personalConnectorHref } from '../utils/admin-access-helpers';

const INFO_LINK: React.CSSProperties = { color: 'var(--accent-11)', textDecoration: 'underline' };

/** What to know before setting a connector up, with the page that explains it and the personal connector to use instead. */
export function ConnectorInfoNotice({
  text,
  emailVisibilityDocUrl,
  personalConnectorType,
}: {
  text: string;
  emailVisibilityDocUrl: string | null;
  personalConnectorType: string | null;
}) {
  const { t } = useTranslation();
  return (
    <Notice>
      <Flex direction="column" gap="2" align="start">
        <span style={{ whiteSpace: 'pre-wrap' }}>{text}</span>
        {emailVisibilityDocUrl && (
          <a href={emailVisibilityDocUrl} target="_blank" rel="noopener noreferrer" style={INFO_LINK}>
            {t('workspace.connectors.emailVisibilityDocLink')}
          </a>
        )}
        {personalConnectorType && (
          <Link href={personalConnectorHref(personalConnectorType)} style={INFO_LINK}>
            {t('workspace.connectors.personalConnectorLink', { name: personalConnectorType })}
          </Link>
        )}
      </Flex>
    </Notice>
  );
}
