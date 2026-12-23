'use client';

import { createPortal } from 'react-dom';
import { useEffect, useRef, useState } from 'react';
import { usePathname } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Flex, IconButton, Text, Theme } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore } from '@/lib/store/user-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { gettingStartedExtraSteps } from '@/config';
import { COMPOSER, GUIDES, pageOf, type GuideSpec, type Target } from './steps';
import { useGettingStartedStore } from './store';

/** Above the workspace drawer (9201) and below the dialogs it can open (9401). */
const DRAWER_BUBBLE_Z = 9300;

const WIDTH = 220;
const GAP = 18;

const specOf = (guide: string): GuideSpec | undefined =>
  GUIDES[guide as keyof typeof GUIDES] ?? gettingStartedExtraSteps.find((step) => step.guide === guide)?.spec;

/**
 * One bubble beside the control a step is about. It does not dim or block the page; doing what it asks,
 * Escape, leaving the page or its close puts it away.
 */
export function GettingStartedGuide() {
  const { t } = useTranslation();
  const pathname = usePathname();
  const guide = useGettingStartedStore((s) => s.guide);
  const setGuide = useGettingStartedStore((s) => s.setGuide);
  const userId = useUserStore((s) => s.profile?.userId ?? null);
  const hydrate = useGettingStartedStore((s) => s.hydrate);
  const [rect, setRect] = useState<DOMRect | null>(null);
  const [target, setTarget] = useState<Target | null>(null);
  // A dialog takes the pointer from the rest of the page: a close button outside it cannot be pressed. Escape still ends it.
  const [inDialog, setInDialog] = useState(false);
  // A workspace drawer sits above the page's own layer, so a bubble for something in it must too.
  const [inDrawer, setInDrawer] = useState(false);
  const [typed, setTyped] = useState(0);
  const text = guide ? t(`gettingStarted.guides.${target?.text ?? guide}`) : '';
  const onComposer = target?.on === COMPOSER;

  // Desktop only, like the card that starts it.
  const belowDesktop = useIsBelowDesktop();
  useEffect(() => {
    if (belowDesktop && guide) setGuide(null);
  }, [belowDesktop, guide, setGuide]);

  // Here, not only with the card: a step can happen on a page whose rail has no card.
  useEffect(() => {
    if (userId) hydrate(userId);
  }, [userId, hydrate]);

  useEffect(() => {
    setRect(null);
    const spec = guide ? specOf(guide) : undefined;
    if (!spec) return;
    const { targets, end } = spec;
    let current: Target | null = null;
    const measure = () => {
      // A dialog over the page has the floor: only what is inside it can be pointed at.
      const dialog = document.querySelector('.rt-BaseDialogOverlay, [aria-modal="true"], [role="alertdialog"]');
      const found = targets.find(({ on }) => {
        const element = document.querySelector(on);
        return !!element && element.getBoundingClientRect().width > 0 && (!dialog || dialog.contains(element));
      });
      current = found ?? null;
      setTarget(found ?? null);
      const next = found ? (document.querySelector(found.on)?.getBoundingClientRect() ?? null) : null;
      setInDialog(!!found && !!dialog);
      setInDrawer(!!found && !!document.querySelector(found.on)?.closest('[data-ph-workspace-drawer-panel]'));
      setRect((prev) =>
        prev &&
        next &&
        prev.top === next.top &&
        prev.left === next.left &&
        prev.width === next.width &&
        prev.height === next.height
          ? prev
          : next,
      );
    };
    const timer = window.setInterval(measure, 150);
    const stop = (e: Event) => {
      if (e.type === 'keydown') {
        if ((e as KeyboardEvent).key === 'Escape') setGuide(null);
        return;
      }
      if (!(e.target instanceof Element)) return;
      // A menu trigger opens on pointerdown and its click never comes, so a press counts as soon as it starts.
      const press = e.type === 'click' || e.type === 'pointerdown';
      if (end && press && e.target.closest(end)) return setGuide(null);
      // The last measure may be up to a tick old: a drawer that just opened has its button now.
      if (press) measure();
      if (!current || !e.target.closest(current.on)) return;
      const done = current.on === COMPOSER ? e.type === 'input' : press && current.click === true;
      if (done) setGuide(null);
    };
    window.addEventListener('keydown', stop, true);
    window.addEventListener('input', stop, true);
    window.addEventListener('click', stop, true);
    window.addEventListener('pointerdown', stop, true);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('keydown', stop, true);
      window.removeEventListener('input', stop, true);
      window.removeEventListener('click', stop, true);
      window.removeEventListener('pointerdown', stop, true);
    };
  }, [guide, setGuide]);

  // The text types itself in; reduced motion shows it whole.
  const shown = rect !== null;
  useEffect(() => {
    if (!shown) return;
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      setTyped(text.length);
      return;
    }
    setTyped(0);
    const timer = window.setInterval(() => setTyped((n) => Math.min(text.length, n + 2)), 40);
    return () => window.clearInterval(timer);
  }, [shown, text]);

  // Leaving the page ends it; arriving does not, as Start tour sets the guide before the page changes.
  // Which guide has reached its page: a second tour must not be ended by the first one's arrival.
  const arrived = useRef<string | null>(null);
  useEffect(() => {
    const spec = guide ? specOf(guide) : undefined;
    if (!spec) {
      arrived.current = null;
      return;
    }
    if (pathname.startsWith(pageOf(spec.route(false)))) arrived.current = guide;
    else if (arrived.current === guide) setGuide(null);
  }, [pathname, guide, setGuide]);

  // Start tour sets the guide before its page has opened: a look-alike on the page being left is not the one.
  const spec = guide ? specOf(guide) : undefined;
  if (!guide || !rect || !spec || !pathname.startsWith(pageOf(spec.route(false)))) return null;

  const side = target?.side;
  // Under a target near the bottom edge there is no room: go over it, the stem pointing down.
  const above = onComposer || (!side && rect.bottom + GAP + 110 > window.innerHeight);
  const wanted =
    side === 'left'
      ? rect.left - WIDTH - GAP
      : side === 'right'
        ? rect.right + GAP
        : rect.left + rect.width / 2 - WIDTH / 2;
  const left = Math.max(8, Math.min(wanted, window.innerWidth - WIDTH - 8));
  const bubble = (
    // The page's strongest gray, so it stands out from the page in light and dark alike.
    <Box
      role="status"
      style={{
        position: 'fixed',
        zIndex: inDrawer ? DRAWER_BUBBLE_Z : 150,
        width: WIDTH,
        left,
        // A tall target leaves no room under it: stay on screen.
        ...(side
          ? { top: Math.max(8, Math.min(rect.top + 12, window.innerHeight - 160)) }
          : above
            ? { bottom: window.innerHeight - rect.top + GAP }
            : { top: Math.min(rect.bottom + GAP, window.innerHeight - 120) }),
        padding: 'var(--space-2) var(--space-3)',
        borderRadius: 'var(--radius-2)',
        background: 'var(--gray-12)',
        boxShadow: 'var(--shadow-5)',
      }}
    >
      <Flex gap="2" align="start">
        <img src="/logo/pipes-hub.svg" alt="" width={18} height={18} />
        <Text
          as="p"
          size="1"
          style={{
            flex: 1,
            margin: 0,
            whiteSpace: 'pre-line',
            color: 'var(--gray-1)',
          }}
        >
          <span aria-hidden>
            {text.slice(0, typed)}
            <span style={{ visibility: 'hidden' }}>{text.slice(typed)}</span>
          </span>
          <span
            style={{
              position: 'absolute',
              width: 1,
              height: 1,
              overflow: 'hidden',
              clipPath: 'inset(50%)',
            }}
          >
            {text}
          </span>
        </Text>
        {!inDialog && (
          <IconButton
            variant="ghost"
            color="gray"
            size="1"
            aria-label={t('gettingStarted.dismiss')}
            onClick={() => setGuide(null)}
          >
            <MaterialIcon name="close" size={14} color="var(--gray-1)" />
          </IconButton>
        )}
      </Flex>
      {/* The line to what it is about. */}
      <span
        aria-hidden
        style={
          side
            ? {
                position: 'absolute',
                top: 20,
                width: GAP,
                height: 2,
                background: 'var(--gray-12)',
                ...(side === 'left' ? { left: '100%' } : { right: '100%' }),
              }
            : {
                position: 'absolute',
                left: rect.left + rect.width / 2 - left,
                width: 2,
                height: GAP,
                background: 'var(--gray-12)',
                ...(above ? { top: '100%' } : { bottom: '100%' }),
              }
        }
      />
    </Box>
  );
  // A drawer is portaled out of the page's stacking context, which no z-index inside the page can rise above.
  return inDrawer ? createPortal(<Theme appearance="inherit" hasBackground={false}>{bubble}</Theme>, document.body) : bubble;
}
