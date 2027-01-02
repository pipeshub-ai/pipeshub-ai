'use client';

import { useRouter } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useOneDashboard, type OneDashboard } from '@/app/(main)/dashboards/use-one-dashboard';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { attachedDashboardOf, dashboardProblemIn, type DashboardProblem } from '../attached-dashboard';
import { useChatStore } from '../store';
import { ATTACHMENT_CHIP_HEIGHT, ATTACHMENT_CHIP_MAX_WIDTH, AttachmentRemoveButton, useRevealOnHoverOrFocus } from './selected-collections';

function problemOf(one: OneDashboard): DashboardProblem | null {
  if (one.phase === 'gone') return 'gone';
  return one.phase === 'open' ? dashboardProblemIn(one.dashboard) : null;
}

function Chip({ id, refused, onRemove }: { id: string; refused: DashboardProblem | null; onRemove: () => void }) {
  const { t } = useTranslation();
  const { one } = useOneDashboard(id);
  const { revealed, handlers } = useRevealOnHoverOrFocus();
  const problem = refused ?? problemOf(one);
  const title = one.phase === 'open' && one.dashboard.definition ? one.dashboard.definition.title : t('dashboards.chat.dashboard');
  return (
    <Flex direction="column" align="start" gap="1" data-testid="attached-dashboard" style={{ minWidth: 0 }}>
      <div {...handlers} style={{ position: 'relative', maxWidth: `min(100%, ${ATTACHMENT_CHIP_MAX_WIDTH})` }}>
        <Flex
          align="center" gap="2" pl="2" pr="3" role="group" aria-label={t('dashboards.chat.changes', { title })}
          style={{
            height: ATTACHMENT_CHIP_HEIGHT, boxSizing: 'border-box', borderRadius: 'var(--radius-4)', background: 'var(--surface-raised)',
            border: `1px solid ${problem ? 'var(--red-7)' : 'var(--border-strong)'}`,
          }}
        >
          <MaterialIcon name="monitoring" size={14} color="var(--text-secondary)" />
          <Text size="1" weight="medium" dir="auto" title={title} style={{ color: 'var(--text-primary)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
            {title}
          </Text>
        </Flex>
        <AttachmentRemoveButton label={t('dashboards.chat.remove', { title })} onRemove={onRemove} visible={revealed} />
      </div>
      {problem ? <Text as="p" role="alert" size="1" style={{ margin: 0, color: 'var(--red-11)' }}>{t(`dashboards.chat.${problem}`)}</Text> : null}
    </Flex>
  );
}

/** The dashboard this chat changes, above the box, until the person takes it away. */
export function AttachedDashboardChip({ onRemoved }: { onRemoved: () => void }) {
  const router = useRouter();
  const slotId = useChatStore((s) => s.activeSlotId);
  const id = useChatStore((s) => attachedDashboardOf(s, s.activeSlotId));
  const refused = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.dashboardProblem : undefined) ?? null);
  if (!id) return null;
  const remove = () => {
    if (slotId) useChatStore.getState().updateSlot(slotId, { dashboardId: null, dashboardProblem: null });
    if (useChatStore.getState().addressDashboardId) {
      useChatStore.setState({ addressDashboardId: null });
      const rest = new URLSearchParams(window.location.search);
      rest.delete('dashboardId');
      router.replace(rest.size > 0 ? `/chat/?${rest.toString()}` : '/chat/');
    }
    onRemoved();
  };
  return <Chip key={id} id={id} refused={refused} onRemove={remove} />;
}
