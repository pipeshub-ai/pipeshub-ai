'use client';

import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Code, Flex, IconButton, Text, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsRow, SettingsSection } from '@/app/(main)/workspace/components';
import { toastApiFailure } from '@/lib/api';
import { useToastStore } from '@/lib/store/toast-store';
import { isPro, useCurrentPlan } from '@/app/(main)/workspace/license/use-current-plan';
import { shortCommit, useBuildInfo, useBuildInfoFor, type BuildInfoView } from './build-info';

/** What this install is called: its edition, or Business while the community build runs on a Business key. */
function useProductName(): (edition: BuildInfoView['edition']) => string {
  const { t } = useTranslation();
  const onBusiness = isPro(useCurrentPlan());
  return (edition) => t(`workspace.general.version.product.${edition === 'community' && onBusiness ? 'business' : edition}`);
}

/** `useProductName` as text, for where nothing may be asked before the build is known. */
function ProductName({ edition }: Pick<BuildInfoView, 'edition'>) {
  return <>{useProductName()(edition)}</>;
}

/** The version and commit this install runs, on General settings, for an admin to quote to support. */
export function WorkspaceVersionSection() {
  const { t } = useTranslation();
  const { info, readNow } = useBuildInfo();
  const productName = useProductName();
  const addToast = useToastStore((s) => s.addToast);
  // The short commit is shown; the whole one while it has focus, selected, so a keyboard user can copy it.
  const [whole, setWhole] = useState(false);
  const commitRef = useRef<HTMLElement>(null);
  useEffect(() => {
    if (whole && commitRef.current) window.getSelection()?.selectAllChildren(commitRef.current);
  }, [whole]);
  if (!info) return null;

  const copy = async (): Promise<void> => {
    let current: BuildInfoView | null;
    try {
      // Read again: the server may have been upgraded or rolled back since this page read it, and support needs the
      // build running now. A read that fails copies nothing rather than the build read earlier.
      current = await readNow();
    } catch (error) {
      toastApiFailure(error, t('workspace.general.version.readFailed'));
      return;
    }
    if (!current) return; // this build no longer shows its version: the section is gone with the answer
    const text = `${productName(current.edition)} ${current.version ?? t('workspace.general.version.notSet')} (${current.commitId ?? t('workspace.general.version.notSet')})`;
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
          label={productName(info.edition)}
          description={t('workspace.general.version.description')}
        >
          <Flex align="center" justify="end" gap="3">
            <Flex direction="column" gap="1" align="end">
              <Text size="2">
                <Text color="gray">{t('workspace.general.version.version')}</Text>{' '}
                {info.version ? <Code variant="ghost">{info.version}</Code> : <Text color="gray">{t('workspace.general.version.notSet')}</Text>}
              </Text>
              <Text size="2">
                <Text color="gray">{t('workspace.general.version.commit')}</Text>{' '}
                {info.commitId ? (
                  // For when the clipboard is refused: a click or Tab shows the whole commit, selected, to copy with the
                  // system shortcut; hovering shows it too.
                  <Tooltip content={info.commitId}>
                    <Code
                      ref={commitRef}
                      variant="ghost"
                      tabIndex={0}
                      onFocus={() => setWhole(true)}
                      onBlur={() => setWhole(false)}
                      style={{ wordBreak: 'break-all', userSelect: 'all' }}
                    >
                      {whole ? info.commitId : shortCommit(info.commitId)}
                    </Code>
                  </Tooltip>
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
        <ProductName edition={info.edition} /> {info.version ?? t('workspace.general.version.notSet')}
      </Text>
      {info.commitId && (
        <Text size="1" color="gray" title={info.commitId}>
          <Code variant="ghost" size="1">{shortCommit(info.commitId)}</Code>
        </Text>
      )}
    </Flex>
  );
}
