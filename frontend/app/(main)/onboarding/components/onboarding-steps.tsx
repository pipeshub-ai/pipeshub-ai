'use client';

import React from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ProgressLine } from '@/app/components/ui/progress-line';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import type { OnboardingStep, OnboardingStepId } from '../types';

interface OnboardingStepsProps {
  steps: OnboardingStep[];
  currentStepId: OnboardingStepId;
}

export function OnboardingSteps({ steps, currentStepId }: OnboardingStepsProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const activeIndex = steps.findIndex((s) => s.id === currentStepId);
  const reached = (index: number) => index <= Math.max(activeIndex, 0);

  if (isMobile) {
    const current = steps[activeIndex];
    return (
      <Flex direction="column" gap="2" pt="3" width="100%" flexShrink="0">
        <Flex gap="1">
          {steps.map((step, index) => (
            <Box key={step.id} flexGrow="1" flexBasis="0">
              <ProgressLine share={reached(index) ? 1 : 0} />
            </Box>
          ))}
        </Flex>
        <Text as="div" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('onboarding.stepOf', {
            current: Math.max(activeIndex, 0) + 1,
            total: steps.length,
            title: current ? t(current.title) : '',
          })}
        </Text>
      </Flex>
    );
  }

  return (
    <Flex asChild gap="4" width="100%" flexShrink="0">
      <ol style={{ margin: 0, padding: 0, listStyle: 'none' }}>
        {steps.map((step, index) => {
          const isCurrent = step.id === currentStepId;
          const isPast = activeIndex !== -1 && index < activeIndex;
          return (
            <Box asChild key={step.id} flexGrow="1" flexBasis="0" minWidth="0">
              <li aria-current={isCurrent ? 'step' : undefined}>
                <ProgressLine share={reached(index) ? 1 : 0} />
                <Flex align="center" gap="1" mt="2">
                  {isPast && <MaterialIcon name="check" size={16} color="var(--accent-11)" />}
                  <Text size="2" weight="medium" style={{ color: isCurrent ? 'var(--text-primary)' : 'var(--text-secondary)' }}>
                    {t(step.title)}
                  </Text>
                </Flex>
                <Text as="p" size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t(step.description)}
                </Text>
              </li>
            </Box>
          );
        })}
      </ol>
    </Flex>
  );
}
