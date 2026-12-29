'use client';

import React, { forwardRef, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Box, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { chatSlots } from '@/config';
import { MentionIcon } from '@/chat/components/mention-icon';
import { MentionMenu, useMentionPhoneLayout, type MentionMenuHandle, type MentionPick } from '@/chat/components/mention-menu';
import type { ComposerTriggerContext, ComposerTriggerMenu, MentionGroupsContext, MentionGroupsResult } from '@/chat/chat-extension';
import type { ComposerMentionContext } from '@/chat/components/composer/composer-input.types';
import type { ChatKnowledgeFilters } from '@/chat/types';
import {
  activeMentionQuery,
  caretAfterMention,
  chipDeletionRange,
  insertMention,
  locateMentions,
  mentionChipBounds,
  mentionChipRemoval,
  mentionLabel,
  retainedMentions,
  withUniqueLabel,
  type ActiveMention,
  type MentionNode,
} from '@/chat/utils/node-mentions';

const MENU_MAX_HEIGHT = 340;
// The phone's menu spans the screen, above the keyboard, with this much on each side.
const PHONE_GUTTER = 8;

const NO_GROUPS: MentionGroupsResult = { groups: [] };
const useNoMentionGroups = (_ctx: MentionGroupsContext): MentionGroupsResult => NO_GROUPS;
const useNoComposerTrigger = (_ctx: ComposerTriggerContext): ComposerTriggerMenu | null => null;

/** The typed text a menu runs on, as it stood when something was ticked from it, and the menu it belongs to. */
interface TypedToken {
  start: number;
  typed: string;
  owner: 'mention' | 'host';
}

interface Box2D {
  left: number;
  top: number;
  width: number;
  height: number;
}

interface HoveredChip {
  id: string;
  start: number;
  name: string;
  label: string;
  /** The line of the chip under the pointer, and the chip's last line, where its remove button sits. */
  line: Box2D;
  last: Box2D;
  text: string;
}

export interface MentionParent {
  nodeType: string;
  id: string;
}

interface MentionComposerFieldProps {
  value: string;
  mentions: readonly MentionNode[];
  onChange: (value: string) => void;
  onMentionsChange: (mentions: MentionNode[]) => void;
  onKeyDown?: (event: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  onFocus?: () => void;
  onBlur?: () => void;
  onInput?: (event: React.FormEvent<HTMLTextAreaElement>) => void;
  placeholder?: string;
  readOnly?: boolean;
  multiline?: boolean;
  /** Search under this node. Omitted, `@` searches every node the user can reach. */
  parent?: MentionParent | null;
  /** `@` is plain text: no menu opens. */
  mentionsOff?: boolean;
  /** The chat's scope: with it, the menu's checkboxes tick nodes into it. */
  selection?: ChatKnowledgeFilters;
  onSelectionChange?: (next: ChatKnowledgeFilters) => void;
  /** Where the composer sits, and the sources its menu lists first. */
  context?: ComposerMentionContext;
  style?: React.CSSProperties;
  'aria-label'?: string;
  /** Read after the name: the hints the empty box rotates through, which its drawn hint hides from assistive tech. */
  'aria-description'?: string;
  /** Another listbox the field drives while its own menu is closed (the /command menu, SLASH1). */
  listboxControls?: string;
  listboxActiveDescendant?: string;
  'data-testid'?: string;
}

export const MentionComposerField = forwardRef<HTMLTextAreaElement, MentionComposerFieldProps>(
  function MentionComposerField(
    {
      value,
      mentions,
      onChange,
      onMentionsChange,
      onKeyDown,
      onFocus,
      onBlur,
      onInput,
      placeholder,
      readOnly,
      multiline = false,
      parent,
      selection,
      mentionsOff,
      onSelectionChange,
      context,
      style,
      'aria-label': ariaLabel,
      'aria-description': ariaDescription,
      listboxControls,
      listboxActiveDescendant,
      'data-testid': testId,
    },
    ref,
  ) {
    const innerRef = useRef<HTMLTextAreaElement | null>(null);
    const backdropRef = useRef<HTMLDivElement | null>(null);
    const removeRef = useRef<HTMLButtonElement | null>(null);
    const { t } = useTranslation();
    const menuRef = useRef<MentionMenuHandle | null>(null);
    // A dismissed `@query` stays closed while the user types on after it.
    const [dismissed, setDismissed] = useState<ActiveMention | null>(null);
    // The same for the host's trigger menu, by the text it ran on.
    const [triggerDismissed, setTriggerDismissed] = useState<Pick<TypedToken, 'start' | 'typed'> | null>(null);
    // Kept with the text it was measured against, so any change to the text hides it.
    const [hovered, setHovered] = useState<HoveredChip | null>(null);
    const [menuBox, setMenuBox] = useState<{ left: number; width: number; bottom: number; maxHeight: number } | null>(null);
    const [caret, setCaret] = useState(0);
    // Ticking scopes the chat; the `@query` ticked from is then not part of the message.
    // Held as it was at the tick: words typed after it, which the query runs on into, are the user's.
    const tickedTokensRef = useRef<TypedToken[]>([]);
    // A pick at a new token keeps the earlier one pending too; a pick at the same token replaces it.
    const tick = (token: TypedToken) => {
      tickedTokensRef.current = [...tickedTokensRef.current.filter((t) => t.start !== token.start || t.owner !== token.owner), token];
    };
    // After the first change of hint, each new one rises into place (the span is keyed by its text). Set before paint,
    // so the first new hint does not show for a frame without it.
    const [hintRises, setHintRises] = useState(false);
    const firstHint = useRef(placeholder);
    useLayoutEffect(() => {
      if (!hintRises && placeholder !== firstHint.current) setHintRises(true);
    }, [placeholder, hintRises]);
    const valueRef = useRef(value);
    useLayoutEffect(() => {
      const prev = valueRef.current;
      valueRef.current = value;
      // Typing on at the end keeps picked tokens pending. Any other edit may have moved or copied their text (the draft
      // alone cannot tell), so their text stays where it is.
      if (tickedTokensRef.current.length > 0 && value !== prev) {
        const atEnd = (innerRef.current?.selectionEnd ?? value.length) === value.length;
        if (!(atEnd && value.startsWith(prev))) tickedTokensRef.current = [];
      }
    }, [value]);
    const listId = useId();
    const descriptionId = useId();
    const isMobile = useMentionPhoneLayout();
    const [activeOption, setActiveOption] = useState<string | undefined>(undefined);
    const onActiveChange = useCallback((id: string | undefined) => setActiveOption(id), []);

    const setRefs = (node: HTMLTextAreaElement | null) => {
      innerRef.current = node;
      if (typeof ref === 'function') ref(node);
      else if (ref) ref.current = node;
    };

    const active = readOnly || mentionsOff ? null : activeMentionQuery(value, caret);
    const dismissedIntact =
      dismissed !== null &&
      value.slice(dismissed.start, dismissed.start + dismissed.query.length + 1) === `@${dismissed.query}`;
    const menuOpen =
      active !== null &&
      !(dismissed && dismissedIntact && dismissed.start === active.start && active.query.startsWith(dismissed.query));
    useEffect(() => {
      if (dismissed && !dismissedIntact) setDismissed(null);
    }, [dismissed, dismissedIntact]);
    const spans = useMemo(() => locateMentions(value, mentions), [value, mentions]);
    // A plain field holds source chips only; `richItems: false` tells the groups' provider so.
    const useMentionGroups = chatSlots?.useMentionGroups ?? useNoMentionGroups;
    const useComposerTrigger = chatSlots?.useComposerTrigger ?? useNoComposerTrigger;
    // `@` and the host's trigger never both open: the host is asked only while `@` is not.
    const triggerMenu = useComposerTrigger({
      value,
      caret,
      enabled: !readOnly && active === null && listboxControls === undefined,
      // An agent's or a project's scope rides in the context, where the field's own selection is unset.
      selection: selection ?? context?.sourceScope ?? undefined,
      surface: context?.surface ?? 'chat',
    });
    const triggerDismissedIntact =
      triggerDismissed !== null &&
      value.slice(triggerDismissed.start, triggerDismissed.start + triggerDismissed.typed.length) === triggerDismissed.typed;
    const triggerOpen =
      !readOnly &&
      active === null && listboxControls === undefined &&
      triggerMenu !== null &&
      triggerMenu.groups.some((group) => group.items.length > 0) &&
      !(
        triggerDismissed &&
        triggerDismissedIntact &&
        triggerDismissed.start === triggerMenu.start &&
        triggerMenu.typed.startsWith(triggerDismissed.typed)
      );
    useEffect(() => {
      if (triggerDismissed && !triggerDismissedIntact) setTriggerDismissed(null);
    }, [triggerDismissed, triggerDismissedIntact]);
    const anyMenuOpen = menuOpen || triggerOpen;
    const extraGroups = useMentionGroups({
      query: menuOpen && active ? active.query : '',
      enabled: menuOpen,
      richItems: false,
      surface: context?.surface ?? 'chat',
    });

    // However the menu the tick came from closes (Escape, a click elsewhere, no more matches, the other menu opening), its typed text goes.
    useEffect(() => {
      const closing = tickedTokensRef.current.filter((t) => !(t.owner === 'host' ? triggerOpen : menuOpen));
      if (closing.length === 0) return;
      tickedTokensRef.current = tickedTokensRef.current.filter((t) => !closing.includes(t));
      const draft = valueRef.current;
      // Ranges read against the draft as it is, then merged, so one removal never shifts another.
      const ranges: [number, number][] = [];
      for (const token of closing) {
        const { start, typed } = token;
        if (draft.slice(start, start + typed.length) !== typed) continue;
        let end = start + typed.length;
        if (end < draft.length && !/\s/.test(draft[end] ?? '')) continue;
        // Take one following space with it, so no double space is left behind.
        if ((start === 0 || /\s/.test(draft[start - 1] ?? '')) && draft[end] === ' ') end += 1;
        ranges.push([start, end]);
      }
      const merged: [number, number][] = [];
      for (const [start, end] of ranges.sort((a, b) => a[0] - b[0])) {
        const last = merged[merged.length - 1];
        if (last && start < last[1]) last[1] = Math.max(last[1], end);
        else merged.push([start, end]);
      }
      const changed = merged.length > 0;
      let text = draft;
      const field = innerRef.current;
      let next = field?.selectionStart ?? text.length;
      // Last first, so an earlier range's position still holds.
      for (const [start, end] of merged.reverse()) {
        text = text.slice(0, start) + text.slice(end);
        next = next > start ? Math.max(start, next - (end - start)) : next;
      }
      if (!changed) return;
      onChange(text);
      setDismissed(null);
      setTriggerDismissed(null);
      setCaret(next);
      if (field && document.activeElement === field) {
        requestAnimationFrame(() => field.setSelectionRange(next, next));
      }
    }, [menuOpen, triggerOpen, onChange]);

    const placeMenu = () => {
      const el = innerRef.current;
      if (!el) return;
      const shell = el.closest('[data-composer-shell]') ?? el;
      const rect = shell.getBoundingClientRect();
      const phone = isMobile && typeof window !== 'undefined';
      setMenuBox({
        left: phone ? PHONE_GUTTER : rect.left,
        width: phone ? window.innerWidth - PHONE_GUTTER * 2 : rect.width,
        bottom: window.innerHeight - rect.top + 8,
        maxHeight: Math.max(160, Math.min(MENU_MAX_HEIGHT, rect.top - 16)),
      });
    };

    // The composer moves without scrolling or resizing (a chip added, content below it changing),
    // so the menu follows it frame by frame while open; placed before paint so it never shows where it last was.
    useLayoutEffect(() => {
      if (!anyMenuOpen) return;
      let frame = 0;
      let last = '';
      const follow = () => {
        const el = innerRef.current;
        const rect = (el?.closest('[data-composer-shell]') ?? el)?.getBoundingClientRect();
        const key = rect ? `${rect.left}|${rect.top}|${rect.width}|${window.innerHeight}` : '';
        if (key !== last) {
          last = key;
          placeMenu();
        }
        frame = requestAnimationFrame(follow);
      };
      follow();
      return () => cancelAnimationFrame(frame);
    }, [anyMenuOpen]);

    const replaceToken = (keep: string) => {
      const field = innerRef.current;
      const cursor = field?.selectionStart ?? value.length;
      const token = activeMentionQuery(value, cursor);
      if (!token) return;
      onChange(`${value.slice(0, token.start)}${keep}${value.slice(cursor)}`);
      const pos = token.start + keep.length;
      setCaret(pos);
      if (keep) setDismissed(null);
      requestAnimationFrame(() => {
        field?.focus();
        field?.setSelectionRange(pos, pos);
      });
    };

    const closeMenu = () => {
      if (triggerOpen && triggerMenu) setTriggerDismissed({ start: triggerMenu.start, typed: triggerMenu.typed });
      else setDismissed(active);
    };
    // Names have spaces, so a query runs on past one; once it has a space and matches nothing, the user is writing on.
    const onNoMatches = () => {
      if (active && /\s/.test(active.query)) closeMenu();
    };

    const pickFromMenu = (picked: MentionPick) => {
      // Only sources become chips in a plain field.
      if (picked.kind === 'source') pick(picked.node);
    };

    const pick = (mention: MentionNode) => {
      const field = innerRef.current;
      const cursor = field?.selectionStart ?? value.length;
      const token = activeMentionQuery(value, cursor);
      if (!token) return;
      const node = withUniqueLabel(mention, mentions);
      const next = insertMention(value, token.start, cursor, node);
      onChange(next);
      onMentionsChange(locateMentions(next, [...mentions, node]).map((span) => span.node));
      setDismissed(null);
      const pos = caretAfterMention(token.start, node);
      requestAnimationFrame(() => {
        field?.focus();
        field?.setSelectionRange(pos, pos);
      });
    };

    // Cuts `[start, end)` out of the text, keeping the caret where it was relative to what is left.
    const removeRange = (start: number, end: number, caretAt: number) => {
      const next = value.slice(0, start) + value.slice(end);
      onChange(next);
      onMentionsChange(retainedMentions(next, mentions));
      setHovered(null);
      const pos = caretAt >= end ? caretAt - (end - start) : Math.min(caretAt, start);
      setCaret(pos);
      const field = innerRef.current;
      if (field && document.activeElement === field) {
        requestAnimationFrame(() => field.setSelectionRange(pos, pos));
      }
    };

    const removeChip = (id: string, start: number) => {
      const span = locateMentions(value, mentions).find((candidate) => candidate.node.id === id && candidate.start === start);
      if (!span) return;
      const range = mentionChipRemoval(value, span);
      removeRange(range.start, range.end, innerRef.current?.selectionStart ?? range.start);
    };

    const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
      if (anyMenuOpen) {
        const at = event.currentTarget.selectionStart ?? value.length;
        const caretAtEnd = at >= value.length || /\s/.test(value[at] ?? '');
        if (menuRef.current?.keyDown(event, caretAtEnd)) return;
        if (event.key === 'Escape') {
          event.preventDefault();
          closeMenu();
          return;
        }
      }
      if (!readOnly && (event.key === 'Backspace' || event.key === 'Delete')) {
        const from = event.currentTarget.selectionStart ?? value.length;
        const to = event.currentTarget.selectionEnd ?? from;
        const range = chipDeletionRange(value, mentions, from, to, event.key);
        if (range) {
          event.preventDefault();
          removeRange(range.start, range.end, range.start);
          return;
        }
      }
      onKeyDown?.(event);
    };

    const syncScroll = () => {
      const field = innerRef.current;
      const backdrop = backdropRef.current;
      if (!field || !backdrop) return;
      backdrop.scrollTop = field.scrollTop;
      backdrop.scrollLeft = field.scrollLeft;
      setHovered(null);
    };

    // The textarea covers the chips, so which one the pointer is over is worked out from the backdrop.
    const trackHover = (event: React.MouseEvent) => {
      const backdrop = backdropRef.current;
      const box = backdrop?.parentElement?.getBoundingClientRect();
      if (!backdrop || !box) return;
      const local = (rect: DOMRect): Box2D => ({
        left: rect.left - box.left,
        top: rect.top - box.top,
        width: rect.width,
        height: rect.height,
      });
      for (const chip of backdrop.querySelectorAll<HTMLElement>('[data-mention-id]')) {
        const rects = Array.from(chip.getClientRects());
        const line = rects.find(
          (rect) =>
            event.clientX >= rect.left && event.clientX <= rect.right && event.clientY >= rect.top && event.clientY <= rect.bottom,
        );
        const last = rects[rects.length - 1];
        if (!line || !last) continue;
        const next: HoveredChip = {
          id: chip.dataset.mentionId ?? '',
          start: Number(chip.dataset.mentionStart),
          name: chip.dataset.mentionName ?? '',
          label: chip.dataset.mentionLabel ?? '',
          line: local(line),
          last: local(last),
          text: value,
        };
        setHovered((prev) =>
          prev &&
          prev.id === next.id &&
          prev.start === next.start &&
          prev.line.left === next.line.left &&
          prev.line.top === next.line.top &&
          prev.text === value
            ? prev
            : next,
        );
        return;
      }
      setHovered(null);
    };

    const textStyle: React.CSSProperties = {
      fontSize: style?.fontSize ?? 'var(--font-size-2)',
      lineHeight: style?.lineHeight ?? (multiline ? 1.5 : '20px'),
      fontFamily: style?.fontFamily ?? 'Manrope, sans-serif',
      // A textarea does not inherit these and the backdrop does; they must match glyph for glyph.
      fontWeight: style?.fontWeight ?? 400,
      letterSpacing: style?.letterSpacing ?? 'normal',
      whiteSpace: multiline ? 'pre-wrap' : 'pre',
      overflowWrap: 'break-word',
      wordBreak: 'break-word',
      padding: 0,
      margin: 0,
    };

    let cursor = 0;
    const highlighted: React.ReactNode[] = [];
    spans.forEach((span) => {
      const chip = mentionChipBounds(value, span);
      if (chip.start > cursor) highlighted.push(value.slice(cursor, chip.start));
      highlighted.push(
        <span
          key={`${span.node.id}-${span.start}`}
          className="kb-mention-token"
          data-mention-id={span.node.id}
          data-mention-start={span.start}
          data-mention-name={span.node.name}
          data-mention-label={mentionLabel(span.node)}
        >
          {chip.start < span.start ? (
            <span className="kb-mention-lead">
              {value.slice(chip.start, span.start)}
              <span className="kb-mention-icon">
                <MentionIcon
                  nodeType={span.node.nodeType}
                  connector={span.node.connector}
                  extension={span.node.extension}
                  mimeType={span.node.mimeType}
                  name={span.node.name}
                />
              </span>
            </span>
          ) : null}
          {value.slice(span.start, chip.end)}
        </span>,
      );
      cursor = chip.end;
    });
    if (cursor < value.length) highlighted.push(value.slice(cursor));

    const menu = anyMenuOpen && menuBox && (active || triggerMenu)
      ? createPortal(
          <Box
            data-composer-popover=""
            onMouseDown={(event) => event.preventDefault()}
            style={{
              position: 'fixed',
              left: menuBox.left,
              width: menuBox.width,
              bottom: menuBox.bottom,
              zIndex: 'var(--z-panel)',
              background: 'var(--surface-raised)',
              border: '1px solid var(--border-subtle)',
              borderRadius: 'var(--radius-3)',
              boxShadow: 'var(--shadow-4)',
              padding: 6,
              boxSizing: 'border-box',
              display: 'flex',
              flexDirection: 'column',
            }}
          >
            <MentionMenu
              // One menu per kind, so a drill-in opened under `@` is not carried over to the host's rows.
              key={active ? 'mention' : 'host'}
              ref={menuRef}
              query={active ? active.query : (triggerMenu?.query ?? '')}
              parent={parent}
              selection={selection}
              onSelectionChange={
                onSelectionChange
                  ? (next) => {
                      if (active) tick({ start: active.start, typed: `@${active.query}`, owner: 'mention' });
                      onSelectionChange(next);
                    }
                  : undefined
              }
              onPick={
                active
                  ? pickFromMenu
                  : (picked) => {
                      // The host's rows; the text the menu ran on goes when the menu closes.
                      if (picked.kind !== 'item' || !triggerMenu) return;
                      tick({ start: triggerMenu.start, typed: triggerMenu.typed, owner: 'host' });
                      triggerMenu.onPick(picked.item);
                    }
              }
              onNoMatches={onNoMatches}
              onClearQuery={() => replaceToken('@')}
              maxHeight={menuBox.maxHeight - 14}
              listId={listId}
              onActiveChange={onActiveChange}
              groups={active ? extraGroups.groups : (triggerMenu?.groups ?? [])}
              footer={active ? extraGroups.footer : (triggerMenu?.footer ?? null)}
              manualHighlight={!active}
              listLabel={active ? undefined : triggerMenu?.label}
              sources={
                active
                  ? {
                      preferred: context?.preferredSources,
                      first: Boolean(context?.sourcesFirst || extraGroups.sourcesFirst),
                      onlyUnder: context?.onlyUnder,
                      projectFiles: context?.projectFiles,
                    }
                  : { hidden: true }
              }
            />
          </Box>,
          // Inside the theme root, so Radix tokens and components (the checkboxes) are styled.
          document.querySelector('.radix-themes') ?? document.body,
        )
      : null;

    return (
      <div style={{ position: 'relative', flex: 1, minWidth: 0, width: multiline ? '100%' : undefined }}>
        {menu}
        {hovered && hovered.text === value && hovered.label !== hovered.name && (
          <Tooltip key={`${hovered.id}|${hovered.line.left}|${hovered.line.top}`} content={hovered.name} open side="top">
            <span aria-hidden style={{ position: 'absolute', ...hovered.line, pointerEvents: 'none' }} />
          </Tooltip>
        )}
        {hovered && hovered.text === value && !readOnly && (
          <button
            ref={removeRef}
            type="button"
            tabIndex={-1}
            className="kb-mention-remove"
            aria-label={t('chat.mentionRemove', { name: hovered.name, defaultValue: 'Remove {{name}}' })}
            // Keeps focus, and the caret, in the textarea.
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => removeChip(hovered.id, hovered.start)}
            onMouseLeave={(event) => {
              if (event.relatedTarget !== innerRef.current) setHovered(null);
            }}
            style={{
              left: hovered.last.left + hovered.last.width - 18,
              top: hovered.last.top + (hovered.last.height - 16) / 2,
            }}
          >
            <MaterialIcon name="close" size={12} color="currentColor" />
          </button>
        )}
        {ariaDescription && (
          <span id={descriptionId} hidden>
            {ariaDescription}
          </span>
        )}
        {!value && placeholder && !readOnly && (
          <span
            key={placeholder}
            className={hintRises ? 'chat-placeholder-shimmer chat-placeholder-rise' : 'chat-placeholder-shimmer'}
            aria-hidden="true"
          >
            {placeholder}
          </span>
        )}
        {value && (
          <div
            ref={backdropRef}
            className="chat-input-backdrop"
            aria-hidden
            style={{
              ...textStyle,
              position: 'absolute',
              inset: 0,
              overflow: 'hidden',
              pointerEvents: 'none',
              color: readOnly ? (typeof style?.color === 'string' ? style.color : 'var(--text-placeholder)') : 'var(--text-primary)',
            }}
          >
            {highlighted}
          </div>
        )}
        <textarea
          ref={setRefs}
          className="chat-input-textarea"
          data-testid={testId}
          value={value}
          readOnly={readOnly}
          rows={1}
          aria-label={ariaLabel}
          aria-describedby={ariaDescription ? descriptionId : undefined}
          // A textarea can't be a combobox: it stays a textbox, tied to the menu by aria-controls and aria-activedescendant.
          aria-autocomplete="list"
          aria-controls={anyMenuOpen ? listId : listboxControls}
          aria-activedescendant={anyMenuOpen ? activeOption : listboxActiveDescendant}
          placeholder={placeholder}
          onChange={(event) => {
            onChange(event.target.value);
            setCaret(event.target.selectionStart ?? event.target.value.length);
          }}
          onSelect={(event) => setCaret(event.currentTarget.selectionStart ?? value.length)}
          onKeyDown={handleKeyDown}
          onKeyUp={(event) => {
            setCaret(event.currentTarget.selectionStart ?? value.length);
            placeMenu();
          }}
          onClick={(event) => {
            setCaret(event.currentTarget.selectionStart ?? value.length);
            placeMenu();
          }}
          onFocus={onFocus}
          onBlur={() => {
            if (anyMenuOpen) closeMenu();
            onBlur?.();
          }}
          onScroll={syncScroll}
          onMouseMove={trackHover}
          onMouseLeave={(event) => {
            if (!(event.relatedTarget instanceof Node && removeRef.current?.contains(event.relatedTarget))) setHovered(null);
          }}
          onInput={onInput}
          style={{
            ...style,
            ...textStyle,
            width: '100%',
            display: 'block',
            border: 'none',
            outline: 'none',
            resize: 'none',
            background: 'transparent',
            position: 'relative',
            color: value ? 'transparent' : (readOnly ? style?.color : 'var(--text-primary)'),
            WebkitTextFillColor: value ? 'transparent' : undefined,
            caretColor: 'var(--text-primary)',
          }}
        />
      </div>
    );
  },
);
