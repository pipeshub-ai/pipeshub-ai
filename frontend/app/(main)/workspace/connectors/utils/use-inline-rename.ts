'use client';

import { useState, useRef, useCallback, useEffect } from 'react';
import { useToastStore } from '@/lib/store/toast-store';
import { isRequestCancelledError } from '@/lib/api/api-error';
import { asSentence } from '@/lib/api/error-description';
import { serverReason } from './failure-messages';
import { useTranslation } from 'react-i18next';
import { ConnectorsApi } from '../api';
import { useConnectorsStore } from '../store';

export const INLINE_RENAME_MAX_LENGTH = 128;

const INPUT_PADDING_BUFFER = 24;

interface UseInlineRenameOptions {
  connectorId: string;
  currentName: string;
  onRenamed?: (name: string) => void;
}

export function useInlineRename({ connectorId, currentName, onRenamed }: UseInlineRenameOptions) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const renameConnectorInstance = useConnectorsStore((s) => s.renameConnectorInstance);

  const [isEditing, setIsEditing] = useState(false);
  const [editValue, setEditValue] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const measureRef = useRef<HTMLSpanElement>(null);
  const [inputWidth, setInputWidth] = useState<number | undefined>(undefined);
  const cancelledRef = useRef(false);
  const nameRef = useRef<HTMLDivElement>(null);
  // Closed with Enter or Escape: the focus goes back to the name, and not when the reader left for something else.
  const returnFocusRef = useRef(false);
  /** Why the last save was refused; the field stays open with the typed name until it is saved or cancelled. */
  const [renameError, setRenameError] = useState<string | null>(null);
  // The name that was refused: leaving the field with it unchanged does not send it again.
  const refusedValueRef = useRef<string | null>(null);

  const measureTextWidth = useCallback((text: string) => {
    if (measureRef.current) {
      measureRef.current.textContent = text || ' ';
      return measureRef.current.offsetWidth;
    }
    return undefined;
  }, []);

  useEffect(() => {
    if (isEditing && inputRef.current) {
      inputRef.current.focus();
      inputRef.current.select();
    } else if (!isEditing && returnFocusRef.current) {
      returnFocusRef.current = false;
      if (document.activeElement === document.body) nameRef.current?.focus();
    }
  }, [isEditing]);

  const startEditing = useCallback(() => {
    cancelledRef.current = false;
    returnFocusRef.current = false;
    refusedValueRef.current = null;
    setRenameError(null);
    const name = currentName;
    setEditValue(name);
    setIsEditing(true);
    const width = measureTextWidth(name);
    if (width !== undefined) {
      setInputWidth(width + INPUT_PADDING_BUFFER);
    }
  }, [currentName, measureTextWidth]);

  const cancelEditing = useCallback(() => {
    cancelledRef.current = true;
    refusedValueRef.current = null;
    setRenameError(null);
    setEditValue(currentName);
    setIsEditing(false);
  }, [currentName]);

  const saveRename = useCallback(
    async ({ retry = false }: { retry?: boolean } = {}) => {
      if (cancelledRef.current) return;
      if (!connectorId || isBusy) return;

      const trimmed = editValue.trim();
      if (!trimmed || trimmed === currentName) {
        refusedValueRef.current = null;
        setRenameError(null);
        setIsEditing(false);
        return;
      }
      if (!retry && trimmed === refusedValueRef.current) return;

      setIsBusy(true);
      let closeField = false;
      try {
        await ConnectorsApi.updateConnectorInstanceName(connectorId, trimmed);
        closeField = true;
        refusedValueRef.current = null;
        setRenameError(null);
        renameConnectorInstance(connectorId, trimmed);
        onRenamed?.(trimmed);
        addToast({
          variant: 'success',
          title: t('workspace.connectors.settingsTab.renameSuccess'),
          duration: 3000,
        });
      } catch (error: unknown) {
        if (isRequestCancelledError(error)) {
          closeField = true;
        } else {
          // Keep the typed name and say why, so it can be corrected instead of typed again.
          refusedValueRef.current = trimmed;
          setRenameError(serverReason(error) || asSentence(t('workspace.connectors.settingsTab.renameErrorGeneric')));
        }
      } finally {
        setIsBusy(false);
        if (closeField) setIsEditing(false);
      }
    },
    [connectorId, currentName, editValue, isBusy, renameConnectorInstance, onRenamed, addToast, t]
  );

  // The field is disabled while saving, which drops focus; give it back after a refusal.
  // Only when nothing else took it: a save started by leaving the field for another
  // control must not pull the reader (and their typing) back here.
  useEffect(() => {
    if (!renameError || isBusy || !isEditing) return;
    const active = typeof document === 'undefined' ? null : document.activeElement;
    if (active && active !== document.body && active !== inputRef.current) return;
    inputRef.current?.focus();
  }, [renameError, isBusy, isEditing]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      // Enter and Escape belong to the input method while it composes a word; Safari reports the
      // confirming Enter with isComposing false but keyCode 229.
      if (e.nativeEvent.isComposing || e.keyCode === 229) return;
      returnFocusRef.current = e.key === 'Enter' || e.key === 'Escape';
      if (e.key === 'Enter') {
        e.preventDefault();
        e.stopPropagation();
        void saveRename({ retry: true });
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        cancelEditing();
      }
    },
    [saveRename, cancelEditing]
  );

  const handleChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      setEditValue(e.target.value);
      const width = measureTextWidth(e.target.value);
      if (width !== undefined) {
        setInputWidth(width + INPUT_PADDING_BUFFER);
      }
    },
    [measureTextWidth]
  );

  return {
    isEditing,
    editValue,
    isBusy,
    renameError,
    inputRef,
    nameRef,
    measureRef,
    inputWidth,
    startEditing,
    cancelEditing,
    saveRename,
    handleKeyDown,
    handleChange,
  };
}
