'use client';

import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, IconButton, Text, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useUsersStore } from '@/app/(main)/workspace/users/store';
import { useSetupProgress, type SetupStepId, type SetupStepSpec } from './setup-status';

// Per person: hiding the finished list and having seen the spotlight are each one person's choice.
const hiddenKey = (userId: string) => `pipeshub:setup-list:hidden:${userId}`;
const spotlitKey = (userId: string) => `pipeshub:setup-list:spotlit:${userId}`;

const readFlag = (key: string): boolean => {
  try {
    return window.localStorage.getItem(key) === '1';
  } catch {
    return false;
  }
};
const writeFlag = (key: string) => {
  try {
    window.localStorage.setItem(key, '1');
  } catch {
    // Private mode: the flag only lasts this page.
  }
};

/**
 * "Set up PipesHub": the admin's setup steps at the foot of the rail, ticked
 * from what the server says is set up. Collapsing keeps the progress bar; it
 * can be put away only once every step is done. The first time, the rest of
 * the screen dims around it once (the spotlight).
 */
export function SetupList() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const userId = useUserStore((s) => s.profile?.userId ?? null);
  const { steps } = useSetupProgress(isAdmin);
  const [open, setOpen] = useState(true);
  const [hidden, setHidden] = useState(true);
  const [spotlight, setSpotlight] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  // Below desktop the rail is a drawer: there is nothing steady to spotlight.
  const belowDesktop = useIsBelowDesktop();

  useEffect(() => {
    if (!userId) return;
    setHidden(readFlag(hiddenKey(userId)));
    setSpotlight(!readFlag(spotlitKey(userId)));
  }, [userId]);

  const endSpotlight = useCallback(() => {
    if (userId) writeFlag(spotlitKey(userId));
    setSpotlight(false);
  }, [userId]);

  if (!isAdmin || !userId || !steps) return null;
  const doneCount = steps.filter((s) => s.done).length;
  const complete = doneCount === steps.length;
  if (complete && hidden) return null;
  const next = steps.find((s) => !s.done);
  const go = (step: SetupStepSpec & { done: boolean; locked?: boolean }) => {
    endSpotlight();
    if (step.id === 'storage' && step.done) return;
    // Nothing to open: the card says who can do it.
    if (step.locked) {
      const kind = step.id === 'model' ? 'llm' : step.id === 'mail' ? 'smtp' : 'embedding';
      if (!step.done) useSetupRequiredStore.getState().show([kind], undefined, [kind]);
      return;
    }
    if (step.panel === 'invite') useUsersStore.getState().openInvitePanel();
    if (step.panel) useSetupRequiredStore.getState().openPanel(step.panel);
    else if (step.route) router.push(step.route);
  };
  const label = (id: SetupStepId) => t(`setupList.steps.${id}.label`);

  return (
    <>
      <Box
        ref={ref}
        role="region"
        className="no-scrollbar"
        aria-label={t('setupList.title')}
        style={{
          margin: '0 var(--space-2) var(--space-1)',
          padding: 'var(--space-3)',
          // The rail's footer does not shrink: uncapped, a short window pushes the list and the menu under it off screen.
          maxHeight: 'clamp(96px, calc(100dvh - 480px), 480px)',
          overflowY: 'auto',
          border: '1px solid var(--olive-3)',
          borderRadius: 'var(--radius-2)',
          background: 'var(--olive-2)',
        }}
      >
        <Flex align="start" justify="between" gap="2">
          <Box style={{ minWidth: 0 }}>
            <Text as="div" size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {complete ? t('setupList.completeTitle') : t('setupList.title')}
            </Text>
            <Text as="div" size="1" style={{ color: 'var(--slate-11)', marginTop: 2 }}>
              {complete ? t('setupList.completeSubtitle') : t('setupList.subtitle', { done: doneCount, total: steps.length })}
            </Text>
          </Box>
          {complete ? (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              className="touch-hit"
              aria-label={t('setupList.hide')}
              onClick={() => {
                writeFlag(hiddenKey(userId));
                setHidden(true);
              }}
            >
              <MaterialIcon name="close" size={16} color="var(--slate-11)" />
            </IconButton>
          ) : (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              className="touch-hit"
              aria-label={open ? t('setupList.collapse') : t('setupList.expand')}
              aria-expanded={open}
              onClick={() => setOpen((v) => !v)}
            >
              <MaterialIcon name={open ? 'expand_more' : 'expand_less'} size={18} color="var(--slate-11)" />
            </IconButton>
          )}
        </Flex>

        <Box
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={steps.length}
          aria-valuenow={doneCount}
          aria-label={t('setupList.progress')}
          style={{ height: 4, marginTop: 'var(--space-2)', borderRadius: 2, background: 'var(--olive-4)', overflow: 'hidden' }}
        >
          <Box
            style={{
              height: '100%',
              // A sliver at zero, so the bar reads as started rather than broken.
              width: `${doneCount === 0 ? 6 : Math.round((doneCount / steps.length) * 100)}%`,
              background: 'var(--accent-9)',
              transition: 'width 300ms ease',
            }}
          />
        </Box>

        {open && !complete && (
          <Flex direction="column" gap="1" mt="2" asChild>
            <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              {steps.map((step) => {
                const waiting = step.after !== undefined && !steps.find((s) => s.id === step.after)?.done;
                return (
                  <li key={step.id}>
                    <button
                      type="button"
                      className="setup-list-row"
                      onClick={() => go(step)}
                      style={{
                        display: 'flex',
                        alignItems: 'flex-start',
                        gap: 'var(--space-2)',
                        width: '100%',
                        minHeight: 44,
                        padding: 'var(--space-2)',
                        border: 'none',
                        borderRadius: 'var(--radius-1)',
                        cursor: 'pointer',
                        textAlign: 'left',
                      }}
                    >
                      <MaterialIcon
                        name={step.done ? 'check_circle' : 'radio_button_unchecked'}
                        size={18}
                        color={step.done ? 'var(--accent-11)' : 'var(--slate-11)'}
                      />
                      <span style={{ minWidth: 0, flex: 1 }}>
                        <Text
                          as="span"
                          size="2"
                          style={{
                            display: 'block',
                            color: step.done ? 'var(--slate-11)' : 'var(--slate-12)',
                            textDecoration: step.done ? 'line-through' : undefined,
                          }}
                        >
                          {label(step.id)}
                          {step.done && <VisuallyHidden> {t('setupList.doneSuffix')}</VisuallyHidden>}
                        </Text>
                        {step.id === next?.id && (
                          <Text as="span" size="1" style={{ display: 'block', color: 'var(--slate-11)', marginTop: 2 }}>
                            {t(`setupList.steps.${step.id}.hint`)}
                          </Text>
                        )}
                      </span>
                      {!step.done && waiting && (
                        <Text as="span" size="1" style={{ color: 'var(--slate-11)', flexShrink: 0 }}>
                          {t('setupList.needsEmail')}
                        </Text>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </Flex>
        )}
      </Box>
      {spotlight && !belowDesktop && open && !complete && next && (
        <SetupSpotlight target={ref} onStart={() => go(next)} onLater={endSpotlight} />
      )}
    </>
  );
}

/**
 * The first-arrival spotlight: the screen dims around the list, with a word
 * beside it. It takes no clicks: the page stays usable, and using anything
 * outside the list counts as "Later".
 */
function SetupSpotlight({
  target,
  onStart,
  onLater,
}: {
  target: React.RefObject<HTMLDivElement | null>;
  onStart: () => void;
  onLater: () => void;
}) {
  const { t } = useTranslation();
  const [rect, setRect] = useState<DOMRect | null>(null);
  const startRef = useRef<HTMLButtonElement>(null);
  const coachRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const el = target.current;
    if (!el) return;
    const measure = () => setRect(el.getBoundingClientRect());
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    window.addEventListener('resize', measure);
    // Capture: the rail scrolls, not the window, and scroll events do not bubble.
    window.addEventListener('scroll', measure, true);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onLater();
    };
    window.addEventListener('keydown', onKey);
    const onPointer = (e: PointerEvent) => {
      const to = e.target as Node;
      if (!el.contains(to) && !coachRef.current?.contains(to)) onLater();
    };
    window.addEventListener('pointerdown', onPointer, true);
    return () => {
      window.removeEventListener('pointerdown', onPointer, true);
      observer.disconnect();
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, true);
      window.removeEventListener('keydown', onKey);
    };
  }, [target, onLater]);

  // Once, when it first shows: a later scroll or resize must not pull the focus back.
  const shown = rect !== null;
  useEffect(() => {
    if (shown) startRef.current?.focus();
  }, [shown]);

  if (!rect) return null;
  const pad = 6;
  const hole = { left: rect.left - pad, top: rect.top - pad, width: rect.width + pad * 2, height: rect.height + pad * 2 };
  const block = { position: 'fixed' as const, zIndex: 180 };
  // Beside the list where the window is wide enough; above it on a narrow one.
  const beside = hole.left + hole.width + 14 + 320 <= window.innerWidth;

  return createPortal(
    <div role="dialog" aria-labelledby="setup-spotlight-title">
      <div
        aria-hidden
        style={{
          ...block,
          ...hole,
          borderRadius: 'calc(var(--radius-2) + 6px)',
          boxShadow: '0 0 0 100vmax rgba(0, 0, 0, 0.55), 0 0 0 2px var(--accent-9)',
          pointerEvents: 'none',
        }}
      />
      <Box
        ref={coachRef}
        style={{
          ...block,
          ...(beside
            ? { left: hole.left + hole.width + 14, bottom: Math.max(12, window.innerHeight - (hole.top + hole.height)) }
            : { left: 'var(--space-3)', right: 'var(--space-3)', bottom: window.innerHeight - hole.top + 14 }),
          maxWidth: 320,
          padding: 'var(--space-4)',
          borderRadius: 'var(--radius-3)',
          background: 'var(--color-panel-solid)',
          boxShadow: 'var(--shadow-5)',
        }}
      >
        <Text id="setup-spotlight-title" as="div" size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('setupList.spotlight.title')}
        </Text>
        <Text as="p" size="2" style={{ color: 'var(--slate-11)', margin: 'var(--space-1) 0 0' }}>
          {t('setupList.spotlight.body')}
        </Text>
        <Flex gap="2" mt="4" justify="end" wrap="wrap">
          <Button size="3" variant="outline" color="gray" onClick={onLater}>
            {t('setupList.spotlight.later')}
          </Button>
          <Button ref={startRef} size="3" onClick={onStart}>
            {t('setupList.spotlight.start')}
          </Button>
        </Flex>
      </Box>
    </div>,
    // Inside the theme root: outside it there are no Radix tokens.
    document.querySelector('.radix-themes') ?? document.body,
  );
}
