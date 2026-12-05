'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { useChatStore } from '../../store';
import { answerChoiceMessage, type AnswerChoicesBlock } from '../../answer-choices';
import { chooseAnswerChoice } from '../../answer-choice-send';
import { AnswerChoices } from './answer-choices';
import type { CitationMaps } from './response-tabs/citations/types';

/**
 * The latest answer's choices, wired to the active chat: a pick is sent as a follow-up carrying the block and option ids.
 * The follow-up's text is the block's label and the option's number, never the name shown for it (a record's title).
 */
export function AnswerChoicesSlot({ block, citationMaps }: { block: AnswerChoicesBlock; citationMaps?: CitationMaps }) {
  const slotId = useChatStore((s) => s.activeSlotId);
  const { t } = useTranslation();
  const busy = useChatStore((s) => (s.activeSlotId ? (s.slots[s.activeSlotId]?.isStreaming ?? false) : false));
  return (
    <AnswerChoices
      block={block}
      citationMaps={citationMaps}
      disabled={busy || slotId === null}
      onChoose={(optionId, number) => {
        const message = answerChoiceMessage(block.label, t('answerChoices.option', { number }));
        if (slotId !== null) void chooseAnswerChoice(slotId, block, optionId, message).catch(() => undefined);
      }}
    />
  );
}
