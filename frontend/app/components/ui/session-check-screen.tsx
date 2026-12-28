'use client';

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Flex, Heading, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { logoutFromWorkspaceMenu, useAuthStore } from '@/config';
import { isElectron } from '@/lib/electron';

/**
 * What a page shows while the server cannot say whether the session is still good (busy, down, offline). Nobody is
 * signed out, and nothing of the page is shown before the answer. `checking`: it is asking on its own right now.
 * The menu is behind this screen, so it carries its own way out: a dead desktop server address would trap the person.
 */
export function SessionCheckScreen({ checking }: { checking: boolean }) {
  const { t } = useTranslation();
  const retrySessionCheck = useAuthStore((s) => s.retrySessionCheck);
  // A screen reader announces what appears in a status region, not what came with it.
  const [announced, setAnnounced] = useState(false);
  useEffect(() => setAnnounced(true), []);

  return (
    <Flex
      align="center"
      justify="center"
      px="5"
      className="viewport-height"
      style={{ width: '100%', backgroundColor: 'var(--olive-1)' }}
    >
      <Flex direction="column" align="center" gap="4" maxWidth="420px">
        <MaterialIcon name="cloud_off" size={32} color="var(--amber-11)" />
        <Flex direction="column" align="center" gap="2" role="status">
          {announced && (
            <>
              <Heading as="h1" size="5" align="center">
                {t('errorToast.reconnecting')}
              </Heading>
              <Text size="2" color="gray" align="center">
                {t('errorToast.reconnectingDescription')}
              </Text>
            </>
          )}
        </Flex>
        <Flex gap="2" wrap="wrap" justify="center">
          <Button
            type="button"
            size="2"
            variant="outline"
            color="gray"
            className="touch-size"
            onClick={logoutFromWorkspaceMenu}
          >
            {isElectron() ? t('electron.serverUrlSetup.changeServer') : t('workspaceMenu.logOut')}
          </Button>
          {/* Not `disabled` while it asks: that would drop the keyboard focus. A press then does nothing. */}
          <Button
            type="button"
            size="2"
            className="touch-size"
            aria-disabled={checking || undefined}
            onClick={retrySessionCheck}
          >
            {checking && <Spinner size={14} />}
            {t('action.tryAgain')}
          </Button>
        </Flex>
      </Flex>
    </Flex>
  );
}
