import type React from 'react';
import type { ChatKnowledgeFilters } from '@/chat/types';
import type { MentionParent } from '@/chat/components/mention-composer-field';
import type { MentionNode } from '@/chat/utils/node-mentions';
import type { MentionSurface } from '@/chat/chat-extension';

/** What the `@` menu needs to know about the composer it opens in. */
export interface ComposerMentionContext {
  surface: MentionSurface;
  /** Sources the menu lists first: an agent's or a project's own. */
  preferredSources?: readonly MentionNode[] | null;
  /** Sources come before the other groups (a page about sources). */
  sourcesFirst?: boolean;
  /** The sources a send is scoped to when the field carries no selection of its own (an agent's or a project's). */
  sourceScope?: ChatKnowledgeFilters | null;
  /** The only sources the menu lists and searches under (a project's); see `MentionSourcesOptions.onlyUnder`. */
  onlyUnder?: readonly MentionNode[] | null;
  /** The project's own collection, listed as "Project files". */
  projectFiles?: string | null;
}

export interface ComposerValue {
  text: string;
}

export interface ComposerInputHandle {
  focus(): void;
  clear(): void;
  setText(t: string): void;
  /** Types text at the caret as the user would. */
  insertText(text: string): void;
  getValue(): ComposerValue;
}

export interface ComposerInputProps {
  value: string;
  interim?: string;
  readOnly?: boolean;
  placeholder: string;
  maxHeightPx?: number;
  onChange(text: string): void;
  onKeyDown(e: React.KeyboardEvent): void;
  onFocus?(): void;
  onBlur?(): void;
  ariaLabel: string;
  /** What the field also tells assistive tech, unchanged while its visible hint rotates (the hints, in order). */
  ariaDescription?: string;
  /** Knowledge nodes embedded with `@`. Without `onMentionsChange`, `@` is plain text. */
  mentions?: readonly MentionNode[];
  onMentionsChange?(mentions: MentionNode[]): void;
  /** `@` searches under this node; omitted, it searches every node the user can reach. */
  mentionParent?: MentionParent | null;
  /** `@` is plain text: no menu opens. */
  mentionsOff?: boolean;
  /** The chat's scope: with it, the `@` menu's checkboxes tick nodes into it. */
  mentionSelection?: ChatKnowledgeFilters;
  onMentionSelectionChange?(next: ChatKnowledgeFilters): void;
  mentionContext?: ComposerMentionContext;
  /** Another listbox the field drives while its own menu is closed (the /command menu). */
  listboxControls?: string;
  listboxActiveDescendant?: string;
}
