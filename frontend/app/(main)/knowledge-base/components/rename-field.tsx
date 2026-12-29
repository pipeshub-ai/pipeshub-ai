'use client';

import React, { useEffect, useRef, useState, type RefObject } from 'react';
import { Box, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

interface RenameFieldProps {
  /** The name to start from, already picked so typing replaces it. */
  name: string;
  /** A file: its extension is left out of the field and put back on save. */
  keepExtension?: boolean;
  /** Called with a changed, non-empty name. The caller reports a failure; the field closes either way. */
  onSave: (name: string) => Promise<void> | void;
  onClose: () => void;
}

/** A name being changed in place (a row, a card, a tree entry, the page title). Enter or leaving saves, Escape gives up. */
export function RenameField({ name, keepExtension = false, onSave, onClose }: RenameFieldProps) {
  const { t } = useTranslation();
  const dot = keepExtension ? name.lastIndexOf('.') : -1;
  const base = dot > 0 ? name.slice(0, dot) : name;
  const [draft, setDraft] = useState(base);
  const input = useRef<HTMLInputElement>(null);
  const done = useRef(false);

  useEffect(() => {
    input.current?.focus();
    input.current?.select();
  }, []);

  const save = async () => {
    // Enter saves, and the field losing the focus while that runs must not save again.
    if (done.current) return;
    done.current = true;
    const next = draft.trim();
    if (next && next !== base) {
      try {
        await onSave(next + name.slice(base.length));
      } catch {
        // The caller has shown why.
      }
    }
    onClose();
  };

  return (
    // The row or card around it opens on a click.
    <Box
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => e.stopPropagation()}
      style={{ flex: '1 1 auto', minWidth: 60, maxWidth: 360 }}
    >
      <TextField.Root
        ref={input}
        size="1"
        value={draft}
        aria-label={t('menu.rename')}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => void save()}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' && e.key !== 'Escape') return;
          e.preventDefault();
          e.stopPropagation();
          if (e.key === 'Enter') {
            void save();
          } else {
            done.current = true;
            onClose();
          }
        }}
        style={{ width: '100%', fontSize: 'var(--font-size-2)' }}
      />
    </Box>
  );
}

/** Gives the row or card the focus back once its rename field is gone, unless the focus has moved elsewhere. */
export function useFocusAfterRename(target: RefObject<HTMLElement | null>, isEditing: boolean) {
  const wasEditing = useRef(false);
  useEffect(() => {
    if (wasEditing.current && !isEditing && document.activeElement === document.body) {
      target.current?.focus({ preventScroll: true });
    }
    wasEditing.current = isEditing;
  }, [target, isEditing]);
}
