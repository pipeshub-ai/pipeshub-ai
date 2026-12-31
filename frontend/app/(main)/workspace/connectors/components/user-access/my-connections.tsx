'use client';

import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Card, Flex, Heading, Text } from '@radix-ui/themes';
import { ConnectorsApi } from '../../api';
import type { UserAccessConnector } from '../../types';
import { CONNECTED_EVENT, ConnectAccountAction } from './connect-account';

/**
 * The per-user team connectors the caller can connect their own account to. Renders nothing when
 * there are none. The list is read once here for every row, and again when a connection changes.
 */
export function MyConnections() {
  const { t } = useTranslation();
  const headingId = useId();
  const [connectors, setConnectors] = useState<UserAccessConnector[]>([]);
  const [failed, setFailed] = useState(false);

  // Two changes close together read twice; only the newest answer counts.
  const latestRead = useRef(0);

  const load = useCallback(async () => {
    const read = ++latestRead.current;
    try {
      const list = await ConnectorsApi.getMyUserAccessConnectors({ silent: true });
      if (read !== latestRead.current) return;
      setConnectors(list);
      setFailed(false);
    } catch {
      if (read === latestRead.current) setFailed(true);
    }
  }, []);

  useEffect(() => {
    void load();
    const reload = () => void load();
    window.addEventListener(CONNECTED_EVENT, reload);
    return () => window.removeEventListener(CONNECTED_EVENT, reload);
  }, [load]);

  if (!failed && connectors.length === 0) return null;

  return (
    <Box asChild width="100%">
      <section aria-labelledby={headingId}>
        <Flex direction="column" gap="3">
          <Flex direction="column" gap="1">
            <Heading as="h2" id={headingId} size="3">
              {t('workspace.connectors.userAccess.mine.title')}
            </Heading>
            <Text size="2" color="gray">
              {t('workspace.connectors.userAccess.mine.description')}
            </Text>
          </Flex>
          {failed ? (
            <Flex align="center" gap="3" wrap="wrap" role="alert">
              <Text size="2">{t('workspace.connectors.userAccess.mine.loadError')}</Text>
              <Button size="1" variant="outline" color="gray" onClick={() => void load()}>
                {t('action.tryAgain')}
              </Button>
            </Flex>
          ) : (
            connectors.map((c) => (
              <Card key={c.connectorId}>
                <Flex align="center" justify="between" gap="3" wrap="wrap">
                  <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere', minWidth: 0 }}>
                    {c.name}
                  </Text>
                  <ConnectAccountAction connectorId={c.connectorId} row={c} canDisconnect />
                </Flex>
              </Card>
            ))
          )}
        </Flex>
      </section>
    </Box>
  );
}
