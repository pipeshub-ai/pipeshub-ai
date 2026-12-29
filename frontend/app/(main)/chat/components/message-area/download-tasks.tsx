'use client';

import React, { useCallback } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { apiClient } from '@/lib/api';
import { isTrustedApiUrl, isSignedUrl, type DownloadTask } from '../../utils/parse-download-markers';

interface DownloadTasksProps {
  tasks: DownloadTask[];
}

export function DownloadTasks({ tasks }: DownloadTasksProps) {
  const handleDownload = useCallback(async (task: DownloadTask) => {
    try {
      // Signed URLs carry their own auth. Untrusted origins (anything not
      // matching our configured backend) are handled via direct anchor click
      // — marker URLs come from LLM output, a prompt-injection surface, so
      // never attach the user's bearer token to a foreign host.
      if (isSignedUrl(task.url) || !isTrustedApiUrl(task.url)) {
        const a = document.createElement('a');
        a.href = task.url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.download = task.fileName;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        return;
      }

      // Same-origin internal API — axios instance attaches the auth token.
      const response = await apiClient.get(task.url, { responseType: 'blob' });
      const objectUrl = window.URL.createObjectURL(response.data);
      try {
        const a = document.createElement('a');
        a.href = objectUrl;
        a.download = task.fileName;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      } finally {
        window.URL.revokeObjectURL(objectUrl);
      }
    } catch (e) {
      console.error('Download failed:', e);
    }
  }, []);

  if (tasks.length === 0) return null;

  return (
    <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-3)' }}>
      <Text size="1" color="gray">
        You can download the complete query results:
      </Text>
      <Flex gap="2" wrap="wrap">
        {tasks.map((task, idx) => (
          <Button
            intent="secondary"
            size="sm"
            icon="download"
            key={`${task.fileName}-${idx}`}
            onClick={() => handleDownload(task)}
          >
            {task.fileName}
          </Button>
        ))}
      </Flex>
    </Flex>
  );
}
