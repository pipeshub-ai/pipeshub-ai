'use client';

import React from 'react';
import { Box, Flex, Separator } from '@radix-ui/themes';
import { ShimmerBar } from '@/app/components/data-display/page-skeletons';
import { Line, Status } from '@/app/(main)/workspace/components/settings-skeletons';
import { isNoneAuthType, isOAuthType } from '../utils/auth-helpers';

/**
 * Shimmers for the connector and action setup forms. Each follows the form it stands in for, shaped by what is known
 * before the fields arrive: the sign-in method, how many there are, the documentation links.
 */

const CARD: React.CSSProperties = {
  padding: 16,
  backgroundColor: 'var(--surface-subtle)',
  border: '1px solid var(--border-subtle)',
  borderRadius: 'var(--radius-2)',
  width: '100%',
  boxSizing: 'border-box',
};

export function SkeletonCard({ children, style }: { children: React.ReactNode; style?: React.CSSProperties }) {
  return (
    <Flex direction="column" gap="4" style={{ ...CARD, ...style }}>
      {children}
    </Flex>
  );
}

/** A label, its 32px input and, for most fields, a line of help. */
export function FieldSkeleton({ i = 0, help = true, height = 32 }: { i?: number; help?: boolean; height?: number }) {
  return (
    <Flex direction="column" gap="1">
      <Line w={`${18 + ((i * 7) % 14)}%`} delay={i * 80} />
      <ShimmerBar height={height} radius="var(--radius-2)" delay={i * 80 + 40} />
      {help && <Line w={`${44 + ((i * 11) % 24)}%`} lh={16} mt={2} delay={i * 80 + 80} />}
    </Flex>
  );
}

/** A section's title with the small text under it. */
export function HeadingSkeleton({ w = '36%', lines = 1, lh = 24 }: { w?: string; lines?: number; lh?: number }) {
  return (
    <Flex direction="column" gap="1">
      <Line w={w} lh={lh} />
      <Box>
        {Array.from({ length: lines }, (_, i) => (
          <Line key={i} w={i < lines - 1 ? '94%' : '62%'} lh={18} delay={40 + i * 30} />
        ))}
      </Box>
    </Flex>
  );
}

/** The callback URL to copy, in its box. */
export function RedirectUrlSkeleton() {
  return (
    <Flex direction="column" gap="2">
      <HeadingSkeleton w="34%" lh={20} />
      <ShimmerBar height={40} radius="var(--radius-2)" delay={80} />
    </Flex>
  );
}

function DocumentationSkeleton({ links }: { links: number }) {
  if (links === 0) return null;
  return (
    <Flex direction="column" gap="3">
      <HeadingSkeleton w="32%" />
      <Flex direction="column" gap="2">
        {Array.from({ length: links }, (_, i) => (
          <Flex
            key={i}
            align="center"
            gap="2"
            style={{ ...CARD, borderRadius: 'var(--radius-1)', height: 42, padding: '0 8px 0 12px' }}
          >
            <ShimmerBar width={16} height={16} delay={i * 60} />
            <Line w={i % 2 ? '38%' : '46%'} delay={i * 60 + 30} />
            <ShimmerBar width={24} height={24} delay={i * 60 + 60} />
          </Flex>
        ))}
      </Flex>
    </Flex>
  );
}

/** The Authenticate tab. */
export function AuthenticateSkeleton({
  label,
  creating,
  authType,
  authMethods,
  docLinks,
}: {
  label: string;
  creating: boolean;
  authType: string;
  authMethods: number;
  docLinks: number;
}) {
  const credentials = (
    <>
      <HeadingSkeleton w="44%" />
      <Flex direction="column" gap="5">
        <FieldSkeleton i={0} />
        <FieldSkeleton i={1} />
      </Flex>
    </>
  );
  return (
    <Status label={label}>
      <Flex direction="column" gap="6" style={{ padding: 'var(--space-1) 0' }}>
        <DocumentationSkeleton links={docLinks} />
        {creating && <FieldSkeleton help={false} />}
        {creating && authMethods > 1 && (
          <SkeletonCard>
            <HeadingSkeleton />
            <ShimmerBar height={32} radius="var(--radius-2)" />
          </SkeletonCard>
        )}
        {isNoneAuthType(authType) ? (
          <ShimmerBar height={44} radius="var(--radius-2)" />
        ) : isOAuthType(authType) ? (
          <SkeletonCard>
            <RedirectUrlSkeleton />
            <Separator size="4" />
            <OAuthAppPickerSkeleton />
            <Separator size="4" />
            {credentials}
          </SkeletonCard>
        ) : (
          <Flex direction="column" gap="5">
            {credentials}
          </Flex>
        )}
      </Flex>
    </Status>
  );
}

function OAuthAppPickerSkeleton() {
  return (
    <Flex direction="column" gap="3">
      <HeadingSkeleton w="18%" lh={20} />
      <ShimmerBar height={40} radius="var(--radius-2)" delay={60} />
    </Flex>
  );
}

/** The Authorize tab: one card that opens the provider's sign-in. */
export function AuthorizeSkeleton({ label }: { label: string }) {
  return (
    <Status label={label}>
      <Box style={{ padding: 'var(--space-1) 0' }}>
        <SkeletonCard>
          <HeadingSkeleton w="42%" lines={2} />
          <ShimmerBar width={24} height={24} radius="var(--radius-2)" />
          <HeadingSkeleton w="38%" lh={20} />
          <ShimmerBar height={32} radius="var(--radius-2)" />
        </SkeletonCard>
      </Box>
    </Status>
  );
}

/** The Configure tab: the instance, how it syncs, and what it brings in. */
export function ConfigureSkeleton({ label }: { label: string }) {
  return (
    <Status label={label}>
      <Flex direction="column" gap="5" style={{ padding: 'var(--space-1) 0' }}>
        <SkeletonCard>
          <Flex align="center" justify="between" style={{ height: 24 }}>
            <ShimmerBar width={72} height={16} />
            <ShimmerBar width={96} height={12} delay={40} />
          </Flex>
        </SkeletonCard>
        <SkeletonCard>
          <HeadingSkeleton w="28%" />
          <FieldSkeleton i={0} />
          <FieldSkeleton i={1} />
        </SkeletonCard>
        <Box style={{ padding: '0 17px' }}>
          <HeadingSkeleton w="22%" />
        </Box>
        {[0, 1].map((i) => (
          <SkeletonCard key={i}>
            <HeadingSkeleton w="30%" />
            <ShimmerBar height={32} radius="var(--radius-2)" delay={i * 80 + 60} />
          </SkeletonCard>
        ))}
      </Flex>
    </Status>
  );
}

/** The form that adds an action, or edits a personal one. */
export function ActionSetupSkeleton({
  label,
  authType,
  authMethods,
  docLinks,
  redirectUrl,
}: {
  label: string;
  authType: string;
  /** How many the form offers to pick from. */
  authMethods: number;
  docLinks: number;
  redirectUrl: boolean;
}) {
  return (
    <Status label={label}>
      <Flex direction="column" gap="6" style={{ padding: '4px 0' }}>
        <DocumentationSkeleton links={docLinks} />
        <Flex direction="column" gap="1">
          <Line w="34%" lh={26} />
          <Line w="82%" lh={20} delay={40} />
        </Flex>
        <Separator size="4" />
        <Line w="26%" />
        {redirectUrl && (
          <SkeletonCard>
            <RedirectUrlSkeleton />
          </SkeletonCard>
        )}
        <FieldSkeleton help={false} />
        {authMethods > 1 && <FieldSkeleton i={1} help={false} />}
        {!isNoneAuthType(authType) && <CredentialFieldsSkeleton />}
        <Flex direction="column" gap="2">
          <Line w="28%" />
          <Flex gap="2" wrap="wrap">
            {[88, 112, 72, 104, 96, 120, 80].map((w, i) => (
              <ShimmerBar key={i} width={w} height={20} delay={i * 40} />
            ))}
          </Flex>
        </Flex>
      </Flex>
    </Status>
  );
}

/** The credential fields inside a form that is already on screen. */
export function CredentialFieldsSkeleton({
  label,
  heading = false,
  gap = '3',
}: {
  label?: string;
  heading?: boolean;
  gap?: '3' | '4';
}) {
  const fields = (
    <Flex direction="column" gap={gap}>
      {heading && <Line w="26%" />}
      <FieldSkeleton i={0} />
      <FieldSkeleton i={1} />
    </Flex>
  );
  return label ? <Status label={label}>{fields}</Status> : fields;
}

/** The body of the dialog that connects someone to an action: a note for OAuth, else the fields to fill in. */
export function ToolsetCredentialsSkeleton({ label, authType }: { label: string; authType: string }) {
  return (
    <Status label={label}>
      {isOAuthType(authType) ? (
        <ShimmerBar height={48} radius="var(--radius-3)" />
      ) : isNoneAuthType(authType) ? (
        <Line w="58%" />
      ) : (
        <Flex direction="column" gap="4">
          <Separator size="4" />
          <CredentialFieldsSkeleton heading gap="4" />
        </Flex>
      )}
    </Status>
  );
}
