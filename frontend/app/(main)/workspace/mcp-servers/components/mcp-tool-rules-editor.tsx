'use client';

import { useEffect, useId, useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Flex, SegmentedControl, Text, TextField, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { toastApiFailure } from '@/lib/api/error-toast';
import { McpServersApi } from '../api';
import type { McpToolRuleCaps } from '@/config';
import {
  ownRulesToSave,
  startingRule,
  stricterRule,
  toolDisplayName,
  toolRuleRows,
  type McpRuleTool,
  type ToolRuleSource,
} from '../tool-rules';
import type { McpToolKind, McpToolRule, McpToolRules } from '../types';

const RULES: McpToolRule[] = ['allow', 'ask', 'block'];
// A rule someone can only look at: what the call will do, at a glance.
const RULE_COLORS = { allow: 'green', ask: 'amber', block: 'red' } as const satisfies Record<McpToolRule, string>;
type GroupId = McpToolKind | 'notOffered';
const GROUPS: Array<{ id: GroupId; hint?: string }> = [
  { id: 'destructive', hint: 'workspace.mcpServers.toolRules.groupHint.destructive' },
  { id: 'write' },
  { id: 'read', hint: 'workspace.mcpServers.toolRules.groupHint.read' },
  { id: 'notOffered' },
];
// Fewer tools than this are easier to scan than to search.
const SEARCH_FROM = 10;

function groupOf(row: McpRuleTool): GroupId {
  if (row.offered === false) return 'notOffered';
  return row.kind ?? 'write';
}

/** Where a list's rules are read and saved. */
export interface ToolRulesApi {
  /** `canEdit` false: the caller may only look at them. */
  get: (instanceId: string) => Promise<McpToolRules & { canEdit?: boolean }>;
  save: (instanceId: string, rules: McpToolRules) => Promise<unknown>;
}

/** An MCP server's: the person's own rules, which they always edit. */
const MCP_RULES_API: ToolRulesApi = {
  get: (instanceId) => McpServersApi.getMyToolRules(instanceId),
  save: (instanceId, rules) => McpServersApi.updateMyToolRules(instanceId, rules),
};

export interface ToolRulesEditorOptions {
  api?: ToolRulesApi;
  /** Only the listed tools have rules. An MCP server's list can change, so a rule for a tool it
   * doesn't offer now is kept and shown; a toolset's list is its own, so such a rule is dropped. */
  listedOnly?: boolean;
  /** Where the tools come from, which decides the rule a tool starts at. */
  source?: ToolRuleSource;
  /** Rules the person's can only make stricter. */
  caps?: McpToolRuleCaps | null;
}

const NO_CAPS: Record<string, McpToolRule> = {};

/** The cap on one tool; a tool named like an object's own property (`toString`) has none unless one is set. */
function capOf(capRules: Record<string, McpToolRule>, name: string): McpToolRule | undefined {
  return Object.prototype.hasOwnProperty.call(capRules, name) ? capRules[name] : undefined;
}

export interface McpToolRulesEditor {
  loading: boolean;
  loadError: string | null;
  saving: boolean;
  canEdit: boolean;
  rows: McpRuleTool[];
  /** The rule as shown: the stricter of the person's and the cap, else where the tool starts. */
  rule: (row: McpRuleTool) => McpToolRule;
  /** The caps the rules are under, if any. */
  caps?: McpToolRuleCaps | null;
  setRule: (name: string, rule: McpToolRule) => void;
  /** Tools whose rule would change on save. */
  changes: number;
  discard: () => void;
  /** Saves and reports success; a failure is toasted and the changes are kept. Refused (false, nothing sent, the
   * reason toasted) while the caps are loading or failed to load. */
  save: () => Promise<boolean>;
}

/** Loads, edits and saves the rules for one server's or toolset's tools (by default, the caller's
 * own rules for an MCP server). `tools` is what it offers now. */
export function useToolRulesEditor(
  instanceId: string,
  tools: McpRuleTool[],
  enabled = true,
  { api = MCP_RULES_API, listedOnly = false, source = 'mcp', caps = null }: ToolRulesEditorOptions = {}
): McpToolRulesEditor {
  const capRules = caps?.rules ?? NO_CAPS;
  const { t } = useTranslation();
  const [savedRules, setSavedRules] = useState<Record<string, McpToolRule>>({});
  const [rules, setRules] = useState<Record<string, McpToolRule>>({});
  const [canEdit, setCanEdit] = useState(true);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!enabled || !instanceId) return;
    let cancelled = false;
    setSavedRules({});
    setRules({});
    setLoadError(null);
    setLoading(true);
    api
      .get(instanceId)
      .then((saved) => {
        if (cancelled) return;
        setSavedRules(saved.tools ?? {});
        setRules(saved.tools ?? {});
        setCanEdit(saved.canEdit !== false);
      })
      .catch((error) => {
        if (cancelled) return;
        const fallback = t('workspace.mcpServers.toolRules.loadError');
        // Only the server's words (filtered), never the text of an error our own code threw.
        setLoadError(isProcessedError(error) ? getUserFacingErrorMessage(error, fallback) : fallback);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, instanceId, api]);

  const rows = useMemo(() => {
    const listed = listedOnly ? tools : toolRuleRows(tools, [...Object.keys(rules), ...Object.keys(capRules)]);
    // A person's rule on a capped tool is kept even where it equals the starting rule: an Ask under an Allow
    // the cap sets is the person's choice, and dropping it would let the Allow run the tool unasked.
    if (capRules === NO_CAPS) return listed;
    return listed.map((row) => (capOf(capRules, row.name) === undefined ? row : { ...row, keepRule: true }));
  }, [listedOnly, tools, rules, capRules]);

  const changes = useMemo(() => {
    const before = ownRulesToSave(rows, savedRules, source).tools;
    const after = ownRulesToSave(rows, rules, source).tools;
    return [...new Set([...Object.keys(before), ...Object.keys(after)])].filter((name) => before[name] !== after[name]).length;
  }, [rows, savedRules, rules, source]);

  const save = async (): Promise<boolean> => {
    // Without the caps, a rule `keepRule` protects could be dropped.
    if (caps?.loading || caps?.error) {
      toast.error(t('workspace.mcpServers.toolRules.saveError'), {
        description: caps.error ?? t('workspace.mcpServers.toolRules.saveWaitForRules'),
      });
      return false;
    }
    setSaving(true);
    try {
      await api.save(instanceId, ownRulesToSave(rows, rules, source));
      setSavedRules(rules);
      toast.success(t('workspace.mcpServers.toolRules.saved'));
      return true;
    } catch (error) {
      toastApiFailure(error, t('workspace.mcpServers.toolRules.saveError'));
      return false;
    } finally {
      setSaving(false);
    }
  };

  return {
    loading: loading || Boolean(caps?.loading),
    loadError: caps?.error ?? loadError,
    saving,
    canEdit,
    rows,
    rule: (row) => stricterRule(rules[row.name], capOf(capRules, row.name)) ?? startingRule(row.kind, source),
    caps,
    // A choice looser than the cap would never apply.
    setRule: (name, rule) => {
      if (stricterRule(rule, capOf(capRules, name)) === rule) setRules((prev) => ({ ...prev, [name]: rule }));
    },
    changes,
    discard: () => setRules(savedRules),
    save,
  };
}

function useSearch(rows: McpRuleTool[]) {
  const [query, setQuery] = useState('');
  const q = query.trim().toLowerCase();
  const shown = q
    ? rows.filter((row) => row.name.toLowerCase().includes(q) || (row.title ?? '').toLowerCase().includes(q))
    : rows;
  return { query, setQuery, shown, searchable: rows.length > SEARCH_FROM };
}

function SearchField({ query, onChange }: { query: string; onChange: (value: string) => void }) {
  const { t } = useTranslation();
  return (
    <TextField.Root size="2" placeholder={t('workspace.mcpServers.toolRules.search')} value={query} onChange={(e) => onChange(e.target.value)}>
      <TextField.Slot>
        <MaterialIcon name="search" size={16} color="var(--gray-11)" />
      </TextField.Slot>
    </TextField.Root>
  );
}

function NoMatch({ onClear }: { onClear: () => void }) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" align="center" gap="2" style={{ padding: 'var(--space-4)' }}>
      <Text size="2" style={{ color: 'var(--gray-11)' }}>
        {t('workspace.mcpServers.toolRules.noMatch')}
      </Text>
      <Button type="button" size="1" variant="ghost" onClick={onClear}>
        {t('workspace.mcpServers.toolRules.clearSearch')}
      </Button>
    </Flex>
  );
}

/** Tools in groups by what they do to data, deleting ones first. */
function Groups({
  rows,
  toolsUnknown,
  maxListHeight,
  renderRow,
}: {
  rows: McpRuleTool[];
  toolsUnknown: boolean;
  maxListHeight?: string;
  renderRow: (row: McpRuleTool) => ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" gap="4" style={maxListHeight ? { maxHeight: maxListHeight, overflowY: 'auto' } : undefined}>
      {GROUPS.map((group) => {
        const members = rows.filter((row) => groupOf(row) === group.id);
        if (members.length === 0) return null;
        return (
          <Flex key={group.id} direction="column" gap="1" data-testid={`tool-group-${group.id}`}>
            <Flex align="baseline" gap="2" mb="1">
              <Text size="1" weight="medium" style={{ color: 'var(--gray-12)' }}>
                {t(
                  toolsUnknown && group.id === 'notOffered'
                    ? 'workspace.mcpServers.toolRules.group.byName'
                    : `workspace.mcpServers.toolRules.group.${group.id}`
                )}{' '}
                · {members.length}
              </Text>
              {group.hint && (
                <Text size="1" style={{ color: 'var(--gray-11)' }}>
                  {t(group.hint)}
                </Text>
              )}
            </Flex>
            {members.map(renderRow)}
          </Flex>
        );
      })}
    </Flex>
  );
}

/** A tool's name, kind and description. Where the kind came from is a tooltip, not more text. */
/** A tool's row: its name (the server's id on hover), and how sure the group it sits in is. The
 * group heading says what it does to data; a row only adds why, when the server didn't say. */
function ToolSummary({ row, caption, captionId }: { row: McpRuleTool; caption?: string; captionId?: string }) {
  const { t } = useTranslation();
  const guessed = row.offered !== false && row.kind && row.kindSource && row.kindSource !== 'server';
  return (
    <Box style={{ minWidth: 0, flex: '1 1 12rem' }}>
      <Flex align="center" gap="1">
        <Text size="2" weight="medium" title={row.name} style={{ color: 'var(--gray-12)', overflowWrap: 'anywhere' }}>
          {toolDisplayName(row.name, row.title)}
        </Text>
        {guessed && (
          <Tooltip content={t(`workspace.mcpServers.toolRules.kindSource.${row.kindSource}`)}>
            <span role="img" aria-label={t(`workspace.mcpServers.toolRules.kindSource.${row.kindSource}`)} style={{ display: 'inline-flex' }}>
              <MaterialIcon name="info" size={14} color="var(--gray-11)" />
            </span>
          </Tooltip>
        )}
      </Flex>
      {row.description && (
        <Text
          as="p"
          size="1"
          style={{
            color: 'var(--gray-11)',
            overflow: 'hidden',
            display: '-webkit-box',
            WebkitLineClamp: 2,
            WebkitBoxOrient: 'vertical',
            overflowWrap: 'anywhere',
          }}
        >
          {row.description}
        </Text>
      )}
      {caption && (
        <Text as="p" size="1" id={captionId} style={{ color: 'var(--gray-11)' }}>
          {caption}
        </Text>
      )}
    </Box>
  );
}

const ROW_STYLE = { padding: 'var(--space-2) var(--space-3)', borderRadius: 'var(--radius-2)', backgroundColor: 'var(--gray-a2)' };

interface McpToolRulesListProps {
  editor: McpToolRulesEditor;
  /** Height the list may take before it scrolls; the panel lets its own body scroll instead. */
  maxListHeight?: string;
  /** The server's list isn't known (not signed in, or it failed): rows are rules set by name. */
  toolsUnknown?: boolean;
}

/** One rule per tool: a control to change it, or, for someone who can't, what it is. */
export function McpToolRulesList({ editor, maxListHeight, toolsUnknown = false }: McpToolRulesListProps) {
  const { t } = useTranslation();
  const { query, setQuery, shown, searchable } = useSearch(editor.rows);
  const idPrefix = useId();

  if (editor.loading) {
    return (
      <ListSkeleton variant="two-line" count={4} statusLabel={t('workspace.mcpServers.toolRules.loading')} />
    );
  }
  if (editor.loadError) {
    return (
      <Text as="p" size="2" role="alert" style={{ color: 'var(--red-11)' }}>
        {editor.loadError}
      </Text>
    );
  }
  if (editor.rows.length === 0) {
    return (
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {t('workspace.mcpServers.toolRules.empty')}
      </Text>
    );
  }

  const { caps } = editor;
  return (
    <Flex direction="column" gap="3">
      {caps?.note && (
        <Text size="1" style={{ color: 'var(--gray-11)' }}>
          {caps.note}
        </Text>
      )}
      {searchable && <SearchField query={query} onChange={setQuery} />}
      {shown.length === 0 ? (
        <NoMatch onClear={() => setQuery('')} />
      ) : (
        <Groups
          rows={shown}
          toolsUnknown={toolsUnknown}
          maxListHeight={maxListHeight}
          renderRow={(row) => {
            const cap = caps ? capOf(caps.rules, row.name) : undefined;
            // A tool's name may hold spaces, which an id list can't.
            const captionId = cap ? `${idPrefix}-cap-${encodeURIComponent(row.name)}` : undefined;
            return (
              <Flex key={row.name} align="center" justify="between" gap="3" wrap="wrap" style={ROW_STYLE}>
                <ToolSummary row={row} caption={cap && caps.describe(cap)} captionId={captionId} />
                {editor.canEdit ? (
                  <SegmentedControl.Root
                    size="1"
                    aria-label={row.name}
                    aria-describedby={captionId}
                    // Equal segments whatever is chosen, so the controls line up down the list; on a
                    // narrow screen they shrink and their labels wrap rather than push the page wide.
                    style={{
                      display: 'grid',
                      gridTemplateColumns: 'repeat(3, minmax(0, 1fr))',
                      flex: '0 1 26rem',
                      minWidth: 0,
                      height: 'auto',
                      minHeight: 'var(--space-5)',
                    }}
                    value={editor.rule(row)}
                    onValueChange={(value) => !editor.saving && editor.setRule(row.name, value as McpToolRule)}
                  >
                    {RULES.map((rule) => {
                      // Radix Themes ignores `disabled` on a segment; `setRule` refuses a choice looser than the cap.
                      const looser = stricterRule(rule, cap) !== rule;
                      return (
                        <SegmentedControl.Item
                          key={rule}
                          value={rule}
                          aria-disabled={looser || undefined}
                          style={{
                            whiteSpace: 'normal',
                            textAlign: 'center',
                            lineHeight: 1.2,
                            ...(looser ? { opacity: 0.5, cursor: 'not-allowed' } : {}),
                          }}
                        >
                          {t(`workspace.mcpServers.toolRules.rule.${rule}`)}
                        </SegmentedControl.Item>
                      );
                    })}
                  </SegmentedControl.Root>
                ) : (
                  <Badge size="2" variant="soft" color={RULE_COLORS[editor.rule(row)]}>
                    {t(`workspace.mcpServers.toolRules.rule.${editor.rule(row)}`)}
                  </Badge>
                )}
              </Flex>
            );
          }}
        />
      )}
    </Flex>
  );
}

/** What a server offers, without rules: an organization server's tools, as an administrator sees them. */
export function McpToolList({ tools, maxListHeight }: { tools: McpRuleTool[]; maxListHeight?: string }) {
  const { t } = useTranslation();
  const { query, setQuery, shown, searchable } = useSearch(tools);
  if (tools.length === 0) {
    return (
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {t('workspace.mcpServers.toolRules.noTools')}
      </Text>
    );
  }
  return (
    <Flex direction="column" gap="3" data-testid="mcp-tool-list">
      {searchable && <SearchField query={query} onChange={setQuery} />}
      {shown.length === 0 ? (
        <NoMatch onClear={() => setQuery('')} />
      ) : (
        <Groups
          rows={shown}
          toolsUnknown={false}
          maxListHeight={maxListHeight}
          renderRow={(row) => (
            <Flex key={row.name} style={ROW_STYLE}>
              <ToolSummary row={row} />
            </Flex>
          )}
        />
      )}
    </Flex>
  );
}
