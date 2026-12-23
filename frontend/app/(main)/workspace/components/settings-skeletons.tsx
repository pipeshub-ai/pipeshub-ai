'use client';

import React from 'react';
import { Box, Flex } from '@radix-ui/themes';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';
import { SettingsPageContainer } from './settings-page-container';

/**
 * Loading placeholders for the settings pages. Each one repeats the page's own layout (the same
 * container, section frames, row padding and fixed sizes), so the content that replaces it lands
 * where the placeholder was. Sizes were measured on the rendered pages at a 1440px viewport; a
 * `Line` is as tall as the text line it stands for.
 */

/** One line of text: a box as tall as the line, with a bar a little shorter inside it. */
export function Line({
  w = '50%',
  lh = 20,
  delay = 0,
  mt = 0,
}: {
  w?: string | number;
  /** Line height of the text being replaced. */
  lh?: number;
  delay?: number;
  mt?: number;
}) {
  return (
    <Flex align="center" style={{ height: lh, marginTop: mt, width: '100%' }}>
      <ShimmerBar width={w} height={Math.max(8, lh - 8)} delay={delay} />
    </Flex>
  );
}

export function Status({ label, children }: { label?: string; children: React.ReactNode }) {
  return (
    <Box role="status" aria-busy="true" aria-label={label} style={{ position: 'relative' }}>
      <SrLabel label={label} />
      {children}
    </Box>
  );
}

/** Page title (20/26) and one line of description (14/20), as every settings page starts. */
export function PageHeaderSkeleton({
  titleW = 160,
  descW = '46%',
  descLines = 1,
  mb = 24,
}: {
  titleW?: string | number;
  descW?: string | number;
  descLines?: number;
  mb?: number;
}) {
  return (
    <Box style={{ marginBottom: mb }}>
      <Line w={titleW} lh={26} />
      <Box style={{ marginTop: 4 }}>
        {Array.from({ length: descLines }).map((_, i) => (
          <Line key={i} w={i === descLines - 1 ? descW : '92%'} lh={20} delay={60 + i * 40} />
        ))}
      </Box>
    </Box>
  );
}

type SectionTone = 'slate' | 'olive';

const TONES: Record<SectionTone, { border: string; bg: string; rowBorder: string; rowBg: string; radius: string }> = {
  slate: {
    border: 'var(--slate-5)',
    bg: 'var(--slate-2)',
    rowBorder: 'var(--slate-4)',
    rowBg: 'var(--slate-1)',
    radius: 'var(--radius-2)',
  },
  olive: {
    border: 'var(--olive-3)',
    bg: 'var(--olive-2)',
    rowBorder: 'var(--olive-3)',
    rowBg: 'transparent',
    radius: 'var(--radius-1)',
  },
};

/** A framed list: header (title 16/24 + description 12/16) over a column of rows. */
function ListSection({
  tone,
  titleW,
  descW,
  divider,
  listPaddingTop = 12,
  mb = 20,
  rows,
  children,
}: {
  tone: SectionTone;
  titleW: string | number;
  descW: string | number;
  /** `slate` sections draw a rule under the header; `olive` ones inset it. */
  divider?: 'full' | 'inset';
  listPaddingTop?: number;
  mb?: number;
  rows?: number;
  children: (index: number) => React.ReactNode;
}) {
  const t = TONES[tone];
  return (
    <Flex
      direction="column"
      style={{
        border: `1px solid ${t.border}`,
        borderRadius: t.radius,
        background: t.bg,
        marginBottom: mb,
      }}
    >
      <Box style={{ padding: '14px 16px', borderBottom: divider === 'full' ? `1px solid ${t.border}` : undefined }}>
        <Line w={titleW} lh={24} />
        <Line w={descW} lh={16} mt={2} delay={50} />
      </Box>
      {divider === 'inset' ? (
        <Box px="4">
          <Box style={{ height: 1, background: t.border }} />
        </Box>
      ) : null}
      <Flex direction="column" gap="2" style={{ padding: `${listPaddingTop}px 14px 12px` }}>
        {Array.from({ length: rows ?? 0 }).map((_, i) => (
          <React.Fragment key={i}>{children(i)}</React.Fragment>
        ))}
      </Flex>
    </Flex>
  );
}

/** A row of a service/provider list: icon tile, name + description, and a trailing control. */
function ProviderRow({
  tone,
  tile,
  padding = '12px 14px',
  index,
  trailing,
  nameW,
  descW,
}: {
  tone: SectionTone;
  tile: number;
  padding?: string;
  index: number;
  trailing: React.ReactNode;
  nameW: string;
  descW: string;
}) {
  const t = TONES[tone];
  return (
    <Flex
      align="center"
      gap="3"
      style={{
        padding,
        border: `1px solid ${t.rowBorder}`,
        borderRadius: t.radius,
        backgroundColor: t.rowBg,
      }}
    >
      <ShimmerBar width={tile} height={tile} radius="var(--radius-2)" delay={index * 60} />
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Line w={nameW} lh={20} delay={index * 60 + 30} />
        <Line w={descW} lh={16} mt={2} delay={index * 60 + 60} />
      </Box>
      {trailing}
    </Flex>
  );
}

const NAME_W = ['18%', '24%', '16%', '28%', '20%', '26%', '22%', '14%', '30%'];
const DESC_W = ['44%', '52%', '36%', '58%', '40%', '48%', '33%', '55%', '46%'];

// ── Services ────────────────────────────────────────────────────────────────

export function ServicesSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={92} descW="40%" />
        {[5, 4].map((rows, s) => (
          <ListSection
            key={s}
            tone="slate"
            divider="full"
            titleW={s === 0 ? 180 : 168}
            descW={s === 0 ? 300 : 360}
            rows={rows}
          >
            {(i) => (
              <ProviderRow
                tone="slate"
                tile={36}
                index={i}
                nameW={NAME_W[i % NAME_W.length]}
                descW={DESC_W[i % DESC_W.length]}
                trailing={<ShimmerBar width={56} height={20} radius="var(--radius-2)" delay={i * 60 + 90} />}
              />
            )}
          </ListSection>
        ))}
      </SettingsPageContainer>
    </Status>
  );
}

// ── Web search ──────────────────────────────────────────────────────────────

export function WebSearchSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={120} descW="52%" />
        <ListSection
          tone="olive"
          divider="inset"
          titleW={190}
          descW={340}
          rows={9}
          mb={24}
        >
          {(i) => (
            <ProviderRow
              tone="olive"
              tile={64}
              index={i}
              nameW={NAME_W[i % NAME_W.length]}
              descW={DESC_W[i % DESC_W.length]}
              trailing={
                <Flex align="center" gap="2">
                  <ShimmerBar width={97} height={20} radius="var(--radius-2)" delay={i * 60 + 90} />
                  <ShimmerBar width={28} height={28} radius="var(--radius-2)" delay={i * 60 + 120} />
                </Flex>
              }
            />
          )}
        </ListSection>
        <ListSection tone="olive" divider="inset" titleW={80} descW={380} rows={1} mb={0}>
          {(i) => (
            <ProviderRow
              tone="olive"
              tile={44}
              index={i}
              nameW="20%"
              descW="52%"
              trailing={<ShimmerBar width={35} height={20} radius="var(--radius-4)" />}
            />
          )}
        </ListSection>
      </SettingsPageContainer>
    </Status>
  );
}

// ── Authentication ──────────────────────────────────────────────────────────

export function AuthenticationSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={150} descW="42%" mb={32} />
        <ListSection tone="olive" divider="inset" titleW={200} descW={420} rows={5} listPaddingTop={44} mb={16}>
          {(i) =>
            i === 4 ? (
              <ShimmerBar width="100%" height={66} radius="var(--radius-3)" delay={280} />
            ) : (
            <ProviderRow
              tone="olive"
              tile={36}
              padding="12px 16px"
              index={i}
              nameW={NAME_W[(i + 2) % NAME_W.length]}
              descW={DESC_W[(i + 1) % DESC_W.length]}
              trailing={<ShimmerBar width={35} height={20} radius="var(--radius-4)" delay={i * 60 + 90} />}
            />
            )}
        </ListSection>
      </SettingsPageContainer>
    </Status>
  );
}

// ── Mail ────────────────────────────────────────────────────────────────────

export function MailSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={64} descW="40%" mb={32} />
        <ListSection tone="olive" divider="inset" titleW={160} descW={330} rows={1} mb={0}>
          {(i) => (
            <ProviderRow
              tone="olive"
              tile={36}
              index={i}
              nameW="12%"
              descW="44%"
              trailing={
                <Flex align="center" gap="2">
                  <ShimmerBar width={84} height={20} radius="var(--radius-2)" />
                  <ShimmerBar width={28} height={28} radius="var(--radius-2)" delay={60} />
                </Flex>
              }
            />
          )}
        </ListSection>
      </SettingsPageContainer>
    </Status>
  );
}

// ── Form pages (General, Profile, Labs, MCP access, Prompts) ────────────────

/** The shared `SettingsSection` frame (olive card, 16px padding, 24/16 header, divider). */
export function FormSection({
  titleW,
  descW,
  children,
  mb = 24,
  header = true,
}: {
  titleW?: string | number;
  descW?: string | number;
  children: React.ReactNode;
  mb?: number;
  header?: boolean;
}) {
  return (
    <Box style={{ marginBottom: mb }}>
      <Flex
        direction="column"
        gap="4"
        style={{
          border: '1px solid var(--olive-3)',
          borderRadius: 'var(--radius-1)',
          padding: 'var(--space-4)',
          background: 'var(--olive-2)',
        }}
      >
        {header ? (
          <>
            <Flex direction="column" gap="1">
              <Line w={titleW ?? 140} lh={24} />
              {descW ? <Line w={descW} lh={16} delay={50} /> : null}
            </Flex>
            <Box style={{ height: 1, backgroundColor: 'var(--gray-5)', width: '100%' }} />
          </>
        ) : null}
        <Flex direction="column" gap="5">
          {children}
        </Flex>
      </Flex>
    </Box>
  );
}

/** `SettingsRow`: label (14/20) and hint (12/16) on the left, a control at 38% on the right. */
export function FormRow({
  nameW = '26%',
  descW = '52%',
  descLines = 1,
  control,
  index = 0,
}: {
  nameW?: string;
  descW?: string;
  descLines?: number;
  control?: React.ReactNode;
  index?: number;
}) {
  return (
    <Flex align="center" justify="between" style={{ width: '100%' }}>
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Line w={nameW} lh={20} delay={index * 60} />
        {Array.from({ length: descLines }).map((_, i) => (
          <Line
            key={i}
            w={i === descLines - 1 ? descW : '90%'}
            lh={16}
            mt={i === 0 ? 2 : 0}
            delay={index * 60 + 40}
          />
        ))}
      </Box>
      <Box style={{ width: '38%', minWidth: 200, flexShrink: 0 }}>
        {control ?? <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={index * 60 + 80} />}
      </Box>
    </Flex>
  );
}

export const SwitchBar = ({ delay = 0 }: { delay?: number }) => (
  <Flex justify="end" style={{ width: '100%' }}>
    <ShimmerBar width={28} height={16} radius="999px" delay={delay} />
  </Flex>
);

const Avatar = () => (
  <Flex align="center" justify="end" gap="2" style={{ width: '100%' }}>
    <ShimmerBar width={32} height={32} radius="999px" />
    <ShimmerBar width={32} height={32} radius="var(--radius-2)" delay={60} />
  </Flex>
);

export function GeneralSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={92} descW="30%" mb={32} />
        <FormSection titleW={130}>
          <FormRow nameW="12%" descW="40%" control={<Avatar />} />
          {[0, 1, 2].map((i) => (
            <FormRow key={i} index={i + 1} nameW={['24%', '20%', '22%'][i]} descW={['38%', '46%', '48%'][i]} />
          ))}
        </FormSection>
        <FormSection titleW={140}>
          {[0, 1, 2, 3, 4].map((i) => (
            <FormRow key={i} index={i} nameW={['24%', '16%', '22%', '12%', '20%'][i]} descW={['44%', '36%', '40%', '30%', '38%'][i]} />
          ))}
        </FormSection>
        <FormSection titleW={190}>
          <FormRow nameW="30%" descW="56%" descLines={2} control={<SwitchBar />} />
          <FormRow nameW="26%" descW="48%" descLines={2} control={<SwitchBar delay={60} />} index={1} />
          <FormRow nameW="28%" descW="40%" control={<SwitchBar delay={120} />} index={2} />
        </FormSection>
      </SettingsPageContainer>
    </Status>
  );
}

export function ProfileSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={72} descW="32%" mb={32} />
        <FormSection titleW={72}>
          <FormRow nameW="26%" descW="46%" control={<Avatar />} />
          {[0, 1, 2].map((i) => (
            <FormRow key={i} index={i + 1} nameW={['18%', '20%', '24%'][i]} descW={['40%', '34%', '48%'][i]} />
          ))}
        </FormSection>
        <FormSection titleW={150}>
          <FormRow nameW="10%" descW="26%" />
        </FormSection>
        <FormSection titleW={150}>
          <FormRow
            nameW="22%"
            descW="56%"
            control={
              <Flex justify="end">
                <ShimmerBar width={130} height={32} radius="var(--radius-2)" />
              </Flex>
            }
          />
        </FormSection>
      </SettingsPageContainer>
    </Status>
  );
}

export function LabsSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={64} descW="30%" mb={32} />
        <FormSection header={false}>
          <FormRow
            nameW="30%"
            descW="52%"
            control={<ShimmerBar width={158} height={32} radius="var(--radius-2)" />}
          />
          <ShimmerBar width="100%" height={50} radius="var(--radius-2)" delay={80} />
        </FormSection>
        <FormSection titleW={120} descW={300}>
          {Array.from({ length: 8 }).map((_, i) => (
            <FormRow
              key={i}
              index={i}
              nameW={['26%', '22%', '18%', '20%', '30%', '16%', '18%', '24%'][i]}
              descW={['58%', '70%', '62%', '50%', '78%', '66%', '60%', '72%'][i]}
              descLines={[2, 1, 2, 1, 1, 1, 1, 1][i]}
              control={<SwitchBar delay={i * 60} />}
            />
          ))}
          <ShimmerBar width="100%" height={66} radius="var(--radius-1)" delay={500} />
        </FormSection>
        <ShimmerBar width="100%" height={74} radius="var(--radius-1)" delay={560} />
      </SettingsPageContainer>
    </Status>
  );
}

export function McpAccessSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={118} descW="50%" mb={32} />
        <FormSection titleW={170} descW={430}>
          <Box>
            <Line w={90} lh={16} />
            <Flex gap="2" align="center" style={{ marginTop: 4 }}>
              <ShimmerBar width="100%" height={30} radius="var(--radius-2)" />
            </Flex>
          </Box>
          <Flex gap="1" wrap="wrap">
            {[55, 66, 54, 62, 70].map((w, i) => (
              <ShimmerBar key={i} width={w} height={32} radius="var(--radius-2)" delay={i * 40} />
            ))}
          </Flex>
          <Box>
            <Line w="96%" lh={14} />
            <Line w="64%" lh={14} delay={40} />
          </Box>
        </FormSection>
        <FormSection header={false}>
          <FormRow nameW="22%" descW="58%" descLines={2} control={<SwitchBar />} />
          <FormRow nameW="18%" descW="62%" control={<SwitchBar delay={60} />} index={1} />
        </FormSection>
        <Box style={{ marginTop: -4 }}>
          <Line w={200} lh={24} />
          <Line w="58%" lh={16} mt={4} delay={40} />
        </Box>
        <Flex align="center" justify="between" gap="3" wrap="wrap" style={{ marginTop: 8 }}>
          <ShimmerBar width="100%" height={32} radius="var(--radius-2)" style={{ flex: "1 1 240px", maxWidth: 624, minWidth: 0 }} />
          <Flex gap="1" wrap="wrap">
            {[40, 78, 140, 36].map((w, i) => (
              <ShimmerBar key={i} width={w} height={32} radius="var(--radius-2)" delay={i * 40} />
            ))}
          </Flex>
        </Flex>
        <Flex direction="column" gap="3" style={{ marginTop: 24 }}>
          {Array.from({ length: 7 }).map((_, i) => (
            <Flex
              key={i}
              align="center"
              gap="3"
              style={{
                height: 74,
                padding: '0 16px',
                border: '1px solid var(--olive-3)',
                borderRadius: 'var(--radius-1)',
                background: 'var(--olive-2)',
              }}
            >
              <ShimmerBar width={20} height={20} radius="var(--radius-1)" delay={i * 50} />
              <Box style={{ flex: 1 }}>
                <Line w={['20%', '24%', '22%', '18%', '26%', '21%', '19%'][i]} lh={20} delay={i * 50 + 30} />
                <Line w={['46%', '52%', '40%', '58%', '44%', '50%', '38%'][i]} lh={16} mt={2} delay={i * 50 + 60} />
              </Box>
              <ShimmerBar width={28} height={16} radius="999px" delay={i * 50 + 90} />
            </Flex>
          ))}
        </Flex>
      </SettingsPageContainer>
    </Status>
  );
}

export function PromptsSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={90} descW="40%" descLines={2} mb={32} />
        <ShimmerBar width="100%" height={56} radius="var(--radius-1)" style={{ marginBottom: 20 }} />
        <FormSection titleW={90} descW={520}>
          <Flex align="center" justify="between" style={{ height: 36 }}>
            <Line w={160} lh={20} />
            <ShimmerBar width={110} height={32} radius="var(--radius-2)" delay={60} />
          </Flex>
          <ShimmerBar width="100%" height={132} radius="var(--radius-2)" delay={100} />
        </FormSection>
        <ShimmerBar width="100%" height={70} radius="var(--radius-1)" delay={160} />
      </SettingsPageContainer>
    </Status>
  );
}

export function StorageSkeleton({ label }: { label?: string }) {
  return (
    <Status label={label}>
      <SettingsPageContainer>
        <PageHeaderSkeleton titleW={80} descW="36%" mb={32} />
        <FormSection titleW={130}>
          {[0, 1, 2].map((i) => (
            <FormRow key={i} index={i} nameW={['14%', '18%', '16%'][i]} descW={['30%', '26%', '34%'][i]} />
          ))}
        </FormSection>
        <FormSection titleW={150}>
          {[0, 1, 2, 3].map((i) => (
            <FormRow key={i} index={i} nameW={['20%', '16%', '22%', '18%'][i]} descW={['40%', '36%', '44%', '30%'][i]} />
          ))}
        </FormSection>
      </SettingsPageContainer>
    </Status>
  );
}
