'use client';

import Link from 'next/link';
import { Button, Flex, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

/** Shown by a provider's callback page that has no sign-in window to answer to. */
export default function SignInNotCompleted() {
  const { t } = useTranslation();

  return (
    <Flex
      align="center"
      justify="center"
      direction="column"
      gap="3"
      style={{ height: '100vh', padding: 'var(--space-4)', textAlign: 'center' }}
    >
      <Heading size="4">{t('auth.login.notCompletedTitle')}</Heading>
      <Text size="2" color="gray">
        {t('auth.login.notCompletedDescription')}
      </Text>
      <Button asChild size="2" variant="soft">
        <Link href="/login">{t('resetPassword.failure.backToSignIn')}</Link>
      </Button>
    </Flex>
  );
}
