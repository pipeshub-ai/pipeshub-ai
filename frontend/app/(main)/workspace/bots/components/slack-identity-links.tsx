'use client';

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Table, Text } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Badge } from '@/app/components/ui/badge';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { BotsApi } from '../api';
import type { SlackIdentityLink } from '../types';
import { appLocale } from '@/lib/utils/app-locale';

/**
 * Who each Slack person acts as in PipesHub. A person links once by signing in from the link the bot sends them
 * privately; an admin can see every link and remove one (the person then links again on their next message).
 */
export function SlackIdentityLinks() {
  const { t } = useTranslation();
  const [links, setLinks] = useState<SlackIdentityLink[] | null>(null);
  // The caught error, worded at render: `t` in the load's deps would load again on a language switch.
  // Boxed, as a caught value can itself be falsy.
  const [loadFailure, setLoadFailure] = useState<{ error: unknown } | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setLinks(await BotsApi.getSlackIdentityLinks());
      setLoadFailure(null);
    } catch (err: unknown) {
      setLoadFailure({ error: err });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const remove = async (link: SlackIdentityLink) => {
    const key = `${link.teamId}/${link.slackUserId}`;
    setRemoving(key);
    try {
      await BotsApi.revokeSlackIdentityLink(link.teamId, link.slackUserId);
      toast.success(t('workspace.bots.identityLinks.removed'));
      await load();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.bots.identityLinks.removeFailed'));
    } finally {
      setRemoving(null);
    }
  };

  return (
    <Box data-testid="slack-identity-links" style={{ width: '100%' }}>
      <SettingsSection title={t('workspace.bots.identityLinks.title')} description={t('workspace.bots.identityLinks.subtitle')}>
        {loadFailure ? (
          <Notice
            tone="danger"
            role="alert"
            action={
              <Button intent="secondary" size="sm" onClick={() => void load()}>
                {t('action.tryAgain')}
              </Button>
            }
          >
            {loadFailureText(t('workspace.bots.identityLinks.loadFailed'), loadFailure.error)}
          </Notice>
        ) : links === null ? (
          <ListSkeleton variant="two-line" count={2} statusLabel={t('common.loading')} />
        ) : links.length === 0 ? (
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.bots.identityLinks.empty')}
          </Text>
        ) : (
          <Table.Root size="1" variant="surface">
            <Table.Header>
              <Table.Row>
                <Table.ColumnHeaderCell>{t('workspace.bots.identityLinks.slackPerson')}</Table.ColumnHeaderCell>
                <Table.ColumnHeaderCell>{t('workspace.bots.identityLinks.account')}</Table.ColumnHeaderCell>
                <Table.ColumnHeaderCell>{t('workspace.bots.identityLinks.linkedAt')}</Table.ColumnHeaderCell>
                <Table.ColumnHeaderCell />
              </Table.Row>
            </Table.Header>
            <Table.Body>
              {links.map((link) => {
                const key = `${link.teamId}/${link.slackUserId}`;
                return (
                  <Table.Row key={key}>
                    <Table.Cell>
                      {link.slackName ?? link.slackUserId}
                      <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>
                        {link.teamId} · {link.slackUserId}
                      </Text>
                    </Table.Cell>
                    <Table.Cell>
                      {link.active ? (
                        link.fullName ?? link.email
                      ) : (
                        <Badge tone="warning">{t('workspace.bots.identityLinks.inactive')}</Badge>
                      )}
                      {link.active && link.fullName && link.email ? (
                        <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>
                          {link.email}
                        </Text>
                      ) : null}
                    </Table.Cell>
                    <Table.Cell>{new Date(link.linkedAt).toLocaleDateString(appLocale())}</Table.Cell>
                    <Table.Cell>
                      <Button
                        intent="dangerQuiet"
                        size="sm"
                        loading={removing === key}
                        onClick={() => void remove(link)}
                      >
                        {t('workspace.bots.identityLinks.remove')}
                      </Button>
                    </Table.Cell>
                  </Table.Row>
                );
              })}
            </Table.Body>
          </Table.Root>
        )}
      </SettingsSection>
    </Box>
  );
}
