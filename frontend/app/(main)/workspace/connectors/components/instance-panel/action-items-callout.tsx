'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import type { ConnectorInstance } from '../../types';

/** What the connector's admin has to do, on its overview. A known item is shown in the reader's
 *  language from `actionItems.known.<code>`; any other as the connector worded it. */
export function ActionItemsCallout({
  instance,
  onOpenAuthentication,
}: {
  instance: ConnectorInstance;
  /** Opens the connector's settings on the Authenticate tab. */
  onOpenAuthentication?: () => void;
}) {
  const { t } = useTranslation();
  const items = instance.actionItems ?? [];
  if (items.length === 0) return null;
  const anError = items.some((item) => item.severity === 'error');
  const needsAuthentication = items.some((item) => item.action === 'authenticate');
  const text = (item: (typeof items)[number], field: 'title' | 'message') =>
    t(`workspace.connectors.actionItems.known.${item.code}.${field}`, {
      ...(item.params ?? {}),
      defaultValue: item[field],
    });

  return (
    <Notice
      tone={anError ? 'danger' : 'warning'}
      icon="priority_high"
      role="status"
      title={t('workspace.connectors.actionItems.title')}
      action={
        needsAuthentication && onOpenAuthentication ? (
          <Button intent="secondary" size="sm" onClick={onOpenAuthentication}>
            {t('workspace.connectors.actionItems.openAuthentication')}
          </Button>
        ) : null
      }
    >
      <Flex direction="column" gap="2">
        {items.map((item) => (
          <Flex key={item.code} direction="column" gap="1">
            <Text size="2" weight="medium">
              {text(item, 'title')}
            </Text>
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {text(item, 'message')}
            </Text>
            {item.docsUrl && /^https:\/\//i.test(item.docsUrl) ? (
              <Text size="1">
                <a
                  href={item.docsUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  style={{ color: 'var(--accent-11)', textDecoration: 'underline' }}
                >
                  {t('workspace.connectors.actionItems.viewSteps')}
                </a>
              </Text>
            ) : null}
          </Flex>
        ))}
      </Flex>
    </Notice>
  );
}
