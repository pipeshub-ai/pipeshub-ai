'use client';

import { Flex, IconButton, SegmentedControl, Switch, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { Direction } from '../types';

export interface ToolbarProps {
  direction: Direction;
  includeTests: boolean;
  canBack: boolean;
  canForward: boolean;
  /** Something is drawn: Fit and the view switch have nothing to act on before that. */
  hasGraph: boolean;
  tableView: boolean;
  /** The table is the only view (the meter ran out of steps, or an assistive tech is in use). */
  tableOnly: boolean;
  /** A phone: the controls take a row of their own, the code controls a second row under it. */
  compact?: boolean;
  onDirection: (direction: Direction) => void;
  onIncludeTests: (include: boolean) => void;
  onBack: () => void;
  onForward: () => void;
  onFit: () => void;
  onToggleView: () => void;
  /** Direction and include-tests belong to the code graph. */
  codeControls?: boolean;
}

const icon = (name: string) => (
  <span aria-hidden="true" style={{ display: 'inline-flex' }}>
    <MaterialIcon name={name} size={18} />
  </span>
);

/** The controls of the header, in groups: where you were, how the code reads, and the view. All at one height (Radix size 2). */
export function Toolbar(props: ToolbarProps) {
  const { t } = useTranslation();
  const compact = Boolean(props.compact);
  const code = props.codeControls !== false;
  const codeControls = (
    <>
      <SegmentedControl.Root size="2" value={props.direction} onValueChange={(v) => props.onDirection(v as Direction)} style={{ maxWidth: '100%', ...(compact ? { flex: 1 } : {}) }}>
        {/* In the order the picture reads: what uses it on the left, what it uses on the right. */}
        <SegmentedControl.Item value="inbound">{t('graph.ui.direction.inbound')}</SegmentedControl.Item>
        <SegmentedControl.Item value="any">{t('graph.ui.direction.any')}</SegmentedControl.Item>
        <SegmentedControl.Item value="outbound">{t('graph.ui.direction.outbound')}</SegmentedControl.Item>
      </SegmentedControl.Root>
      <Text as="label" size="2" style={{ whiteSpace: 'nowrap' }}>
        <Flex gap="2" align="center">
          <Switch size="2" checked={props.includeTests} onCheckedChange={props.onIncludeTests} aria-label={t('graph.ui.includeTests')} />
          {/* The full words are the switch's name; on a phone only the short one fits beside the direction control. */}
          {compact ? t('graph.ui.includeTestsShort', { defaultValue: 'Tests' }) : t('graph.ui.includeTests')}
        </Flex>
      </Text>
    </>
  );
  return (
    <Flex
      align="center"
      gap={compact ? '2' : '3'}
      wrap="wrap"
      role="toolbar"
      aria-label={t('graph.title')}
      style={compact ? { flexBasis: '100%', order: 2, minWidth: 0 } : { maxWidth: '100%', minWidth: 0 }}
    >
      <Flex align="center" gap="1">
        <Tooltip content={t('graph.ui.backHint', { defaultValue: 'The node you opened before this one' })}>
          <IconButton size="2" variant="soft" color="gray" disabled={!props.canBack} aria-label={t('graph.ui.back')} onClick={props.onBack}>
            {icon('arrow_back')}
          </IconButton>
        </Tooltip>
        <Tooltip content={t('graph.ui.forwardHint', { defaultValue: 'The node you opened after this one' })}>
          <IconButton size="2" variant="soft" color="gray" disabled={!props.canForward} aria-label={t('graph.ui.forward')} onClick={props.onForward}>
            {icon('arrow_forward')}
          </IconButton>
        </Tooltip>
      </Flex>
      {code && !compact ? codeControls : null}
      <Flex align="center" gap="1" style={compact ? { marginLeft: 'auto' } : undefined}>
        {!props.tableView && !props.tableOnly ? (
          <Tooltip content={t('graph.ui.fit', { defaultValue: 'Fit the graph in view' })}>
            <IconButton size="2" variant="soft" color="gray" disabled={!props.hasGraph} aria-label={t('graph.ui.fit')} onClick={props.onFit}>
              {icon('fit_screen')}
            </IconButton>
          </Tooltip>
        ) : null}
        {!props.tableOnly ? (
          <Tooltip content={props.tableView ? t('graph.ui.showGraph') : t('graph.ui.showTable')}>
            <IconButton
              size="2"
              variant="soft"
              color="gray"
              disabled={!props.hasGraph}
              aria-label={props.tableView ? t('graph.ui.showGraph') : t('graph.ui.showTable')}
              onClick={props.onToggleView}
            >
              {icon(props.tableView ? 'hub' : 'table_rows')}
            </IconButton>
          </Tooltip>
        ) : null}
      </Flex>
      {code && compact ? (
        <Flex align="center" gap="3" style={{ flexBasis: '100%', minWidth: 0 }}>
          {codeControls}
        </Flex>
      ) : null}
    </Flex>
  );
}
