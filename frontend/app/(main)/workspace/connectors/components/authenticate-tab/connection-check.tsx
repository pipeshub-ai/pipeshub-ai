'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { CopyButton } from '@/app/components/ui/copy-button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { useCopyFailedToast } from '@/app/(main)/workspace/components/copy-field';
import { ConnectorsApi } from '../../api';

/** The IPs a user adds to their database's firewall so the connection check (and sync) can get through. */
export function EgressIpNotice({ connectorName }: { connectorName: string }) {
  const { t } = useTranslation();
  const onCopied = useCopyFailedToast();
  const [ips, setIps] = useState<string[]>([]);

  useEffect(() => {
    let cancelled = false;
    ConnectorsApi.getEgressIps()
      .then((found) => {
        if (!cancelled) setIps(found);
      })
      .catch(() => {
        // Without the address the form still works; the notice just stays hidden.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (ips.length === 0) return null;

  return (
    <Notice tone="accent" icon="shield" title={t('workspace.connectors.authTab.connectionCheck.egressTitle')}>
      <Flex direction="column" gap="2">
        {t('workspace.connectors.authTab.connectionCheck.egressDescription', { name: connectorName })}
        <Flex gap="2" wrap="wrap">
          {ips.map((ip) => (
            <Card key={ip} padding="none">
              <Flex align="center" gap="1" pl="2" pr="1" minHeight="32px">
                <Text size="1" style={{ fontFamily: 'var(--code-font-family)', color: 'var(--text-primary)' }} asChild>
                  <code data-ph-egress-ip>{ip}</code>
                </Text>
                <CopyButton
                  type="button"
                  text={ip}
                  label={t('workspace.connectors.authTab.connectionCheck.copyIp')}
                  onCopied={onCopied}
                />
              </Flex>
            </Card>
          ))}
        </Flex>
      </Flex>
    </Notice>
  );
}

/** Why the last connection check failed; the Next button stays put until a check passes. */
export function ConnectionCheckError({
  connectorName,
  message,
}: {
  connectorName: string;
  message: string;
}) {
  const { t } = useTranslation();
  return (
    <Notice
      tone="danger"
      role="alert"
      data-ph-connection-check-error
      title={t('workspace.connectors.authTab.connectionCheck.failedTitle', { name: connectorName })}
    >
      <span style={{ overflowWrap: 'anywhere' }}>{message}</span>
    </Notice>
  );
}
