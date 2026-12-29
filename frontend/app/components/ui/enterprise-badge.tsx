'use client';

import type { ReactNode } from 'react';
import { Flex, Link as RadixLink, Text, Tooltip } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { useTranslation } from 'react-i18next';
import { Link } from '@/lib/navigation';
import { IconTile } from '@/app/components/ui/icon-tile';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';
import { ENTERPRISE_OVERVIEW_ROUTE } from '@/lib/constants/enterprise';

/**
 * Which plans have a locked feature. Required on every lock, so each one says it on purpose:
 * Business has some features too (`inPro` in `workspace/enterprise/enterprise-overview.ts`, read by `planOf`).
 */
export type AvailableIn = 'enterprise' | 'business';

export interface EnterpriseBadgeProps {
  availableIn: AvailableIn;
  /** Overrides the default tooltip copy (`common.enterprise.tooltip` or `tooltipBusiness`). */
  tooltip?: string;
}

/**
 * "Available in Enterprise" (or "in Business and Enterprise") tag for a locked feature, shown where the
 * feature would be. A text label, like `BetaBadge`; never place it inside a `<button>`.
 */
export function EnterpriseBadge({ availableIn, tooltip }: EnterpriseBadgeProps) {
  const { t } = useTranslation();
  const show = useEnterprisePrompt();

  if (!show) return null;

  return (
    <Tooltip content={tooltip ?? t(availableIn === 'business' ? 'common.enterprise.tooltipBusiness' : 'common.enterprise.tooltip')}>
      <Badge icon="workspace_premium">
        {t(availableIn === 'business' ? 'common.enterprise.labelBusiness' : 'common.enterprise.label')}
      </Badge>
    </Tooltip>
  );
}

export interface EnterpriseFeatureNoticeProps {
  /** `null` shows no plan: the installation has the right one, and something else turned the feature off. */
  availableIn: AvailableIn | null;
  /** What the feature is, e.g. "Organization approval rules". */
  title: string;
  /** One line on what it does. */
  description: string;
  /** Next step under the description. Defaults to a link to the plans page; `null` shows none. */
  action?: ReactNode;
}

/** A section-sized stand-in for an Enterprise Edition feature: what it is, and where it is available. */
export function EnterpriseFeatureNotice({ availableIn, title, description, action }: EnterpriseFeatureNoticeProps) {
  const { t } = useTranslation();
  const show = useEnterprisePrompt();
  const nextStep =
    action === undefined ? (
      <RadixLink asChild size="1" weight="medium" style={{ alignSelf: 'flex-start' }}>
        <Link href={`${ENTERPRISE_OVERVIEW_ROUTE}/`} className="touch-hit">
          {t(availableIn === 'business' ? 'workspace.enterprise.seePlans' : 'workspace.enterprise.seeWhatsInEnterprise')}
        </Link>
      </RadixLink>
    ) : (
      action
    );

  if (!show) return null;

  return (
    <Flex
      align="start"
      gap="3"
      data-testid="enterprise-feature-notice"
      style={{
        padding: 'var(--space-3)',
        border: '1px dashed var(--gray-a6)',
        borderRadius: 'var(--radius-4)',
        backgroundColor: 'var(--gray-a2)',
      }}
    >
      <IconTile icon="workspace_premium" />
      <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
        <Flex align="center" gap="2" wrap="wrap">
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {title}
          </Text>
          {availableIn && <EnterpriseBadge availableIn={availableIn} />}
        </Flex>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {description}
        </Text>
        {nextStep}
      </Flex>
    </Flex>
  );
}
