'use client';

import { useTranslation } from 'react-i18next';
import { Box, Code, Flex, IconButton, Text, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsRow, SettingsSection } from '@/app/(main)/workspace/components';
import { useToastStore } from '@/lib/store/toast-store';
import { shortCommit, useBuildInfo, useBuildInfoFor } from './build-info';

/** The version and commit this install runs, on General settings, for an admin to quote to support. */
export function WorkspaceVersionSection() {
  const { t } = useTranslation();
  const info = useBuildInfo();
  const addToast = useToastStore((s) => s.addToast);
  if (!info) return null;

  const copy = async (): Promise<void> => {
    const text = `${t(`workspace.general.version.product.${info.edition}`)} ${info.version ?? t('workspace.general.version.notSet')} (${info.commitId ?? t('workspace.general.version.notSet')})`;
    try {
      await navigator.clipboard.writeText(text);
      addToast({ variant: 'success', title: t('workspace.general.version.copied') });
    } catch {
      // eslint-disable-next-line api-errors/no-toast-without-error -- a clipboard write failed in the browser, not an API call
      addToast({ variant: 'error', title: t('workspace.general.version.copyFailed') });
    }
  };

  return (
    <Box style={{ marginBottom: 'var(--space-5)' }} data-testid="workspace-version-section">
      <SettingsSection title={t('workspace.general.version.title')}>
        <SettingsRow
          label={t(`workspace.general.version.product.${info.edition}`)}
          description={t('workspace.general.version.description')}
        >
          <Flex align="center" gap="3">
            <Flex direction="column" gap="1" align="end">
              <Text size="2">
                <Text color="gray">{t('workspace.general.version.version')}</Text>{' '}
                {info.version ? <Code variant="ghost">{info.version}</Code> : <Text color="gray">{t('workspace.general.version.notSet')}</Text>}
              </Text>
              <Text size="2">
                <Text color="gray">{t('workspace.general.version.commit')}</Text>{' '}
                {info.commitId ? (
                  // The whole commit, for when the clipboard is refused: a click selects it, and so does reaching it
                  // with Tab, so a keyboard user can copy it with the system shortcut.
                  <Code
                    variant="ghost"
                    tabIndex={0}
                    aria-label={t('workspace.general.version.commit')}
                    onFocus={(e) => window.getSelection()?.selectAllChildren(e.currentTarget)}
                    style={{ wordBreak: 'break-all', userSelect: 'all' }}
                  >
                    {info.commitId}
                  </Code>
                ) : (
                  <Text color="gray">{t('workspace.general.version.notSet')}</Text>
                )}
              </Text>
            </Flex>
            <Tooltip content={t('workspace.general.version.copy')}>
              <IconButton size="2" variant="soft" color="gray" onClick={() => void copy()} aria-label={t('workspace.general.version.copy')} className="touch-hit">
                <MaterialIcon name="content_copy" size={16} />
              </IconButton>
            </Tooltip>
          </Flex>
        </SettingsRow>
      </SettingsSection>
    </Box>
  );
}

/** One muted line at the foot of the settings sidebar: the edition and version, then the commit. */
export function SidebarVersionLine({ isAdmin }: { isAdmin: boolean }) {
  const { t } = useTranslation();
  const info = useBuildInfoFor(isAdmin);
  if (!info) return null;
  return (
    <Flex direction="column" px="3" pt="2" pb="1" data-testid="sidebar-version-line">
      <Text size="1" color="gray">
        {t(`workspace.general.version.product.${info.edition}`)} {info.version ?? t('workspace.general.version.notSet')}
      </Text>
      {info.commitId && (
        <Text size="1" color="gray" title={info.commitId}>
          <Code variant="ghost" size="1">{shortCommit(info.commitId)}</Code>
        </Text>
      )}
    </Flex>
  );
}
