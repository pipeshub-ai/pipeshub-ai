'use client';

import React, { forwardRef, useState } from 'react';
import { Flex, Separator } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { IconSwap } from '@/app/components/ui/icon-swap';
import { useCopyText } from '@/lib/hooks/use-copy-text';

interface SelectionActionsProps extends Omit<React.ComponentPropsWithoutRef<'div'>, 'color'> {
  /** The words selected: what Copy copies. */
  text: string;
  onReply?: () => void;
  onAsk?: () => void;
}

/**
 * The bar over selected text: Reply and Ask {{productName}} for someone who may write, Copy for everyone. Whoever draws
 * it says what the first two do and where it sits. Pressing on it keeps the selection, which the browser would clear.
 */
export const SelectionActions = forwardRef<HTMLDivElement, SelectionActionsProps>(function SelectionActions(
  { text, onReply, onAsk, style, ...rest },
  ref,
) {
  const { t } = useTranslation();
  // Other words selected next have not been copied.
  const [copiedText, setCopiedText] = useState<string | null>(null);
  const { copied, copy } = useCopyText();
  const showCopied = copied && copiedText === text;
  return (
    <Flex
      {...rest}
      ref={ref}
      role="group"
      align="center"
      aria-label={t('chat.selectionActions.label')}
      onMouseDown={(e) => e.preventDefault()}
      style={{
        padding: 'calc(var(--space-1) * 0.75)',
        borderRadius: 'var(--radius-3)',
        backgroundColor: 'var(--surface-subtle)',
        border: '1px solid var(--border-default)',
        boxShadow: 'var(--shadow-4)',
        whiteSpace: 'nowrap',
        userSelect: 'none',
        ...style,
      }}
    >
      {onReply && (
        <Button intent="quiet" size="sm" type="button" icon="reply" onClick={onReply}>
          {t('chat.selectionActions.reply')}
        </Button>
      )}
      {onReply && onAsk && <Divider />}
      {onAsk && (
        <Button intent="quiet" size="sm" type="button" icon="auto_awesome" onClick={onAsk}>
          {t('chat.selectionActions.ask')}
        </Button>
      )}
      {(onReply || onAsk) && <Divider />}
      <Button
        intent="quiet"
        size="sm"
        type="button"
        onClick={() => {
          void copy(text).then((ok) => {
            if (ok) setCopiedText(text);
          });
        }}
      >
        <IconSwap from="content_copy" to="check" swapped={showCopied} />
        {showCopied ? t('chat.selectionActions.copied') : t('chat.copy')}
      </Button>
    </Flex>
  );
});

/** The line between two actions. */
function Divider() {
  return (
    <Separator
      orientation="vertical"
      size="1"
      style={{ marginInline: 'calc(var(--space-1) / 2)', backgroundColor: 'var(--fill-active)' }}
    />
  );
}
