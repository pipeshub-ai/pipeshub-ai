'use client';

import React from 'react';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { answerChoiceName, type AnswerChoicesBlock } from '../../answer-choices';
import type { CitationMaps } from './response-tabs/citations/types';

interface AnswerChoicesProps {
  block: AnswerChoicesBlock;
  /** The message's own citations: the only source of an option's name. */
  citationMaps?: CitationMaps;
  disabled?: boolean;
  /** A pick: the option's id and its place in the block (1-based). The name shown is never sent. */
  onChoose: (optionId: string, number: number) => void;
}

/**
 * The choices under a finished answer (both engines): the label is the server's text, each option is named from the
 * message's own readable citations, else "Option N". Ids only come from the server; picking sends the option's id.
 */
export function AnswerChoices({ block, citationMaps, disabled = false, onChoose }: AnswerChoicesProps) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-4)' }} data-testid="answer-choices">
      <Text size="1" color="gray" weight="medium">
        {block.label}
      </Text>
      <Flex role="group" aria-label={block.label} gap="2" wrap="wrap">
        {block.options.map((option, index) => {
          const name = answerChoiceName(option, citationMaps) ?? t('answerChoices.option', { number: index + 1 });
          return (
            <Button
              key={option.id}
              variant="outline"
              color="gray"
              size="2"
              radius="full"
              disabled={disabled}
              onClick={() => onChoose(option.id, index + 1)}
              data-testid="answer-choice"
              style={{ height: 'auto', minHeight: 44, whiteSpace: 'normal', textAlign: 'left', cursor: disabled ? 'default' : 'pointer' }}
            >
              {name}
            </Button>
          );
        })}
      </Flex>
    </Flex>
  );
}
