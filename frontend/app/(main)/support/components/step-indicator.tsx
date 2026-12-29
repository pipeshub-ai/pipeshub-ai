'use client';

import { Fragment } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

// A state's fill and its text on one line, so the contrast check reads the text against its own fill.
const STEP_MARK = {
  current: { border: 'none', background: 'var(--accent-9)', color: 'var(--accent-contrast)' },
  done: { border: 'none', background: 'var(--accent-a3)', color: 'var(--accent-11)' },
  todo: { border: '1px solid var(--gray-a7)', background: 'transparent', color: 'var(--text-secondary)' },
} as const;

/** Where the person is in Contact support: choose the area, then give the details. */
export function StepIndicator({ current }: { current: 1 | 2 }) {
  const { t } = useTranslation();
  const steps = [t('support.steps.area'), t('support.steps.details')];

  return (
    <Flex asChild align="center" gap="2">
      <ol style={{ margin: 0, padding: 0, listStyle: 'none' }}>
        {steps.map((label, index) => {
          const number = index + 1;
          const isDone = number < current;
          const isCurrent = number === current;
          return (
            <Fragment key={label}>
              {index > 0 && <li aria-hidden="true" style={{ width: 32, height: 1, background: 'var(--border-default)' }} />}
              <Flex asChild align="center" gap="2">
                <li aria-current={isCurrent ? 'step' : undefined}>
                  <Flex
                    aria-hidden="true"
                    align="center"
                    justify="center"
                    flexShrink="0"
                    className="eased"
                    style={{
                      width: 20,
                      height: 20,
                      boxSizing: 'border-box',
                      borderRadius: '50%',
                      fontSize: 'var(--font-size-1)',
                      fontWeight: 500,
                      ...STEP_MARK[isCurrent ? 'current' : isDone ? 'done' : 'todo'],
                    }}
                  >
                    {isDone ? <MaterialIcon name="check" size={14} /> : number}
                  </Flex>
                  <Text
                    size="2"
                    weight={isCurrent ? 'medium' : 'regular'}
                    style={{ color: isCurrent ? 'var(--text-primary)' : 'var(--text-secondary)' }}
                  >
                    {label}
                  </Text>
                </li>
              </Flex>
            </Fragment>
          );
        })}
      </ol>
    </Flex>
  );
}
