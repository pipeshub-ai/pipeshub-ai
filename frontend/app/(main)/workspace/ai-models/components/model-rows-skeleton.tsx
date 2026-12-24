'use client';

import React from 'react';
import { Box, Flex, Grid } from '@radix-ui/themes';
import { ShimmerBar, SrLabel, TextLine } from '@/app/components/data-display/page-skeletons';
import { MODEL_ROW_ICON_CONTAINER_STYLE, modelRowCardStyle } from './model-row-layout';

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
      gap={isProvider ? '4' : '3'}
      style={{ width: '100%', position: 'relative' }}
    >
      <SrLabel label={label} />
      {Array.from({ length: count }).map((_, i) => {
        const d = i * 70;
        return (
          <Flex
            key={i}
            direction={{ initial: 'column', sm: 'row' }}
            align={{ initial: 'stretch', sm: 'center' }}
            justify={{ initial: 'start', sm: 'between' }}
            gap="4"
            style={modelRowCardStyle(false)}
          >
            <Flex align="center" gap="4" style={{ minWidth: 0, flex: 1, width: '100%' }}>
              <Flex align="center" justify="center" style={MODEL_ROW_ICON_CONTAINER_STYLE}>
                <ShimmerBar width={28} height={28} delay={d} />
              </Flex>
              <Flex direction="column" gap={isProvider ? '0' : '1'} style={{ minWidth: 0, flex: 1 }}>
                <TextLine width={isProvider ? 96 : 180} lh={24} delay={d + 30} />
                {isProvider ? (
                  <>
                    <TextLine width={84} lh={16} delay={d + 50} />
                    {hideCapabilityBadges ? null : (
                      <Flex gap="1" wrap="wrap" style={{ marginTop: 12 }}>
                        {TAG_WIDTHS.map((w, n) => (
                          <ShimmerBar key={n} width={w} height={20} radius="2px" delay={d + 70} />
                        ))}
                      </Flex>
                    )}
                  </>
                ) : (
                  <Flex align="center" gap="2">
                    <ShimmerBar width={64} height={8} delay={d + 50} />
                    <ShimmerBar width={44} height={20} radius="2px" delay={d + 70} />
                  </Flex>
                )}
              </Flex>
            </Flex>
            {isProvider ? (
              <Box width={{ initial: '100%', sm: '122px' }} flexShrink="0">
                <ShimmerBar height={39} radius="var(--radius-2)" delay={d + 90} />
              </Box>
            ) : (
              <ShimmerBar width={30} height={30} radius="var(--radius-2)" delay={d + 90} />
            )}
          </Flex>
        );
      })}
    </Grid>
  );
}
