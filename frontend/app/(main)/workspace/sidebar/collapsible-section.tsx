'use client';

import { Flex } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ELEMENT_HEIGHT, ICON_SIZE_DEFAULT } from '@/app/components/sidebar';
import { SIDEBAR_FOCUS_CLASS, SIDEBAR_ROW_TINT_CLASS } from '@/app/components/sidebar/sidebar-focus-style';
import { Fold } from '@/app/components/ui/fold';

interface CollapsibleSectionProps {
  /** Icon name for the section header (Google Material Icon) */
  icon: string;
  /** Label for the collapsible header */
  label: string;
  /** Whether the section is expanded */
  isExpanded: boolean;
  /** Toggle expand/collapse */
  onToggle: () => void;
  /** Child items to render when expanded */
  children: React.ReactNode;
}

/**
 * Collapsible sidebar section — used for the "People" dropdown.
 *
 * Header row: icon + label + expand_more chevron. It is a disclosure, not a page, so it only ever shows the hover
 * fill (the subtle fill, lighter than selected); the selected look belongs to the row of the page you are on.
 * Children rendered below when expanded.
 */
export function CollapsibleSection({
  icon,
  label,
  isExpanded,
  onToggle,
  children,
}: CollapsibleSectionProps) {
  return (
    <Flex direction="column" style={{ width: '100%' }}>
      {/* Collapsible header */}
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={isExpanded}
        className={`${SIDEBAR_FOCUS_CLASS} ${SIDEBAR_ROW_TINT_CLASS}`}
        style={{
          // Reset native button defaults
          appearance: 'none',
          margin: 0,
          font: 'inherit',
          color: 'inherit',
          textDecoration: 'none',
          // Layout
          display: 'flex',
          alignItems: 'center',
          gap: 'var(--space-2)',
          width: '100%',
          height: ELEMENT_HEIGHT,
          padding: '0 12px',
          boxSizing: 'border-box',
          flexShrink: 0,
          // Visual
          borderRadius: 'var(--radius-1)',
          border: '1px solid transparent',
          transition: 'background-color var(--motion-micro) var(--motion-ease)',
          cursor: 'pointer',
        }}
      >
        <MaterialIcon name={icon} size={ICON_SIZE_DEFAULT} color="var(--text-secondary)" />
        <span
          style={{
            flex: 1,
            fontSize: 'var(--font-size-2)',
            fontWeight: 400,
            lineHeight: '20px',
            color: 'var(--text-secondary)',
            textAlign: 'left',
          }}
        >
          {label}
        </span>
        <MaterialIcon
          name="expand_more"
          size={ICON_SIZE_DEFAULT}
          color="var(--text-secondary)"
          style={{
            transition: 'transform var(--motion-micro) var(--motion-ease)',
            transform: isExpanded ? 'rotate(0deg)' : 'rotate(-90deg)',
          }}
        />
      </button>

      {/* Children (sub-items) */}
      <Fold open={isExpanded}>{children}</Fold>
    </Flex>
  );
}
