'use client';

import React from 'react';
import { Box, Flex, Grid } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { ShimmerBar, SrLabel, TextLine } from '@/app/components/data-display/page-skeletons';

/** Tag widths (px) of a typical provider: LLM, Embedding, Image, TTS, STT. */
const TAG_WIDTHS = [38, 80, 50, 38, 38];

/** Loading rows shaped like `ProviderRow` (two columns) or a configured model's row (one column). */
export function ModelRowsSkeleton({
  variant,
  count,
  label,
  hideCapabilityBadges = false,
}: {
  variant: 'provider' | 'configured';
  count: number;
  label: string;
  hideCapabilityBadges?: boolean;
}) {
  const isProvider = variant === 'provider';
  return (
    <Grid
      role="status"
      aria-busy="true"
      columns={isProvider ? { initial: '1', md: '2' } : '1'}
      gap={isProvider ? '3' : '2'}
      style={{ width: '100%', position: 'relative' }}
    >
      <SrLabel label={label} />
      {Array.from({ length: count }).map((_, i) => {
        const d = i * 70;
        return (
          <Card key={i} padding={isProvider ? 'md' : 'sm'}>
            <Flex
              direction={isProvider ? { initial: 'column', sm: 'row' } : 'row'}
              align={isProvider ? { initial: 'stretch', sm: 'center' } : 'center'}
              justify="between"
              gap="3"
            >
              <Flex align="center" gap="3" style={{ minWidth: 0, flex: 1 }}>
                <ShimmerBar width={40} height={40} radius="var(--radius-2)" delay={d} />
                <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
                  <TextLine width={isProvider ? 96 : 180} lh={20} delay={d + 30} />
                  {isProvider ? (
                    <>
                      <TextLine width={84} lh={16} delay={d + 50} />
                      {!hideCapabilityBadges && (
                        <Flex gap="1" wrap="wrap" mt="1">
                          {TAG_WIDTHS.map((w, n) => (
                            <ShimmerBar key={n} width={w} height={20} radius="var(--radius-1)" delay={d + 70} />
                          ))}
                        </Flex>
                      )}
                    </>
                  ) : (
                    <Flex align="center" gap="2">
                      <ShimmerBar width={64} height={8} delay={d + 50} />
                      <ShimmerBar width={44} height={20} radius="var(--radius-1)" delay={d + 70} />
                    </Flex>
                  )}
                </Flex>
              </Flex>
              {isProvider ? (
                <Box width={{ initial: '100%', sm: '104px' }} flexShrink="0">
                  <ShimmerBar height={32} radius="var(--radius-2)" delay={d + 90} />
                </Box>
              ) : (
                <ShimmerBar width={24} height={24} radius="var(--radius-2)" delay={d + 90} />
              )}
            </Flex>
          </Card>
        );
      })}
    </Grid>
  );
}
