'use client';

import React from 'react';
import { Box, Flex, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { BrandMark } from '@/config';
import { LottieLoader } from '@/app/components/ui/lottie-loader';

export interface AuthTitleSectionProps {
  /** Default: "Welcome to Pipeshub". */
  title?: string;
  /** Default: the tagline; an empty string shows none. */
  subtitle?: string;
}

/** The mark, heading and line above every sign-in form. */
export default function AuthTitleSection({ title, subtitle }: AuthTitleSectionProps) {
  const { t } = useTranslation();
  const line = subtitle ?? t('auth.titleSection.defaultSubtitle');
  return (
    <Box mb="5">
      <Box mb="4">
        <BrandMark size={40} color="var(--accent-8)" fallback={<LottieLoader autoplay size={40} />} />
      </Box>
      <Flex direction="column" gap="1">
        <Heading as="h1" size="6" weight="medium" style={{ textWrap: 'balance' }}>
          {title ?? t('auth.titleSection.defaultTitle')}
        </Heading>
        {line && (
          <Text size="2" style={{ color: 'var(--text-secondary)', textWrap: 'pretty' }}>
            {line}
          </Text>
        )}
      </Flex>
    </Box>
  );
}
