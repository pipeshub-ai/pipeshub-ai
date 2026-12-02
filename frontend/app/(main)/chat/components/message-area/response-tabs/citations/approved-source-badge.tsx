'use client';

import type React from 'react';
import { Badge, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

interface ApprovedSourceBadgeProps {
  /** The citation's page is from a site the web access gate marks approved. */
  approved?: boolean;
  style?: React.CSSProperties;
}

/**
 * "Org-approved" label for a web page from a site the organization marked approved.
 *
 * It describes the org's policy, not the page: the wording never claims the content is
 * verified or correct. Renders nothing for any other source.
 */
export function ApprovedSourceBadge({ approved, style }: ApprovedSourceBadgeProps) {
  const { t } = useTranslation();
  if (!approved) return null;
  return (
    <Tooltip content={t('chat.orgApprovedTooltip')}>
      <Badge size="1" variant="soft" color="jade" style={{ flexShrink: 0, ...style }} data-testid="approved-source-badge">
        {t('chat.orgApproved')}
      </Badge>
    </Tooltip>
  );
}
