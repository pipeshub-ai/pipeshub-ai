'use client';

import { useId } from 'react';
import { Link } from '@/lib/navigation';
import { useTranslation } from 'react-i18next';
import { Flex, Heading, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { ENTERPRISE_OVERVIEW_ROUTE, enterpriseContactUrl } from '@/lib/constants/enterprise';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsPageContainer } from './settings-page-container';
import { SettingsPageHeader } from './settings-page-header';
import { EnterpriseGlimpse, type Glimpse } from './enterprise-glimpse';
import { useEnterpriseAdminGate } from './use-enterprise-admin-gate';

export interface EnterprisePlaceholderPageProps {
  /** Which Enterprise page this is, as named in the contact link's tags. */
  feature: string;
  /** The page's own title, as the Enterprise Edition names it. */
  title: string;
  subtitle?: string;
  /** What is available in the Enterprise Edition. */
  heading: string;
  /** One line on what the feature does. */
  message: string;
  /** What the feature gives an admin, a few short lines. */
  benefits: string[];
  /** Other Enterprise pages worth a look. */
  related: { label: string; href: string }[];
  /** A blurred look at the real page, fading into the message. */
  glimpse: Glimpse;
}

/**
 * Stand-in for a settings page that only the Enterprise Edition has, so sidebar links and
 * bookmarks land on an explanation instead of a 404: a blurred glimpse of the real page, running
 * out into a message laid out like `EntityEmptyState`, so it reads as part of the product.
 */
export function EnterprisePlaceholderPage({
  feature,
  title,
  subtitle,
  heading,
  message,
  benefits,
  related,
  glimpse,
}: EnterprisePlaceholderPageProps) {
  const { t } = useTranslation();
  const benefitsTitleId = useId();
  const isMobile = useIsMobile();
  const isAdmin = useEnterpriseAdminGate();

  if (!isAdmin) {
    return null;
  }

  return (
    <SettingsPageContainer>
      <SettingsPageHeader title={title} subtitle={subtitle} />

      <EnterpriseGlimpse glimpse={glimpse} height={isMobile ? 180 : 220} />

      {/* Starts inside the glimpse's fade, so the page reads as running out into the message. */}
      <Flex
        direction="column"
        align="center"
        gap="4"
        style={{
          position: 'relative',
          marginTop: isMobile ? -48 : -72,
          paddingTop: 'var(--space-6)',
        }}
      >
        <IconTile icon="workspace_premium" tone="accent" size="lg" />

        <Flex direction="column" align="center" gap="2" style={{ maxWidth: '420px', textAlign: 'center' }}>
          <Heading size="3" weight="medium" style={{ color: 'var(--text-primary)', textWrap: 'balance' }}>
            {heading}
          </Heading>
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {message}
          </Text>
        </Flex>

        {benefits.length > 0 && (
          <Card style={{ width: '100%', maxWidth: 440 }}>
            <Text id={benefitsTitleId} as="div" size="1" weight="medium" mb="3" style={{ color: 'var(--text-secondary)' }}>
              {t('workspace.enterprise.benefitsTitle')}
            </Text>
            <Flex asChild direction="column" gap="2">
              <ul aria-labelledby={benefitsTitleId} style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                {benefits.map((benefit) => (
                  <Flex asChild key={benefit} gap="2" align="start">
                    <li>
                      <span aria-hidden="true" style={{ display: 'inline-flex', flexShrink: 0, marginTop: 2 }}>
                        <MaterialIcon name="check" size={16} color="var(--accent-11)" />
                      </span>
                      <Text size="2" style={{ color: 'var(--text-primary)' }}>
                        {benefit}
                      </Text>
                    </li>
                  </Flex>
                ))}
              </ul>
            </Flex>
          </Card>
        )}

        <Flex align="center" justify="center" gap="3" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
          <Button asChild>
            <a href={enterpriseContactUrl(feature)} target="_blank" rel="noopener noreferrer">
              {/* The icon is a text ligature; hide it so the link is named by its label alone. */}
              <span aria-hidden="true" style={{ display: 'inline-flex' }}>
                <MaterialIcon name="chat" size={16} color="currentColor" />
              </span>
              {t('workspace.enterprise.contact')}
            </a>
          </Button>
          <Button intent="secondary" asChild>
            <Link href={`${ENTERPRISE_OVERVIEW_ROUTE}/`}>{t('workspace.enterprise.seeWhatsInEnterprise')}</Link>
          </Button>
        </Flex>

        {related.length > 0 && (
          <Flex asChild align="center" justify="center" gap="2" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
            <nav aria-label={t('workspace.enterprise.relatedTitle')}>
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.enterprise.relatedTitle')}
              </Text>
              {related.map(({ label, href }) => (
                <Button intent="secondary" size="sm" key={href} asChild>
                  <Link href={href}>{label}</Link>
                </Button>
              ))}
            </nav>
          </Flex>
        )}
      </Flex>
    </SettingsPageContainer>
  );
}
