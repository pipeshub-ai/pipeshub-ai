'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import type { BotType } from '../types';

const BOT_ICON_MAP: Record<BotType, string> = {
  slack: '/icons/connectors/slack.svg',
  discord: '/icons/connectors/discord.svg',
  telegram: '/icons/connectors/telegram.svg',
  github: '/icons/connectors/github.svg',
};

interface BotCardProps {
  name: string;
  botType: BotType;
  agentName?: string;
  onManage: () => void;
}

export function BotCard({ name, botType, agentName, onManage }: BotCardProps) {
  const { t } = useTranslation();
  const [iconError, setIconError] = useState(false);

  return (
    <CatalogCard
      logo={
        iconError ? (
          <MaterialIcon name="smart_toy" size={18} />
        ) : (
          <img
            src={BOT_ICON_MAP[botType]}
            alt=""
            width={18}
            height={18}
            onError={() => setIconError(true)}
            style={{ display: 'block', objectFit: 'contain' }}
          />
        )
      }
      title={name}
      meta={t(`workspace.bots.types.${botType}`)}
      description={agentName || t('workspace.bots.defaultAssistant')}
      action={
        <Button type="button" intent="secondary" size="sm" icon="settings" onClick={onManage}>
          {t('workspace.actions.cta.manage')}
        </Button>
      }
    />
  );
}
