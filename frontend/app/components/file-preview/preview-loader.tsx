'use client';

import { Flex } from '@radix-ui/themes';
import { LottieLoader } from '@/app/components/ui/lottie-loader';

/** The PipesHub loader, centred in the preview while a file is fetched or rendered; a skeleton there guessed a shape the file rarely has. */
export function PreviewLoader({ label }: { label?: string }) {
  return (
    <Flex align="center" justify="center" style={{ height: '100%', minHeight: 240, padding: 'var(--space-6)' }}>
      <LottieLoader variant="loader" size={64} showLabel label={label} />
    </Flex>
  );
}
