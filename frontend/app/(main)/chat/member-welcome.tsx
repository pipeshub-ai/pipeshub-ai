'use client';

import { useEffect, useRef, useState } from 'react';
import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';

const seenKey = (userId: string) => `pipeshub:member-welcome:seen:${userId}`;

/** True the first time this member opens a new chat in this browser; the visit that shows it marks it seen. */
function firstVisit(userId: string): boolean {
  try {
    if (window.localStorage.getItem(seenKey(userId)) === '1') return false;
    window.localStorage.setItem(seenKey(userId), '1');
  } catch {
    // Storage blocked: nothing can be remembered, so the line shows as on a first visit.
  }
  return true;
}

/** One line under a member's first new-chat greeting: what they can ask, and that they only see what they can open. */
export function MemberWelcome() {
  const { t } = useTranslation();
  const isMember = useUserStore(selectIsAdmin) === false;
  const userId = useUserStore((s) => s.profile?.userId ?? null);
  const [show, setShow] = useState(false);
  // Checked once per user, so a second run of the effect does not read back the mark the first one wrote.
  const checked = useRef<string | null>(null);

  useEffect(() => {
    if (!isMember || !userId || checked.current === userId) return;
    checked.current = userId;
    setShow(firstVisit(userId));
  }, [isMember, userId]);

  if (!show || !isMember) return null;
  return (
    <Text as="p" size="2" style={{ color: 'var(--text-secondary)', maxWidth: 440, margin: 'var(--space-3) auto 0' }}>
      {t('setupChat.memberWelcome')}
    </Text>
  );
}
