'use client';

import { Trans, useTranslation } from 'react-i18next';

import React, { useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text, Heading } from '@radix-ui/themes';
import { useOnboardingTourStore } from './store';
import { getTourStatus } from './api';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ProgressLine } from '@/app/components/ui/progress-line';
import type { TourStepId } from './types';

// ===============================
// TourStepRow
// ===============================

function TourStepRow({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="hover-row"
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 'var(--space-2)',
        width: '100%',
        minHeight: 32,
        padding: '0 var(--space-2)',
        borderRadius: 'var(--radius-2)',
        font: 'inherit',
        textAlign: 'left',
      }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--text-primary)', flex: 1 }}>
        {label}
      </Text>
      <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" />
    </button>
  );
}

// ===============================
// OnboardingTour
// ===============================

export function OnboardingTour() {
  const { t } = useTranslation();
  const router = useRouter();
  const isMobile = useIsMobile();
  const { isVisible, tourState, showTour, completeStep, dismissTour, hydrateTour } =
    useOnboardingTourStore();

  // Fetch tour state from API on first mount
  useEffect(() => {
    getTourStatus()
      .then((state) => hydrateTour(state))
      .catch(() => showTour());
  }, []);

  if (isMobile || !isVisible || !tourState || tourState.status === 'hidden') return null;

  const isCompleted = tourState.status === 'completed';
  // Reserve 10% as the baseline "started" indicator; the API's completionPercentage
  // fills the remaining 90% (e.g. 33 % → 10 + 0.33 × 90 ≈ 40%).
  const loaderPercentage = isCompleted ? 100 : 10 + (tourState.completionPercentage / 100) * 90;
  const pendingSteps = isCompleted ? [] : tourState.stepsOrder;

  const handleStepClick = (stepId: TourStepId, relativeLink: string) => {
    completeStep(stepId);
    router.push(relativeLink);
  };

  return (
    <Card
      data-tour="onboarding"
      className="enter"
      style={{
        position: 'fixed',
        bottom: 'var(--space-4)',
        left: 'var(--space-2)',
        width: 216,
        zIndex: 'var(--z-panel)',
        boxShadow: 'var(--shadow-5)',
      }}
    >
      {/* ── Header row ───────────────────────────────── */}
      <Flex justify="between" align="start" style={{ marginBottom: '12px' }}>
        {/* Pixel icon — bulb while in progress, checkmark when all done */}
        <img
          src={isCompleted ? '/icons/tour/pixel-check.svg' : '/icons/tour/pixel-bulb.svg'}
          alt=""
          style={{ width: '24px', height: '30px', display: 'block', flexShrink: 0 }}
        />

        {/* Close / dismiss — only visible in the completed state */}
        {isCompleted && (
          <IconButton icon="close" aria-label={t('onboarding.tour.dismiss')} onClick={() => dismissTour()} />
        )}
      </Flex>

      {/* ── Title — comes directly from the API response ── */}
      <Heading
        size="2"
        style={{
          color: 'var(--text-primary)',
          fontWeight: 700,
          lineHeight: '1.3',
          marginBottom: '6px',
        }}
      >
        {tourState.title}
      </Heading>

      {/* ── Description ──────────────────────────────────── */}
      {isCompleted ? (
        <Text
          size="1"
          style={{
            color: 'var(--text-secondary)',
            lineHeight: '1.5',
            display: 'block',
            marginBottom: '14px',
          }}
        >
          <Trans
            i18nKey="onboarding.tour.completedDescription"
            components={{
              docs: <a
                href="https://docs.pipeshub.com/"
                target="_blank"
                rel="noopener noreferrer"
                style={{ color: 'var(--accent-11)', textDecoration: 'none' }}
              />,
            }}
          />
        </Text>
      ) : (
        <Text
          size="1"
          style={{
            color: 'var(--text-secondary)',
            lineHeight: '1.5',
            display: 'block',
            marginBottom: '14px',
          }}
        >
          {tourState.subtitle}
        </Text>
      )}

      {/* ── Progress ─────────────────────── */}
      <Box style={{ marginBottom: pendingSteps.length > 0 ? '14px' : '0' }}>
        <div
          role="progressbar"
          aria-label={`Progress: ${Math.round(loaderPercentage)}%`}
          aria-valuenow={Math.round(loaderPercentage)}
          aria-valuemin={0}
          aria-valuemax={100}
        >
          <ProgressLine share={loaderPercentage / 100} />
        </div>
      </Box>

      {/* ── Steps list — rendered from the API's stepsOrder ── */}
      {!isCompleted && pendingSteps.length > 0 && (
        <Flex direction="column" style={{ gap: 0 }}>
          {pendingSteps.map((stepId) => {
            const detail = tourState.stepsDetails[stepId];
            if (!detail) return null;
            return (
              <TourStepRow
                key={stepId}
                label={detail.title}
                onClick={() => handleStepClick(stepId, detail.relativeLink)}
              />
            );
          })}
        </Flex>
      )}
    </Card>
  );
}
