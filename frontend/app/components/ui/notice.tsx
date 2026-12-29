'use client';

import React from 'react';
import { Callout, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from './MaterialIcon';
import { TONES, type Tone } from './design-config';

export interface NoticeProps extends Omit<React.ComponentPropsWithoutRef<typeof Callout.Root>, 'variant' | 'color' | 'size' | 'title'> {
  /** What kind of message it is (design-config.ts). Default: `info`. */
  tone?: Tone;
  /** A few words in medium weight above the message. */
  title?: React.ReactNode;
  /** Another Material icon than the tone's own; `null` shows none. */
  icon?: string | null;
  /** The next step: a small button at the end of the row, under the text on a phone. */
  action?: React.ReactNode;
  children?: React.ReactNode;
}

/** The one tinted message inside a page, panel or dialog. An error or a warning that appears after an action needs `role="alert"`. */
export const Notice = React.forwardRef<HTMLDivElement, NoticeProps>(function Notice(
  { tone = 'info', title, icon, action, children, ...rest },
  ref,
) {
  const glyph = icon === undefined ? TONES[tone].icon : icon;
  return (
    <Callout.Root ref={ref} {...rest} size="1" variant="surface" color={TONES[tone].color} data-tone={tone}>
      {glyph && (
        <Callout.Icon>
          <MaterialIcon name={glyph} size={16} />
        </Callout.Icon>
      )}
      <Flex align="center" justify="between" gap="3" wrap="wrap" style={{ flex: '1 1 auto', minWidth: 0 }}>
        <Flex direction="column" gap="1" style={{ flex: '1 1 220px', minWidth: 0 }}>
          {title && <Callout.Text weight="medium">{title}</Callout.Text>}
          {children && (
            <Text as="div" size="2" className="rt-CalloutText">
              {children}
            </Text>
          )}
        </Flex>
        {action}
      </Flex>
    </Callout.Root>
  );
});
