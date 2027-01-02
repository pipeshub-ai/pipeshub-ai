'use client';

import { useId, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { DashboardsApi } from '@/app/(main)/dashboards/api';
import { BusyLine, dashboardHref, TileGrid } from '@/app/(main)/dashboards/components';
import type { RefresherState } from '@/app/(main)/dashboards/refresh';
import type { SavedDashboard } from '@/app/(main)/dashboards/types';
import { useDraft, type Draft } from '@/app/(main)/dashboards/use-draft';
import { ListRowsSkeleton } from '@/app/components/data-display/page-skeletons';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { selectDashboardsEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { DashboardChange } from './dashboard-change';
import { dashboardSuggestions, type DashboardSuggestion } from '../../dashboard-suggestions';
import type { MessagePart } from '../../types';

interface Place {
  /** Whether the reader asked for the answer. The server gives a suggestion to nobody else; this is the second lock. */
  own: boolean;
  /** The newest answer of the chat: its card counts at once, an older one when it is asked to. */
  latest: boolean;
  /** The answer is still being written: it cannot be named yet, so nothing is saved from it yet. */
  writing: boolean;
  conversationId?: string;
  messageId?: string;
}

/** The dashboards an answer suggests, each a card with the numbers of whoever is looking. */
export function DashboardCards({ parts, ...place }: Place & { parts: MessagePart[] | undefined }) {
  const enabled = useFeatureFlagsStore(selectDashboardsEnabled);
  const suggestions = dashboardSuggestions(parts);
  if (!place.own || !enabled || suggestions.length === 0) return null;
  return (
    <Flex direction="column" gap="3" mt="3">
      {suggestions.map((suggestion) => <DashboardCard key={suggestion.proposalId} suggestion={suggestion} {...place} />)}
    </Flex>
  );
}

const never = () => () => {};
/** The tiles of an open draft as they are now. */
function useTiles(draft: Draft): RefresherState | null {
  const refresher = draft.phase === 'open' ? draft.refresher : null;
  const now = () => refresher?.state ?? null;
  return useSyncExternalStore(refresher?.subscribe ?? never, now, now);
}

/** Whether every tile has said what it can. One that is too slow to count has: asked again it says the same. */
const allAnswered = (state: RefresherState | null): boolean =>
  state !== null && [...state.tiles.values()].every(({ result, failure }) => result !== null || failure === 'too_slow');

function Numbers({ draft, state, again }: { draft: Extract<Draft, { phase: 'open' }>; state: RefresherState; again: () => void }) {
  const { t } = useTranslation();
  const { refresher, definition, description, described } = draft;
  // What a tile counts is said when the definition is read, not with its numbers.
  const refresh = () => (described ? refresher.refresh(true) : again());
  return (
    <>
      <Flex align="center" gap="2" wrap="wrap">
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.whose')}</Text>
        <Button variant="ghost" color="gray" size="1" className="touch-size" aria-disabled={state.refreshing || undefined} onClick={refresh} style={{ margin: 0 }}>
          {t('action.refresh')}
        </Button>
      </Flex>
      {state.busy ? <BusyLine /> : null}
      {/* What each tile counts stands on it in the server's words: the person judges those before saving, not the answer's. */}
      <TileGrid
        tiles={definition.tiles}
        descriptions={description.tiles}
        state={state}
        explained
        heading="h3"
        onRetry={refresh}
        onShowMore={(id) => refresher.showMore(id)}
      />
    </>
  );
}

/** The ids of its tiles are those of the dashboard it was made for. */
const withoutTileIds = (definition: Record<string, unknown>): Record<string, unknown> => ({
  ...definition,
  tiles: (definition.tiles as Record<string, unknown>[]).map(({ id: _id, ...tile }) => tile),
});

type Saving = { phase: 'idle' | 'sending' } | { phase: 'refused'; words: string; forGood: boolean } | ({ phase: 'saved' } & SavedDashboard);

function DashboardCard({ suggestion, latest, writing, conversationId, messageId }: Place & { suggestion: DashboardSuggestion }) {
  const { t } = useTranslation();
  const headingId = useId();
  const { proposalId, definition } = suggestion;
  // Of a dashboard that is gone only the suggestion is left: it can become one of its own.
  const [asNew, setAsNew] = useState(false);
  const changes = asNew ? undefined : suggestion.changes;
  const [asked, setAsked] = useState(false);
  const [saving, setSaving] = useState<Saving>({ phase: 'idle' });
  const wanted = definition !== null && (latest || asked);
  // Once counted, a card goes on showing its numbers when a newer answer comes under it.
  if (latest && !asked) setAsked(true);
  const { draft, again } = useDraft(definition, wanted);
  const tiles = useTiles(draft);
  const title = typeof definition?.title === 'string' ? definition.title : t('dashboards.card.untitled');

  const suggestedIn = conversationId && messageId ? { conversationId, messageId, proposalId } : undefined;

  const save = async () => {
    setSaving({ phase: 'sending' });
    try {
      const words = asNew ? withoutTileIds(definition!) : definition;
      setSaving({ phase: 'saved', ...(await DashboardsApi.create({ definition: words, ...(suggestedIn ? { suggestedIn } : {}) }, proposalId)) });
    } catch (error) {
      const { statusCode, reasonCode } = (error ?? {}) as { statusCode?: number; reasonCode?: string };
      // 400: a definition of another contract. 422: this suggestion was saved before from other words. Neither goes away.
      const forGood = statusCode === 400 || statusCode === 422;
      const words =
        reasonCode === 'too_many_dashboards' ? t('dashboards.card.tooMany')
          : forGood ? t('dashboards.card.changed')
            : t('dashboards.card.failed');
      setSaving({ phase: 'refused', words, forGood });
    }
  };

  const savable = !changes && draft.phase === 'open' && !writing && !(saving.phase === 'refused' && saving.forGood);
  const line = (text: string) => <Text as="p" size="2" style={{ margin: 0, color: 'var(--text-primary)' }}>{text}</Text>;
  let body;
  if (definition === null) body = line(t('dashboards.card.gone'));
  else if (!wanted) {
    body = <Button variant="soft" color="gray" size="1" className="touch-size" onClick={() => setAsked(true)} style={{ alignSelf: 'flex-start' }}>{t('dashboards.card.show')}</Button>;
  } else if (draft.phase === 'open' && tiles) body = <Numbers draft={draft} state={tiles} again={again} />;
  else if (draft.phase === 'refused') body = line(t('dashboards.card.changed'));
  else if (draft.phase === 'failed') {
    body = (
      <>
        {line(t('dashboards.tile.unavailable'))}
        <Button variant="soft" color="gray" size="1" className="touch-size" onClick={again} style={{ alignSelf: 'flex-start' }}>{t('action.tryAgain')}</Button>
      </>
    );
  } else body = <ListRowsSkeleton rows={3} padding="var(--space-2) 0" />;

  return (
    <section
      aria-labelledby={headingId}
      style={{
        display: 'flex', flexDirection: 'column', gap: 'var(--space-3)', minWidth: 0, boxSizing: 'border-box',
        padding: 'var(--space-4)', borderRadius: 'var(--radius-3)', border: '1px solid var(--border-default)', background: 'var(--surface-subtle)',
      }}
    >
      <Flex align="center" gap="2">
        <MaterialIcon name="monitoring" size={18} color="var(--text-secondary)" />
        <Text asChild size="3" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
          <h2 id={headingId} dir="auto" style={{ margin: 0 }}>{title}</h2>
        </Text>
      </Flex>
      {body}
      {changes && definition && wanted ? (
        <DashboardChange
          {...changes} definition={definition} suggestedIn={suggestedIn} ready={allAnswered(tiles) && !writing}
          described={draft.phase === 'open' && draft.described} onGone={() => setAsNew(true)}
        />
      ) : null}
      {saving.phase === 'refused' ? <Text as="p" role="alert" size="2" style={{ margin: 0, color: 'var(--red-11)' }}>{saving.words}</Text> : null}
      {saving.phase === 'saved' ? (
        <Flex align="center" gap="3" wrap="wrap">
          <Text role="status" size="2" style={{ color: 'var(--text-primary)' }}>{saving.savedBefore ? t('dashboards.card.savedBefore') : t('dashboards.card.saved')}</Text>
          <Button asChild variant="soft" size="1" className="touch-size">
            <Link href={dashboardHref(saving.dashboard.id)}>{t('dashboards.card.open')}</Link>
          </Button>
        </Flex>
      ) : savable && draft.described ? (
        <LoadingButton
          size="2" className="touch-size" loading={saving.phase === 'sending'} loadingLabel={t('action.saving')} onClick={() => void save()}
          style={{ alignSelf: 'flex-start' }}
        >
          {t('dashboards.card.save')}
        </LoadingButton>
      ) : savable ? line(t('dashboards.tile.notDescribed')) : null}
    </section>
  );
}
