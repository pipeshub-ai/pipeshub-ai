'use client';

import { DropdownMenu } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

interface VersionSwitcherProps {
  /** Version currently loaded in the preview. */
  version: number;
  /** Highest version that exists for this artifact. */
  latestVersion: number;
  onVersionChange: (version: number) => void | Promise<void>;
  /** True while a switch triggered by `onVersionChange` is in flight. */
  isSwitching?: boolean;
}

/**
 * Claude-style version pill: shows "v{n}" and, when older versions exist,
 * expands into a dropdown listing every version 1..latestVersion (newest
 * first) so the user can jump directly to any prior render of an artifact
 * instead of only ever seeing the newest copy.
 */
export function VersionSwitcher({
  version,
  latestVersion,
  onVersionChange,
  isSwitching = false,
}: VersionSwitcherProps) {
  if (latestVersion <= 1) return <Badge tone="accent" aria-label={`Version ${version}`}>v{version}</Badge>;

  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger>
        <Button
          intent="accent"
          size="sm"
          iconEnd="expand_more"
          type="button"
          loading={isSwitching}
          aria-label={`Version ${version}, switch version`}
          title="Switch version"
        >
          v{version}
        </Button>
      </DropdownMenu.Trigger>
      <DropdownMenu.Content align="end">
        <DropdownMenu.RadioGroup
          value={String(version)}
          onValueChange={(next) => {
            if (Number(next) !== version) void onVersionChange(Number(next));
          }}
        >
          {Array.from({ length: latestVersion }, (_, i) => latestVersion - i).map((v) => (
            <DropdownMenu.RadioItem key={v} value={String(v)}>
              Version {v}
              {v === latestVersion ? ' (latest)' : ''}
            </DropdownMenu.RadioItem>
          ))}
        </DropdownMenu.RadioGroup>
      </DropdownMenu.Content>
    </DropdownMenu.Root>
  );
}
