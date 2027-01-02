'use client';

import { useId, useState } from 'react';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ItemActionMenu } from '@/knowledge-base/components/item-action-menu';
import { formatClock } from '../format';
import type { TileState } from '../refresh';
import { tileWords, unsupported, type TileWords } from '../tile-words';
import type { TileDefinition, TileDescription } from '../types';
import { Sentence } from './sentence';
import { Note, TileBody } from './tile-body';

const ICONS: Record<TileWords['tone'], [string, string]> = {
  good: ['check_circle', 'var(--accent-11)'],
  quiet: ['info', 'var(--text-secondary)'],
  warning: ['warning', 'var(--amber-11)'],
};

/** The height a tile has before its answer, so that the page does not jump when it comes. */
function heightOf(definition: TileDefinition): number {
  if (definition.type === 'number') return 48;
  if (definition.type === 'table') return 40 * (Math.min(definition.rows ?? 5, 8) + 1);
  return 216;
}

export interface TileProps {
  definition: TileDefinition;
  description: TileDescription | undefined;
  /** Absent for a tile that is never asked for: text, or one the server set aside. */
  state: TileState | undefined;
  timezone: string | undefined;
  onRetry: () => void;
  onShowMore: () => void;
  /** Always says what is counted, for a tile that nobody has kept yet. */
  explained?: boolean;
  /** The values of a report: counted once, so nothing is offered that would count them again. */
  kept?: boolean;
  /** A sheet of paper is made of it: a table says there which of its rows are missing. */
  onPaper?: boolean;
  heading?: 'h2' | 'h3';
}

export function Tile({ definition, description, state, timezone, onRetry, onShowMore, explained = false, kept = false, onPaper = false, heading: Heading = 'h2' }: TileProps) {
  const { t } = useTranslation();
  const headingId = useId();
  const [asTable, setAsTable] = useState(false);
  const [counts, setCounts] = useState(false);
  const title = definition.title ?? t('dashboards.tile.untitled');
  const isText = definition.type === 'text';

  let words: TileWords | null = null;
  const only = (headline: string, tone: TileWords['tone'], retry = false): TileWords => ({ headline, tone, retry, shows: false, atLeast: false, notes: [] });
  if (description?.status === 'unsupported') words = only(unsupported(description.reason, t), 'quiet');
  else if (state?.result) words = tileWords(state.result, definition, t, kept);
  else if (state?.failure && !state.loading) words = only(state.failure === 'too_slow' ? t('dashboards.tile.tooSlow') : t('dashboards.tile.unavailable'), 'warning', true);

  const sentence = state?.result?.sentence ?? description?.sentence ?? [];
  const canSwitch = words?.shows === true && definition.type !== 'table';
  const stale = state?.result && state.failure && state.checkedAt !== null;
  const icon = words?.headline ? ICONS[words.tone] : null;

  return (
    <section
      aria-labelledby={headingId}
      aria-busy={state?.loading ?? false}
      style={{
        display: 'flex', flexDirection: 'column', gap: 'var(--space-3)', height: '100%', minWidth: 0, boxSizing: 'border-box',
        padding: 'var(--space-4)', borderRadius: 'var(--radius-3)', border: '1px solid var(--border-default)', background: 'var(--surface-raised)',
      }}
    >
      <Flex align="start" justify="between" gap="2">
        <Text asChild size="2" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
          <Heading id={headingId} dir="auto" style={{ margin: 0 }}>{title}</Heading>
        </Text>
        {!isText && ((sentence.length > 0 && !explained) || canSwitch) ? (
          <ItemActionMenu
            triggerLabel={t('dashboards.tile.options', { title })}
            actions={[
              sentence.length > 0 && !explained && {
                icon: 'filter_alt', label: counts ? t('dashboards.tile.hideCounts') : t('dashboards.tile.counts'), onClick: () => setCounts(!counts),
              },
              canSwitch && {
                icon: asTable ? 'bar_chart' : 'table_rows',
                label: !asTable ? t('dashboards.tile.asTable') : definition.type === 'number' ? t('dashboards.tile.asNumber') : t('dashboards.tile.asChart'),
                onClick: () => setAsTable(!asTable),
              },
            ]}
          />
        ) : null}
      </Flex>

      {isText && !words ? (
        <Text as="p" size="2" dir="auto" style={{ color: 'var(--text-primary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', margin: 0 }}>{definition.text}</Text>
      ) : null}

      {!isText && !words ? (
        <div style={{ height: heightOf(definition) }}>
          <SrLabel />
          <ShimmerBar height={heightOf(definition)} width={definition.type === 'number' ? 96 : '100%'} />
        </div>
      ) : null}

      {words?.shows && state?.result ? (
        <TileBody
          definition={definition}
          result={state.result}
          title={title}
          atLeast={words.atLeast}
          asTable={asTable}
          timezone={timezone}
          state={state}
          onShowMore={onShowMore}
          onPaper={onPaper}
        />
      ) : null}

      {words?.headline && icon ? (
        <Flex align="start" gap="2" data-tone={words.tone}>
          <MaterialIcon name={icon[0]} size={18} color={icon[1]} style={{ flexShrink: 0, marginTop: 1 }} />
          <Text size="2" style={{ color: 'var(--text-primary)' }}>{words.headline}</Text>
        </Flex>
      ) : null}

      {stale ? <Note>{t('dashboards.tile.stale', { time: formatClock(state.checkedAt!) })}</Note> : null}
      {words?.retry || stale ? (
        <Button variant="soft" color="gray" size="1" className="touch-size" onClick={onRetry} style={{ alignSelf: 'flex-start' }}>
          {t('action.tryAgain')}
        </Button>
      ) : null}
      {description?.namesNothingYouCanOpen ? <Note>{t('dashboards.tile.hiddenPart')}</Note> : null}
      {words?.notes.map((note) => <Note key={note}>{note}</Note>)}
      {sentence.length > 0 && !isText && (explained || counts || words?.tone === 'good') ? <Sentence parts={sentence} /> : null}
    </section>
  );
}
