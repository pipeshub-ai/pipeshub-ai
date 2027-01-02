'use client';

import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { Box, Button, Callout, Flex, Grid, IconButton, Select, Text, TextField, VisuallyHidden } from '@radix-ui/themes';
import { closestCenter, DndContext, MouseSensor, TouchSensor, useSensor, useSensors, type DragEndEvent } from '@dnd-kit/core';
import { rectSortingStrategy, SortableContext, useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { useTranslation } from 'react-i18next';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toast } from '@/lib/store/toast-store';
import { ConfirmationDialog } from '@/workspace/components';
import { DashboardsApi } from '../api';
import { canRemove, changed, moveTile, TITLE_MOST } from '../edit';
import { formatNumber } from '../format';
import { accessEnded, readersAsked, reasonOf } from '../sharing-words';
import { allDescribed } from '../tile-words';
import type { OwnDashboard, ReadersAsked, SentencePart, TileDefinition, TileWidth } from '../types';
import { ConsentDialog } from './consent-dialog';
import { Page, PageHeader } from './page-header';
import { Sentence } from './sentence';
import { spanOf } from './tile-grid';

const WIDTHS: TileWidth[] = ['third', 'half', 'full'];

/** What has the focus after the tiles have changed their places. */
type Focus = { tile: string; on: 'tile' | 'earlier' | 'later' };

interface TileEditorProps {
  tile: TileDefinition;
  place: number;
  count: number;
  sentence: SentencePart[];
  removable: boolean;
  onChange: (part: Pick<TileDefinition, 'title'> | Pick<TileDefinition, 'width'>) => void;
  onMove: (to: number, on: 'earlier' | 'later') => void;
  onRemove: () => void;
}

/** One tile as something to change: its name, its place and its width. What it counts is said, and stays. */
function TileEditor({ tile, place, count, sentence, removable, onChange, onMove, onRemove }: TileEditorProps) {
  const { t } = useTranslation();
  const errorId = useId();
  const { setNodeRef, setActivatorNodeRef, listeners, transform, transition, isDragging } = useSortable({ id: tile.id });
  const title = tile.title ?? '';
  const name = title.trim() || t('dashboards.tile.untitled');
  const nameless = title.trim() === '';
  const step = (on: 'earlier' | 'later') => {
    const to = on === 'earlier' ? place - 1 : place + 1;
    const end = to < 0 || to >= count;
    return (
      <IconButton
        variant="soft" color="gray" size="2" className="touch-size"
        data-focus={`${tile.id} ${on}`}
        aria-label={t(`dashboards.edit.${on}`, { title: name })}
        // Not `disabled`: the focus would be lost at the end of the way.
        aria-disabled={end || undefined}
        onClick={() => {
          if (!end) onMove(to, on);
        }}
        style={end ? { opacity: 0.5 } : undefined}
      >
        <MaterialIcon name={on === 'earlier' ? 'arrow_upward' : 'arrow_downward'} size={18} />
      </IconButton>
    );
  };
  return (
    <Box
      asChild
      gridColumn={{ initial: '1 / -1', md: spanOf(tile.width) }}
      minWidth="0"
    >
      <li
        ref={setNodeRef}
        tabIndex={-1}
        data-focus={`${tile.id} tile`}
        aria-label={t('dashboards.edit.place', { title: name, place: formatNumber(place + 1), count: formatNumber(count) })}
        style={{
          transform: CSS.Translate.toString(transform), transition, position: 'relative', zIndex: isDragging ? 1 : undefined,
          display: 'flex', flexDirection: 'column', gap: 'var(--space-3)', boxSizing: 'border-box', padding: 'var(--space-4)',
          borderRadius: 'var(--radius-3)', border: '1px dashed var(--border-default)', background: 'var(--surface-raised)',
        }}
      >
        <Flex align="center" gap="2">
          {/* For a mouse or a finger; the arrows do the same for everybody. */}
          <span
            ref={setActivatorNodeRef}
            {...listeners}
            aria-hidden="true"
            data-testid={`drag-${tile.id}`}
            className="touch-size"
            style={{ cursor: isDragging ? 'grabbing' : 'grab', touchAction: 'none', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 } as CSSProperties}
          >
            <MaterialIcon name="drag_indicator" size={18} color="var(--text-secondary)" />
          </span>
          <TextField.Root
            size="2"
            dir="auto"
            value={title}
            maxLength={TITLE_MOST}
            aria-label={t('dashboards.edit.tileTitle')}
            aria-invalid={nameless || undefined}
            aria-describedby={nameless ? errorId : undefined}
            onChange={(event) => onChange({ title: event.target.value })}
            className="touch-size"
            style={{ flex: 1, minWidth: 0 }}
          />
        </Flex>
        {nameless ? <Text id={errorId} size="1" style={{ color: 'var(--red-11)' }}>{t('dashboards.edit.needsTitle')}</Text> : null}
        {sentence.length > 0 ? <Sentence parts={sentence} /> : null}
        <Flex align="center" gap="2" wrap="wrap" mt="auto">
          {step('earlier')}
          {step('later')}
          <Select.Root size="2" value={tile.width ?? 'full'} onValueChange={(width) => onChange({ width: width as TileWidth })}>
            <Select.Trigger variant="soft" color="gray" className="touch-size" aria-label={t('dashboards.edit.width', { title: name })} />
            <Select.Content>
              {WIDTHS.map((width) => <Select.Item key={width} value={width}>{t(`dashboards.edit.widths.${width}`)}</Select.Item>)}
            </Select.Content>
          </Select.Root>
          {removable ? (
            <IconButton variant="soft" color="red" size="2" className="touch-size" aria-label={t('dashboards.edit.remove', { title: name })} onClick={onRemove}>
              <MaterialIcon name="delete" size={18} />
            </IconButton>
          ) : null}
        </Flex>
      </li>
    </Box>
  );
}

export interface EditDashboardProps {
  /** As it was when the person began. */
  dashboard: OwnDashboard;
  /** Another version is there by now. */
  outdated: boolean;
  onClose: () => void;
  /** Reads the dashboard again; what is changed here and not saved is gone. */
  onReload: () => void;
}

/** Name, order, width and removal. What a tile counts is changed in the chat. */
export function EditDashboard({ dashboard, outdated, onClose, onReload }: EditDashboardProps) {
  const { t } = useTranslation();
  const definition = dashboard.definition!;
  const [title, setTitle] = useState(definition.title);
  const [tiles, setTiles] = useState(definition.tiles);
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState<'changed' | 'failed' | null>(null);
  /** What would throw the changes away, and waits for a yes. */
  const [leaving, setLeaving] = useState<'close' | 'reload' | null>(null);
  const [toConfirm, setToConfirm] = useState<ReadersAsked | null>(null);
  const [spoken, setSpoken] = useState('');
  const titleField = useRef<HTMLInputElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const loadButton = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const focus = useRef<Focus | null>(null);
  const titleErrorId = useId();
  const sensors = useSensors(useSensor(MouseSensor, { activationConstraint: { distance: 4 } }), useSensor(TouchSensor));

  const next = changed(definition, title, tiles);
  const touched = JSON.stringify(next) !== JSON.stringify(definition);
  const complete = next.title !== '' && next.tiles.every((tile) => tile.title);
  const said = new Map((dashboard.description?.tiles ?? []).map((d) => [d.tile, d.sentence ?? []]));
  const described = allDescribed(tiles, dashboard.description?.tiles ?? []);
  const lost = outdated || failure === 'changed';

  useEffect(() => {
    if (!touched) return;
    const ask = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', ask);
    return () => window.removeEventListener('beforeunload', ask);
  }, [touched]);

  // The menu that led here is gone, and the focus with it.
  useEffect(() => titleField.current?.focus(), []);

  // Save is off while it saves, and loses the focus with that.
  useLayoutEffect(() => {
    if (failure && document.activeElement === document.body) (loadButton.current ?? saveButton.current)?.focus();
  }, [failure]);

  // A tile that changes its place loses the focus with it.
  useLayoutEffect(() => {
    const at = focus.current;
    focus.current = null;
    if (at) list.current?.querySelector<HTMLElement>(`[data-focus="${at.tile} ${at.on}"]`)?.focus();
  }, [tiles]);

  const move = (id: string, to: number, on?: 'earlier' | 'later') => {
    if (on) focus.current = { tile: id, on };
    const moved = moveTile(tiles, id, to);
    setTiles(moved);
    const place = moved.findIndex((tile) => tile.id === id);
    setSpoken(t('dashboards.edit.place', { title: moved[place].title ?? '', place: formatNumber(place + 1), count: formatNumber(moved.length) }));
  };
  const remove = (id: string) => {
    const place = tiles.findIndex((tile) => tile.id === id);
    const left = tiles.filter((tile) => tile.id !== id);
    focus.current = { tile: left[Math.min(place, left.length - 1)].id, on: 'tile' };
    setTiles(left);
    setSpoken(t('dashboards.edit.removed', { title: tiles[place].title ?? '' }));
  };
  const dropped = ({ active, over }: DragEndEvent) => {
    // A tile that was held before the save can be dragged while it is on its way.
    if (!saving && over && over.id !== active.id) move(String(active.id), tiles.findIndex((tile) => tile.id === over.id));
  };

  const save = async (confirmAudience?: number) => {
    if (saving) return;
    setSaving(true);
    setFailure(null);
    try {
      await DashboardsApi.save(dashboard.id, { version: dashboard.version, shareRevision: dashboard.shareRevision, definition: next, confirmAudience });
      toast.success(t('dashboards.edit.saved'));
      onReload();
    } catch (error) {
      const asked = readersAsked(error);
      setToConfirm(asked);
      // Not theirs any more, or gone: the page says so when it opens it again.
      if (accessEnded(error)) onReload();
      else {
        if (!asked) setFailure(reasonOf(error) === 'version_changed' ? 'changed' : 'failed');
        setSaving(false);
      }
    }
  };

  return (
    <Page>
      <PageHeader title={t('dashboards.edit.heading')}>
        <Button variant="soft" color="gray" size="1" className="touch-size" disabled={saving} onClick={() => (touched ? setLeaving('close') : onClose())}>
          {t('action.cancel')}
        </Button>
        <LoadingButton ref={saveButton} size="1" className="touch-size" loading={saving} disabled={!touched || !complete || !described || lost} onClick={() => void save()}>
          {t('action.save')}
        </LoadingButton>
      </PageHeader>
      <VisuallyHidden role="status">{spoken}</VisuallyHidden>
      {/* Changed while it is on its way, it would be lost with the answer, or agreed to without having been asked about. */}
      <div inert={saving} style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 'var(--space-3) var(--space-4) var(--space-6)' }}>
        {lost || failure ? (
          <Callout.Root role="alert" color="amber" size="1" mb="3">
            <Callout.Icon><MaterialIcon name="warning" size={18} /></Callout.Icon>
            <Callout.Text>{lost ? t('dashboards.edit.changedMeanwhile') : t('dashboards.edit.failed')}</Callout.Text>
            {lost ? (
              <Button ref={loadButton} variant="soft" color="gray" size="1" className="touch-size" onClick={() => (touched ? setLeaving('reload') : onReload())} style={{ justifySelf: 'start', gridColumn: 2 }}>
                {t('dashboards.edit.load')}
              </Button>
            ) : null}
          </Callout.Root>
        ) : null}
        <Flex asChild direction="column" gap="1" mb="3" maxWidth="480px">
          <label>
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.list.name')}</Text>
            <TextField.Root
              ref={titleField}
              size="2"
              dir="auto"
              value={title}
              maxLength={TITLE_MOST}
              aria-invalid={next.title === '' || undefined}
              aria-describedby={next.title === '' ? titleErrorId : undefined}
              onChange={(event) => setTitle(event.target.value)}
              className="touch-size"
            />
          </label>
        </Flex>
        {next.title === '' ? <Text as="p" id={titleErrorId} size="1" mb="3" style={{ color: 'var(--red-11)' }}>{t('dashboards.edit.needsTitle')}</Text> : null}
        <Text as="p" size="1" mb="3" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.edit.hint')}</Text>
        {described ? null : <Text as="p" size="2" mb="3">{t('dashboards.tile.notDescribed')}</Text>}
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          onDragEnd={dropped}
          // Its own words are English; the status above says where the tile is now.
          accessibility={{ announcements: { onDragStart: () => undefined, onDragOver: () => undefined, onDragEnd: () => undefined, onDragCancel: () => undefined }, screenReaderInstructions: { draggable: '' } }}
        >
          <SortableContext items={tiles.map((tile) => tile.id)} strategy={rectSortingStrategy}>
            <Grid asChild columns={{ initial: '1', md: '6' }} gap="3">
              <ul ref={list} aria-label={t('dashboards.edit.tiles')} style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                {tiles.map((tile, place) => (
                  <TileEditor
                    key={tile.id}
                    tile={tile}
                    place={place}
                    count={tiles.length}
                    sentence={said.get(tile.id) ?? []}
                    removable={canRemove(tiles, tile.id)}
                    onChange={(part) => setTiles((now) => now.map((one) => (one.id === tile.id ? { ...one, ...part } : one)))}
                    onMove={(to, on) => move(tile.id, to, on)}
                    onRemove={() => remove(tile.id)}
                  />
                ))}
              </ul>
            </Grid>
          </SortableContext>
        </DndContext>
      </div>
      <ConfirmationDialog
        open={leaving !== null}
        onOpenChange={(open) => {
          if (!open) setLeaving(null);
        }}
        size="compact"
        title={t('dashboards.edit.discardTitle')}
        message={t('dashboards.edit.discardMessage')}
        confirmLabel={t('dashboards.edit.discard')}
        cancelLabel={t('dashboards.edit.keepEditing')}
        confirmVariant="danger"
        returnFocus
        onConfirm={leaving === 'reload' ? onReload : onClose}
      />
      <ConsentDialog
        asked={toConfirm}
        definition={definition}
        saving={saving}
        returnTo={() => saveButton.current}
        onCancel={() => setToConfirm(null)}
        onConfirm={(revision) => void save(revision)}
      />
    </Page>
  );
}
