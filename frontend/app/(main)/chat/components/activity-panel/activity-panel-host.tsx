'use client';

import React, { useCallback, useRef } from 'react';
import { Box } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { MobileBottomSheet } from '@/app/components/ui/mobile-bottom-sheet';
import { useColumnSlide } from '@/app/components/ui/column-slide';
import type { DurableAgentRunHandle } from '../../types';
import { ActivityPanel } from './activity-panel';
import {
  ACTIVITY_PANEL_ID,
  focusJobDetails,
  focusViewActivity,
  useActivityPanelStore,
  viewActivityId,
  type PanelRun,
} from './activity-panel-store';
import { useActivityRun } from './use-activity-run';
import { useChatStore } from '../../store';

/** Desktop width: wide enough for an 80-column terminal line at 12px, narrow enough to keep the answer readable. */
const PANE_WIDTH = 'clamp(320px, 34vw, 480px)';
/** A job's panel widened (design: 640 px, never more than 42% of the window, so the chat keeps a readable column). */
const WIDE_PANE_WIDTH = 'max(clamp(320px, 34vw, 480px), min(640px, 42vw))';

export interface ActivityPanelLayout {
  run: PanelRun | null;
  /** There is a run to show. */
  available: boolean;
  /** The panel is on screen (on desktop, only while no file preview takes the right side). */
  visible: boolean;
}

/**
 * Where the panel stands. On desktop it shares the right side with the file
 * preview, one at a time: a preview opened while the panel is open hides it
 * (the preference is kept, and it comes back when the preview closes), and
 * the toggle closes a preview to show the panel.
 */
/** The run an answer's "View activity" chose, while its conversation is the one on screen. */
function useChosenRun(): PanelRun | null {
  const chosen = useActivityPanelStore((s) => s.run);
  const convId = useChatStore((s) => (s.activeSlotId ? (s.slots[s.activeSlotId]?.convId ?? null) : null));
  return chosen && chosen.sessionId === convId ? chosen : null;
}

/** A job asked for (a link, a reload) while its chat is still loading: the panel waits for it, never shows another run. */
function useJobWaiting(): boolean {
  return useActivityPanelStore((s) => s.run?.job === true);
}

export function useActivityPanelLayout(isMobile: boolean, previewShown: boolean): ActivityPanelLayout {
  const latest = useActivityRun();
  const chosen = useChosenRun();
  const jobAsked = useJobWaiting();
  const open = useActivityPanelStore((s) => (isMobile ? s.sheetOpen : s.open));
  const run = chosen ?? (jobAsked ? null : latest);
  const available = run !== null;
  return { run, available, visible: available && open && (isMobile || !previewShown) };
}

/**
 * "View activity" under an answer (CTL-3): opens the drawer on that answer's run, and nothing else ever opens it.
 * It says whether the drawer shows this run.
 */
export function ViewActivityButton({
  run,
  isMobile,
  onClosePreview,
}: {
  run: DurableAgentRunHandle;
  isMobile: boolean;
  onClosePreview?: () => void;
}) {
  const { t } = useTranslation();
  const latest = useActivityRun();
  const chosen = useChosenRun();
  const open = useActivityPanelStore((s) => (isMobile ? s.sheetOpen : s.open));
  const shown = open && (chosen ?? latest)?.runId === run.runId;
  const setOpen = useActivityPanelStore((s) => s.setOpen);
  const openRun = useActivityPanelStore((s) => s.openRun);
  return (
    // A small chip in the app's accent green, so it reads on the steps' header in both themes; a tint of the accent
    // on hover and while open, its text one step darker there to keep AA contrast (`.view-activity-chip`).
    <Button
      intent={shown ? 'accent' : 'link'}
      size="sm"
      id={viewActivityId(run.runId)}
      data-testid="view-activity"
      className="view-activity-chip"
      style={{ whiteSpace: 'nowrap' }}
      aria-expanded={shown}
      aria-controls={ACTIVITY_PANEL_ID}
      onClick={() => {
        if (shown) {
          setOpen(false, isMobile);
          return;
        }
        onClosePreview?.();
        openRun(run, isMobile);
      }}
    >
      <span aria-hidden="true" style={{ display: 'inline-flex' }}>
        <MaterialIcon name="timeline" size={16} color="currentColor" />
      </span>
      {t('activityPanel.viewActivity')}
    </Button>
  );
}

/** The panel beside the chat (desktop) or in a bottom sheet (phone). */
export function ActivityPanelHost({ run, isMobile, open = true }: { run: PanelRun; isMobile: boolean; open?: boolean }) {
  const { t } = useTranslation();
  const setOpen = useActivityPanelStore((s) => s.setOpen);
  const closeJob = useActivityPanelStore((s) => s.closeJob);
  const job = run.job === true;
  const wide = useActivityPanelStore((s) => s.wide) && job;
  const close = useCallback(() => {
    if (job) {
      closeJob();
      focusJobDetails(run.runId);
      return;
    }
    setOpen(false, isMobile);
    focusViewActivity(run.runId);
  }, [job, closeJob, setOpen, isMobile, run.runId]);
  const paneRef = useRef<HTMLDivElement>(null);
  const entering = useColumnSlide(paneRef, open);

  if (isMobile) {
    return (
      <MobileBottomSheet
        open={open}
        onOpenChange={(next) => !next && close()}
        title={job ? t('jobPanel.title') : t('activityPanel.title')}
        // A job's tabs and their own scrolling need nearly the whole screen, as the design's drawer takes it.
        maxHeight={job ? '92dvh' : undefined}
      >
        <Box style={{ height: job ? 'calc(92dvh - 88px)' : '52dvh' }}>
          <ActivityPanel run={run} variant="sheet" onClose={close} />
        </Box>
      </MobileBottomSheet>
    );
  }
  return (
    <Box
      ref={paneRef}
      style={{
        position: entering ? 'absolute' : undefined,
        display: 'flex',
        width: wide ? WIDE_PANE_WIDTH : PANE_WIDTH,
        flexShrink: 0,
        transition: 'width var(--motion-control) var(--motion-ease)',
        height: '100%',
        borderLeft: '1px solid var(--border-subtle)',
        backgroundColor: 'var(--color-panel-solid)',
      }}
    >
      <Box style={{ flex: 1, minWidth: 0, height: '100%' }}>
        <ActivityPanel run={run} variant="pane" onClose={close} />
      </Box>
    </Box>
  );
}
