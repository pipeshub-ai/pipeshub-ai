'use client';

import React from 'react';
import { Dialog, Flex, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { IconButton } from './icon-button';
import { DIALOG_WIDTHS, type DialogWidth } from './design-config';

type ContentProps = React.ComponentPropsWithoutRef<typeof Dialog.Content>;

export interface AppDialogProps extends Omit<ContentProps, 'title' | 'size' | 'maxWidth' | 'width'> {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The visible, translated task or question; also the accessible name. */
  title: React.ReactNode;
  /** One or two sentences under the title. */
  description?: React.ReactNode;
  /** Keeps the title for screen readers only, when the content draws its own. */
  hideTitle?: boolean;
  /** sm: a question. md: a short form (default). lg: a long form. xl: a picker or preview. */
  width?: DialogWidth;
  /** Buttons at the end: the secondary one first, then the primary. They stay in sight while the body scrolls. */
  footer?: React.ReactNode;
  /** Work that must not be cut off: Escape, a press outside and the close button do nothing. */
  busy?: boolean;
  /** Shows the round close button. Default: true when there is no footer. */
  closeButton?: boolean;
}

/** The one centred dialog: title, scrolling body, footer. For "are you sure?" use ConfirmationDialog. */
export function AppDialog({
  open,
  onOpenChange,
  title,
  description,
  hideTitle = false,
  width = 'md',
  footer,
  busy = false,
  closeButton = !footer,
  children,
  className,
  ...content
}: AppDialogProps) {
  const { t } = useTranslation();
  const heading = (
    <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
      <Dialog.Title className="app-dialog-title" size="4" weight="medium" mb="0">
        {title}
      </Dialog.Title>
      {description !== undefined && (
        <Dialog.Description className="app-dialog-description" size="2">
          {description}
        </Dialog.Description>
      )}
    </Flex>
  );
  return (
    <Dialog.Root open={open} onOpenChange={(next) => !(busy && !next) && onOpenChange(next)}>
      <Dialog.Content
        {...(description === undefined ? { 'aria-describedby': undefined } : {})}
        {...content}
        maxWidth={DIALOG_WIDTHS[width]}
        className={className ? `app-dialog ${className}` : 'app-dialog'}
      >
        {hideTitle ? (
          <VisuallyHidden>{heading}</VisuallyHidden>
        ) : (
          <div className="app-dialog-header">
            {heading}
            {closeButton && (
              <Dialog.Close>
                <IconButton aria-label={t('common.close')} icon="close" disabled={busy} />
              </Dialog.Close>
            )}
          </div>
        )}
        {children ? <div className="app-dialog-body">{children}</div> : null}
        {footer && <div className="app-dialog-footer">{footer}</div>}
      </Dialog.Content>
    </Dialog.Root>
  );
}
