'use client';

import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ConfirmationDialog } from '@/workspace/components';
import { formatNumber } from '../format';
import type { RefresherState } from '../refresh';
import type { Printing } from '../use-printing';

/** Stands while the rest of the tables is read for paper: how far that is, and the two ways out of it. */
export function PrintDialog({ printing, tiles }: { printing: Printing; tiles: RefresherState['tiles'] }) {
  const { t } = useTranslation();
  let shown = 0;
  let total = 0;
  for (const { result } of tiles.values()) {
    // Rows of a count that stopped early are not waited for.
    if (!result?.rows || result.reason === 'at_least') continue;
    shown += result.rows.length;
    total += Math.max(result.value ?? 0, result.rows.length);
  }
  return (
    <ConfirmationDialog
      open={printing.waiting}
      onOpenChange={(open) => {
        if (!open) printing.cancel();
      }}
      size="compact"
      confirmVariant="primary"
      title={t('dashboards.page.printTitle')}
      message={(
        <Flex direction="column" gap="2">
          <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.page.printHint')}</Text>
          {total > 0 ? <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.page.printRows', { shown: formatNumber(shown), total: formatNumber(total) })}</Text> : null}
        </Flex>
      )}
      confirmLabel={t('dashboards.page.printNow')}
      cancelLabel={t('action.cancel')}
      returnFocus
      onConfirm={printing.printNow}
    />
  );
}
