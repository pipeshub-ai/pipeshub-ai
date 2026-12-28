'use client';

import { Suspense } from 'react';
import { Box, Text } from '@radix-ui/themes';
import { useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { AgentBuilder } from '@/config';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { RouteLoadingFallback } from '@/app/(main)/components/route-loading';

/**
 * Edit an existing agent. Uses query param because `output: 'export'` disallows
 * dynamic `[agentKey]` segments without a fixed `generateStaticParams` list.
 *
 * URL: `/agents/edit?agentKey=<uuid>`
 */
function EditAgentContent() {
  const { t } = useTranslation();
  const searchParams = useSearchParams();
  const agentKey = searchParams.get('agentKey')?.trim() || '';

  if (!agentKey) {
    return (
      <Box p="4">
        <Text size="2" color="gray">
          {t('agents.missingAgentKey')}
        </Text>
      </Box>
    );
  }

  return <AgentBuilder agentKey={agentKey} />;
}

export default function EditAgentPage() {
  return (
    <ServiceGate services={['query']}>
      <Box style={{ height: '100%', minHeight: 0, display: 'flex', flexDirection: 'column' }}>
        {/* The app's own page loader, as on a reload: not a list skeleton shaped like no part of the builder. */}
        <Suspense fallback={<RouteLoadingFallback />}>
          <EditAgentContent />
        </Suspense>
      </Box>
    </ServiceGate>
  );
}
