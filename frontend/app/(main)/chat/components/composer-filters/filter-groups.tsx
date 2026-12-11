'use client';

import type { ReactNode } from 'react';
import type { ChatKnowledgeFilters } from '@/chat/types';

/** One row of an extra group in the Filters popover. */
export interface ComposerFilterRow {
  id: string;
  label: string;
  /** A second, quieter piece of text after the name. */
  description?: string;
  icon?: ReactNode;
  checked: boolean;
}

/**
 * One more group of results under the popover's search field, after People. The group already holds only the rows
 * that match the typed text; the popover lists them, handles the keys and calls `onToggle`.
 */
export interface ComposerFilterGroup {
  key: string;
  label: string;
  rows: ComposerFilterRow[];
  status: 'ready' | 'loading' | 'error';
  /** Said in place of the rows: no match, a failed load, or why the rows cannot be ticked. */
  message?: string;
  /** The rows are shown but cannot be ticked. */
  disabled?: boolean;
  onToggle: (id: string) => void;
}

/** One chosen value of an extra group, shown as a chip under the field. */
export interface ComposerFilterChosen {
  key: string;
  label: string;
  icon?: ReactNode;
  /** The value drawn as the product's own chip for this kind, in place of the plain pill. */
  chip?: ReactNode;
  remove: () => void;
}

/** One applied clause for the "Answer only from" row above the message ("Author is any of 2 people"), cleared with its own ✕. */
export interface ComposerFilterClause {
  key: string;
  /** A Material icon name. */
  icon: string;
  label: string;
  op: string;
  value: ReactNode;
  /** The whole phrase, for the chip's accessible name and tooltip. */
  text: string;
  clear: () => void;
}

export interface ComposerFilterGroupsInput {
  /** What is typed in the field. */
  query: string;
  /** The popover is open: groups may load their rows. Closed, only `chosen` and the words are needed. */
  open: boolean;
  /** What the composer has picked from the apps panel. */
  selection?: ChatKnowledgeFilters;
}

export interface ComposerFilterExtras {
  groups: ComposerFilterGroup[];
  /** Every chosen value of the extra groups. They count toward the button's badge and the footer. */
  chosen: ComposerFilterChosen[];
  /** The chosen values as clauses of the "Answer only from" row, one per kind. */
  clauses: ComposerFilterClause[];
  /** The field's label and placeholder, when the groups change what it searches. */
  searchLabel?: string;
  /** The Filters button's tooltip, when the groups change what it filters by. */
  tooltip?: string;
  /** The toast's second line after "Clear all". */
  clearedDescription?: string;
  /** Clears every chosen value of the extra groups. Returns what puts them back (the toast's Undo). */
  clearAll: () => () => void;
}

const NONE: ComposerFilterExtras = Object.freeze({
  groups: [],
  chosen: [],
  clauses: [],
  clearAll: () => () => undefined,
}) as ComposerFilterExtras;

/**
 * Extra groups for the Filters popover's search field (a hook slot, plugged in through `@/config`). Here: none, so the
 * popover searches people only.
 */
export function useComposerFilterGroups(_input: ComposerFilterGroupsInput): ComposerFilterExtras {
  return NONE;
}
