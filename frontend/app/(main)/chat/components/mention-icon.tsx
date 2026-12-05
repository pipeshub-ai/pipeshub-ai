'use client';

import React from 'react';
import { KbNodeNameIcon } from '@/app/(main)/knowledge-base/utils/kb-node-name-icon';
import type { NodeType } from '@/app/(main)/knowledge-base/types';

interface MentionIconProps {
  nodeType: string;
  connector?: string | null;
  extension?: string | null;
  mimeType?: string | null;
  name: string;
  size?: number;
}

/** A mentioned node's icon: an app its own mark, anything else its file or folder icon with its app in the corner. */
export function MentionIcon({ nodeType, connector, extension, mimeType, name, size = 13 }: MentionIconProps) {
  const app = (connector ?? '').trim();
  // The app itself shows its own mark; what lives in the app shows its file or folder with the app's mark in the corner.
  if (app && app.toUpperCase() !== 'KB' && (!nodeType || nodeType === 'app')) {
    return <KbNodeNameIcon isKnowledgeHub nodeType="app" connector={app} name={name} size={size} />;
  }
  return (
    <KbNodeNameIcon
      isKnowledgeHub
      nodeType={(nodeType || 'record') as NodeType}
      connector={app || null}
      extension={extension}
      mimeType={mimeType}
      name={name}
      size={size}
    />
  );
}
