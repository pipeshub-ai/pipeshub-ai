'use client';

import { useEffect, useState } from 'react';
import { Button, DropdownMenu, Flex, IconButton, Select, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { FilterOp, GraphSchema, SearchFilter } from '../types';
import { loadHistory, pushHistory, type HistoryEntry } from '../history';

const FIELD = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
/** The "type a field" choice of the field list; a space keeps it from ever being a real field name. */
const OTHER = ' other';
const ID_ONLY = [{ name: 'id', type: 'string' }];

interface Props {
  schema: GraphSchema | null;
  collection: string | null;
  busy: boolean;
  /** Phone width: the field and comparison fold behind a toggle. */
  compact?: boolean;
  /** Fields seen on loaded nodes, per collection (for collections whose schema declares none). */
  seenFields: Record<string, string[]>;
  onCollection: (c: string) => void;
  onSearch: (collection: string, filter?: SearchFilter) => void;
}

/**
 * The query: a collection, then optionally one field compared to a value. "id" looks a node up by its key. No query
 * language: what can be asked is what the server's bounded reads answer.
 */
export function QueryBar({ schema, collection, busy, compact, seenFields, onCollection, onSearch }: Props) {
  const { t } = useTranslation();
  const [field, setField] = useState('id');
  const [op, setOp] = useState<FilterOp>('eq');
  const [value, setValue] = useState('');
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const [showFilter, setShowFilter] = useState(false);
  const [custom, setCustom] = useState(false);
  const filterShown = !compact || showFilter;
  // The field list: what the collection's schema declares, then what loaded nodes showed, then "other" to type one.
  const declared = schema?.nodeCollections.find((c) => c.name === collection)?.fields ?? ID_ONLY;
  const declaredNames = new Set(declared.map((f) => f.name));
  const seen = (collection ? seenFields[collection] ?? [] : []).filter((f) => !declaredNames.has(f));
  const known = declaredNames.has(field) || seen.includes(field);
  const pickCollection = (c: string) => {
    const names = new Set([...(schema?.nodeCollections.find((x) => x.name === c)?.fields ?? ID_ONLY).map((f) => f.name), ...(seenFields[c] ?? [])]);
    if (!names.has(field)) {
      setField('id');
      setCustom(false);
    }
    onCollection(c);
  };
  useEffect(() => setHistory(loadHistory()), []);

  const fieldOk = FIELD.test(field);
  const canRun = Boolean(collection) && (!value.trim() || fieldOk) && !busy;
  const run = () => {
    if (!collection || !canRun) return;
    const filter = value.trim() ? { field, op, value: value.trim() } : undefined;
    setHistory(pushHistory({ collection, filter }));
    onSearch(collection, filter);
  };

  return (
    <Flex align="center" gap="2" wrap="wrap" style={{ flex: 1, minWidth: 0 }}>
      <Select.Root value={collection ?? undefined} onValueChange={pickCollection} size="2">
        <Select.Trigger placeholder={t('dataExplorer.query.collection')} aria-label={t('dataExplorer.query.collection')} style={{ minWidth: 140 }} />
        <Select.Content position="popper">
          {(schema?.nodeCollections ?? []).map((c) => <Select.Item key={c.name} value={c.name}>{c.name}</Select.Item>)}
        </Select.Content>
      </Select.Root>
      {compact ? (
        <IconButton size="2" variant={showFilter ? 'solid' : 'soft'} color="gray" onClick={() => setShowFilter((v) => !v)}
                    aria-label={t('dataExplorer.query.filterToggle')} aria-pressed={showFilter}>
          <MaterialIcon name="tune" size={18} />
        </IconButton>
      ) : null}
      {filterShown ? (<>
      {custom ? (
        <TextField.Root
          size="2"
          value={field}
          autoFocus
          onChange={(e) => setField(e.target.value)}
          aria-label={t('dataExplorer.query.field')}
          placeholder={t('dataExplorer.query.field')}
          color={fieldOk ? undefined : 'red'}
          style={{ width: 160 }}
        >
          <TextField.Slot side="right">
            <IconButton size="1" variant="ghost" color="gray" aria-label={t('dataExplorer.query.pickField')} title={t('dataExplorer.query.pickField')}
                        onClick={() => { setCustom(false); if (!known) setField('id'); }}>
              <MaterialIcon name="list" size={14} />
            </IconButton>
          </TextField.Slot>
        </TextField.Root>
      ) : (
        <Select.Root value={field} onValueChange={(v) => { if (v === OTHER) setCustom(true); else setField(v); }} size="2">
          <Select.Trigger aria-label={t('dataExplorer.query.field')} style={{ width: 160 }} />
          <Select.Content position="popper" style={{ maxHeight: 360 }}>
            <Select.Group>
              <Select.Label>{t('dataExplorer.query.fieldsDeclared')}</Select.Label>
              {declared.map((f) => <Select.Item key={f.name} value={f.name}>{f.name}</Select.Item>)}
            </Select.Group>
            {seen.length ? (<>
              <Select.Separator />
              <Select.Group>
                <Select.Label>{t('dataExplorer.query.fieldsSeen')}</Select.Label>
                {seen.map((f) => <Select.Item key={f} value={f}>{f}</Select.Item>)}
              </Select.Group>
            </>) : null}
            {/* A field from the history or typed earlier, not in either list, still shows as chosen. */}
            {!known ? <Select.Item value={field}>{field}</Select.Item> : null}
            <Select.Separator />
            <Select.Item value={OTHER}>{t('dataExplorer.query.fieldOther')}</Select.Item>
          </Select.Content>
        </Select.Root>
      )}
      <Select.Root value={op} onValueChange={(v) => setOp(v as FilterOp)} size="2">
        <Select.Trigger aria-label={t('dataExplorer.query.op')} style={{ width: 120 }} />
        <Select.Content position="popper">
          <Select.Item value="eq">{t('dataExplorer.query.ops.eq')}</Select.Item>
          <Select.Item value="prefix">{t('dataExplorer.query.ops.prefix')}</Select.Item>
          <Select.Item value="contains">{t('dataExplorer.query.ops.contains')}</Select.Item>
        </Select.Content>
      </Select.Root>
      </>) : null}
      <TextField.Root
        size="2"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter') run(); }}
        placeholder={t('dataExplorer.query.value')}
        aria-label={t('dataExplorer.query.value')}
        style={{ flex: 1, minWidth: 160 }}
      >
        <TextField.Slot><MaterialIcon name="search" size={16} /></TextField.Slot>
      </TextField.Root>
      <Button size="2" onClick={run} disabled={!canRun} loading={busy}>
        {value.trim() ? t('dataExplorer.query.search') : t('dataExplorer.query.sample')}
      </Button>
      <DropdownMenu.Root>
        <DropdownMenu.Trigger>
          <IconButton size="2" variant="soft" color="gray" aria-label={t('dataExplorer.query.history')} disabled={!history.length}>
            <MaterialIcon name="history" size={18} />
          </IconButton>
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="end">
          {history.map((h, i) => (
            <DropdownMenu.Item
              key={i}
              onSelect={() => {
                onCollection(h.collection);
                setCustom(false);
                if (h.filter) {
                  setField(h.filter.field);
                  setOp(h.filter.op);
                  setValue(h.filter.value);
                }
                onSearch(h.collection, h.filter);
              }}
            >
              <Text size="2">
                <Text weight="medium">{h.collection}</Text>
                {h.filter ? <Text color="gray"> · {h.filter.field} {t(`dataExplorer.query.ops.${h.filter.op}`)} “{h.filter.value}”</Text> : null}
              </Text>
            </DropdownMenu.Item>
          ))}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    </Flex>
  );
}
