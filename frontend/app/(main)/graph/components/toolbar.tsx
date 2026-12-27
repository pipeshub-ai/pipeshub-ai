'use client';

import { Flex, IconButton, SegmentedControl, Switch, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { Direction } from '../types';

export interface ToolbarProps {
  direction: Direction;
  includeTests: boolean;
  /** Something is drawn: Fit and the view switch have nothing to act on before that. */
  hasGraph: boolean;
  tableView: boolean;
  /** The table is the only view (the meter ran out of steps, or an assistive tech is in use). */
  tableOnly: boolean;
  /** A phone: the controls take a row of their own, the code controls a second row under it. */
  compact?: boolean;
  onDirection: (direction: Direction) => void;
  onIncludeTests: (include: boolean) => void;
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

/**
 * The controls of the header, in groups: how the code reads, and the view. All at one height (Radix size 2). There are no
 * Back and Forward buttons: each node the person centres is an entry in the browser's history, so the browser's own Back
 * and Forward (and the mouse's side buttons) step through them.
 */
export function Toolbar(props: ToolbarProps) {
  const { t } = useTranslation();
  const compact = Boolean(props.compact);
  const code = props.codeControls !== false;
  // On a phone, a row of controls that cannot be used yet (nothing is drawn) is only height: it comes with the graph.
  if (compact && !props.hasGraph) return null;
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
      aria-label={t(code ? 'graph.title' : 'graph.knowledgeTitle')}
      // With the code controls a phone gives the toolbar a row of its own; without them it is two buttons and shares the tabs' row.
      style={compact ? (code ? { flexBasis: '100%', order: 2, minWidth: 0 } : { order: 1, minWidth: 0 }) : { maxWidth: '100%', minWidth: 0 }}
    >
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
