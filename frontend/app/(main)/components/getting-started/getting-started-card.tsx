'use client';

import { useEffect, useRef, useState } from 'react';
import { usePathname, useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import useSWR from 'swr';
import { Box, Button, Flex, IconButton, Popover, Text, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { gettingStartedExtraSteps, useUserPermission } from '@/config';
import { ChatApi } from '@/chat/api';
import { ConnectorsApi } from '@/app/(main)/workspace/connectors/api';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import {
  useFeatureFlagsStore,
  selectAgentHarnessOn,
  selectProjectsEnabled,
  selectScheduledRunsEnabled,
  selectSkillsEnabled,
} from '@/lib/store/feature-flags-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { GOALS, GOAL_PAGES, GUIDES, STEPS, pageOf, type GoalId, type Step } from './steps';
import { useGettingStartedStore, type GuideId } from './store';

/** How long the card stays up to show a step ticking, and how long the step waits before it ticks in front of you. */
const SHOW_TICK_MS = 2600;
const TICK_AFTER_MS = 500;

/** How far along a goal is: a ring that fills, and a tick once it is done. */
function GoalRing({ share }: { share: number }) {
  if (share === 1) return <MaterialIcon name="check_circle" size={20} color="var(--accent-11)" />;
  return (
    <span
      aria-hidden
      style={{
        display: 'grid',
        placeItems: 'center',
        width: 18,
        height: 18,
        flexShrink: 0,
        borderRadius: '50%',
        background: `conic-gradient(var(--accent-9) ${share * 360}deg, var(--slate-8) 0)`,
      }}
    >
      <span
        style={{
          width: 14,
          height: 14,
          borderRadius: '50%',
          background: 'var(--color-panel-solid)',
        }}
      />
    </span>
  );
}

/**
 * "Getting started": the first things worth doing, at the foot of the rail. Only people with no chats yet get it.
 */
export function GettingStartedCard() {
  const { t } = useTranslation();
  const router = useRouter();
  const pathname = usePathname();
  // shortcut: desktop only, like the bubbles it starts; show it in the drawer when they work on phones.
  const belowDesktop = useIsBelowDesktop();
  const userId = useUserStore((s) => s.profile?.userId ?? null);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  // `/` skills came with the agent harness: without it there is nothing to tick.
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);
  const skillsOn = useFeatureFlagsStore(selectSkillsEnabled);
  const projectsOn = useFeatureFlagsStore(selectProjectsEnabled);
  const schedulesOn = useFeatureFlagsStore(selectScheduledRunsEnabled);
  const canCreateCollection = useUserPermission('createCollection');
  const canCreateAgent = useUserPermission('createAgent');
  const [goal, setGoal] = useState<GoalId | null>(null);
  const { progress, fresh, guide, hydrate, save, mark, seen, setGuide } = useGettingStartedStore();
  // The fresh tick is drawn unticked for a moment, so it is seen ticking.
  const [holding, setHolding] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);
  // Opened to show a tick: it must not take the focus off what the person is doing.
  const peek = useRef(false);

  useEffect(() => {
    if (userId) hydrate(userId);
  }, [userId, hydrate]);

  const on = progress?.on === true;
  const undecided = userId !== null && progress === null;

  // A failed read writes nothing: it is asked again next time rather than read as "no chats".
  useEffect(() => {
    // `undecided` is from before `hydrate` ran, just above: this browser may have decided on an earlier visit.
    if (!undecided || belowDesktop || useGettingStartedStore.getState().progress) return;
    let live = true;
    ChatApi.fetchConversations(1, 1, {
      source: 'owned',
      suppressErrorToast: true,
    })
      .then(({ pagination, conversations }) => {
        const started = (pagination?.totalCount ?? conversations.length) > 0;
        if (live) save({ on: !started, done: [] });
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, [undecided, belowDesktop, save]);

  const needsConnector = on && !progress.done.includes('connector');
  const { data: connectors } = useSWR(
    needsConnector ? [SWR_NS.teamConnectorLists, 'getting-started', isAdmin] : null,
    () =>
      ConnectorsApi.getActiveConnectors(isAdmin ? 'team' : 'personal', 1, 20, {
        suppressErrorToast: true,
      }),
    SWR_POLICY.list30s,
  );
  useEffect(() => {
    // The demo data that ships with an install, and one never signed in to, are not the person's doing.
    if (connectors?.connectors?.some((c) => c.type !== 'Demo' && c.isAuthenticated !== false)) mark('connector');
  }, [connectors, mark]);

  const steps: readonly Step[] = [...STEPS, ...gettingStartedExtraSteps].filter(
    (step) =>
      (step.id !== 'skill' || (harnessOn && skillsOn)) &&
      (step.goal !== 'projects' || projectsOn) &&
      (step.goal !== 'automate' || schedulesOn) &&
      (step.id !== 'approveAction' || harnessOn) &&
      (step.id !== 'collection' || canCreateCollection) &&
      (step.id !== 'createAgent' || canCreateAgent),
  );
  const done = new Set(progress?.done.filter((id) => id !== holding));
  const doneCount = steps.filter((step) => done.has(step.id)).length;
  const inGoal = steps.filter((step) => step.goal === goal);
  const next = inGoal.find((step) => !done.has(step.id));

  // shortcut: by path prefix, enough while goal pages do not nest; match exactly if they ever do.
  const page = GOAL_PAGES.find((p) => pathname.startsWith(p.path));

  const openOn = (id: GoalId | null, step: string | null = null) => {
    setGoal(id);
    setExpanded(step);
    setOpen(true);
  };

  // The first time on a goal's page, the card opens on what there is to do there.
  useEffect(() => {
    if (!on || belowDesktop || guide || !page || page.quiet || navigator.webdriver) return;
    if (progress.visited?.includes(page.path)) return;
    const step = steps.find(
      (s) => s.goal === page.goal && !progress.done.includes(s.id) && (!page.step || s.id === page.step),
    );
    save({ ...progress, visited: [...(progress.visited ?? []), page.path] });
    if (!step) return;
    peek.current = true;
    openOn(page.goal, step.id);
  }, [on, belowDesktop, page?.path]);

  // A tick: open the card on its goal for a moment, then fold it unless the person has taken it up.
  useEffect(() => {
    if (!on || belowDesktop || !fresh) return;
    const step = steps.find((s) => s.id === fresh);
    if (!step || navigator.webdriver) {
      seen();
      return;
    }
    peek.current = true;
    setHolding(fresh);
    openOn(step.goal);
    const tick = window.setTimeout(() => setHolding(null), TICK_AFTER_MS);
    const fold = window.setTimeout(() => {
      if (peek.current) setOpen(false);
      seen();
    }, SHOW_TICK_MS);
    return () => {
      window.clearTimeout(tick);
      window.clearTimeout(fold);
      setHolding(null);
    };
  }, [on, belowDesktop, fresh]);

  if (belowDesktop || !on) return null;

  const complete = doneCount === steps.length;
  const shown = expanded ?? next?.id;
  // Never empty: a little is filled from the start.
  const percent = 8 + Math.round((doneCount / steps.length) * 92);

  const go = (step: Step, withBubble: boolean) => {
    const spec = step.spec ?? (step.guide ? GUIDES[step.guide as GuideId] : undefined);
    if (!spec) return;
    setOpen(false);
    const route = spec.route(isAdmin);
    // What the person just chose is on that page: the card does not open there by itself as well.
    const there = GOAL_PAGES.find((p) => route.startsWith(p.path))?.path;
    if (there && !progress.visited?.includes(there)) {
      save({ ...progress, visited: [...(progress.visited ?? []), there] });
    }
    router.push(route);
    setGuide(withBubble ? (step.guide ?? null) : null);
  };

  return (
    <Box style={{ margin: '0 var(--space-2) var(--space-1)' }}>
      <Popover.Root
        open={open}
        onOpenChange={(value) => {
          peek.current = false;
          // Pressing it opens the goal of the page you are on, on that page's step; the list is one press back.
          const here = value && page && pathname.startsWith(pageOf(page.path)) ? page : null;
          setExpanded(here?.step && !done.has(here.step) ? here.step : null);
          setGoal(here?.goal ?? null);
          setOpen(value);
        }}
      >
        <Popover.Trigger>
          <button
            type="button"
            style={{
              display: 'block',
              width: '100%',
              padding: 'var(--space-2) var(--space-3)',
              border: '1px solid var(--olive-3)',
              borderRadius: 'var(--radius-2)',
              background: 'var(--olive-2)',
              cursor: 'pointer',
              textAlign: 'left',
            }}
          >
            <Flex justify="between" align="center">
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t(complete ? 'gettingStarted.complete' : 'gettingStarted.title')}
              </Text>
              <MaterialIcon name={open ? 'expand_more' : 'expand_less'} size={18} color="var(--slate-11)" />
            </Flex>
            <Box
              style={{
                height: 4,
                marginTop: 'var(--space-2)',
                borderRadius: 2,
                background: 'var(--olive-4)',
              }}
            >
              <Box
                style={{
                  height: '100%',
                  width: `${percent}%`,
                  borderRadius: 2,
                  background: 'var(--accent-9)',
                  transition: 'width 400ms',
                }}
              />
            </Box>
          </button>
        </Popover.Trigger>
        <Popover.Content
          side="top"
          align="start"
          size="1"
          width="300px"
          onOpenAutoFocus={(e) => {
            if (peek.current) e.preventDefault();
          }}
          // Nor may it pull focus back to the rail when it puts itself away.
          onCloseAutoFocus={(e) => {
            if (peek.current) e.preventDefault();
          }}
          // Pointing at it or using it keeps it up.
          onPointerDown={() => {
            peek.current = false;
          }}
        >
          <Flex justify="between" align="start" gap="2" mb="2">
            {goal && (
              <IconButton
                variant="ghost"
                color="gray"
                aria-label={t('gettingStarted.back')}
                onClick={() => setGoal(null)}
              >
                <MaterialIcon name="arrow_back" size={16} color="var(--slate-11)" />
              </IconButton>
            )}
            <Box style={{ flex: 1 }}>
              <Text as="div" size="2" weight="medium">
                {t(
                  goal ? `gettingStarted.goals.${goal}` : complete ? 'gettingStarted.complete' : 'gettingStarted.title',
                )}
              </Text>
              <Text as="div" size="1" color="gray">
                {!goal && complete
                  ? t('gettingStarted.completeHint')
                  : t('gettingStarted.progress', {
                      done: goal ? inGoal.filter((step) => done.has(step.id)).length : doneCount,
                      total: goal ? inGoal.length : steps.length,
                    })}
              </Text>
            </Box>
            {/* Always: someone who does not want the guide can send it away before finishing it. */}
            <IconButton
              variant="ghost"
              color="gray"
              aria-label={t('gettingStarted.hide')}
              onClick={() => save({ on: false, done: progress.done })}
            >
              <MaterialIcon name="close" size={16} color="var(--slate-11)" />
            </IconButton>
          </Flex>
          {!goal && (
            <ul
              style={{
                listStyle: 'none',
                margin: 0,
                padding: 0,
                display: 'grid',
                gap: 'var(--space-1)',
              }}
            >
              {GOALS.map(({ id, icon }) => {
                const own = steps.filter((step) => step.goal === id);
                if (own.length === 0) return null;
                const count = own.filter((step) => done.has(step.id)).length;
                return (
                  <li key={id}>
                    <button
                      type="button"
                      onClick={() => {
                        peek.current = false;
                        setExpanded(null);
                        setGoal(id);
                      }}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 'var(--space-2)',
                        width: '100%',
                        minHeight: 44,
                        padding: 'var(--space-2)',
                        border: '1px solid var(--olive-4)',
                        borderRadius: 'var(--radius-2)',
                        background: 'var(--olive-2)',
                        cursor: 'pointer',
                        textAlign: 'left',
                      }}
                    >
                      <span
                        aria-hidden
                        style={{
                          display: 'grid',
                          placeItems: 'center',
                          width: 26,
                          height: 26,
                          flexShrink: 0,
                          borderRadius: 'var(--radius-2)',
                          background: 'var(--olive-4)',
                        }}
                      >
                        <MaterialIcon name={icon} size={16} color="var(--slate-11)" />
                      </span>
                      <Text size="2" style={{ flex: 1 }}>
                        {t(`gettingStarted.goals.${id}`)}
                        <VisuallyHidden>
                          {' '}
                          {count}/{own.length}
                        </VisuallyHidden>
                      </Text>
                      <GoalRing share={count / own.length} />
                      <MaterialIcon name="chevron_right" size={16} color="var(--slate-11)" />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
          {goal && (
            <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              {inGoal.map((step) => (
                <li key={step.id}>
                  <Flex align="center" gap="1">
                    <button
                      type="button"
                      aria-expanded={shown === step.id}
                      onClick={() => {
                        peek.current = false;
                        setExpanded(step.id);
                      }}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 'var(--space-2)',
                        width: '100%',
                        minHeight: 36,
                        border: 'none',
                        background: 'transparent',
                        cursor: 'pointer',
                        textAlign: 'left',
                      }}
                    >
                      <MaterialIcon
                        name={done.has(step.id) ? 'check_circle' : 'radio_button_unchecked'}
                        size={18}
                        color={done.has(step.id) ? 'var(--accent-11)' : 'var(--slate-11)'}
                      />
                      <Text
                        size="2"
                        color={done.has(step.id) ? 'gray' : undefined}
                        style={{
                          textDecoration: done.has(step.id) ? 'line-through' : undefined,
                        }}
                      >
                        {t(`gettingStarted.steps.${step.id}.label`)}
                        {done.has(step.id) && <VisuallyHidden> {t('gettingStarted.doneSuffix')}</VisuallyHidden>}
                      </Text>
                    </button>
                    {step.action && !done.has(step.id) && (
                      <IconButton
                        variant="ghost"
                        color="gray"
                        size="1"
                        aria-label={t('gettingStarted.open', {
                          step: t(`gettingStarted.steps.${step.id}.label`),
                        })}
                        onClick={() => go(step, false)}
                      >
                        <MaterialIcon name="add" size={16} color="var(--slate-11)" />
                      </IconButton>
                    )}
                  </Flex>
                  {shown === step.id && (
                    <Box
                      style={{
                        paddingLeft: 26,
                        paddingBottom: 'var(--space-2)',
                      }}
                    >
                      <Text as="p" size="1" color="gray" mb="2">
                        {t(`gettingStarted.steps.${step.id}.description`)}
                      </Text>
                      {step.guide && (
                        <Button size="1" onClick={() => go(step, true)}>
                          <MaterialIcon name="play_arrow" size={14} color="currentColor" />
                          {t('gettingStarted.startTour')}
                        </Button>
                      )}
                    </Box>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Popover.Content>
      </Popover.Root>
    </Box>
  );
}
