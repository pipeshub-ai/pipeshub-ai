'use client';

import { useTranslation } from 'react-i18next';
import { Button } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

export function McpAddServerButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <Button type="button" size="2" className="touch-hit" onClick={onClick}>
      <MaterialIcon name="add" size={16} color="currentColor" />
      {t('workspace.mcpServers.addServer')}
    </Button>
  );
}
