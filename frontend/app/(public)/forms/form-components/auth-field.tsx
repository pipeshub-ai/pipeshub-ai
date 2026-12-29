'use client';

import React, { useEffect, useImperativeHandle, useRef } from 'react';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { useShake } from '@/app/components/ui/use-shake';

type TextFieldProps = React.ComponentPropsWithoutRef<typeof TextField.Root>;

export interface AuthFieldProps extends Omit<TextFieldProps, 'size' | 'variant' | 'color' | 'radius' | 'value' | 'onChange'> {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  /** Shown in red under the field. When it answers a submit, the field shakes and takes the focus. */
  error?: string;
  /** Help under the field while there is no error. */
  hint?: string;
  /** A small action at the end of the line under the field. */
  action?: React.ReactNode;
  /** Slots of the field, such as a reveal button. */
  children?: React.ReactNode;
}

/** The one field of the sign-in, sign-up and reset forms: label, large control, error or help. */
const AuthField = React.forwardRef<HTMLInputElement, AuthFieldProps>(function AuthField(
  { id, label, value, onChange, error, hint, action, style, children, ...rest },
  ref,
) {
  const input = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => input.current as HTMLInputElement);
  const { ref: box, shake } = useShake();
  // An error on blur stays put: only one that answers a submit moves the field.
  const submitted = useRef(false);

  useEffect(() => {
    const form = input.current?.form;
    const onSubmit = () => {
      submitted.current = true;
    };
    form?.addEventListener('submit', onSubmit);
    return () => form?.removeEventListener('submit', onSubmit);
  }, []);

  useEffect(() => {
    const field = input.current;
    if (!error || !submitted.current || !field) return;
    submitted.current = false;
    shake();
    const first = field.form?.querySelector('[aria-invalid="true"]');
    if (!first || first === field) field.focus();
  }, [error, shake]);

  const note = error || hint;
  const noteId = `${id}-note`;

  return (
    <Flex direction="column" gap="1">
      <Text as="label" htmlFor={id} size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
        {label}
      </Text>
      <div ref={box}>
        <TextField.Root
          {...rest}
          ref={input}
          id={id}
          value={value}
          onChange={(e) => {
            submitted.current = false;
            onChange(e.target.value);
          }}
          size="3"
          color={error ? 'red' : undefined}
          aria-invalid={error ? true : undefined}
          aria-describedby={note ? noteId : undefined}
          style={error ? { ...style, outline: '1px solid var(--red-8)' } : style}
        >
          {children}
        </TextField.Root>
      </div>
      {(note || action) && (
        <Flex align="start" justify="between" gap="3">
          <Text
            id={noteId}
            size="1"
            role={error ? 'alert' : undefined}
            style={{ color: error ? 'var(--red-11)' : 'var(--text-secondary)', overflowWrap: 'anywhere' }}
          >
            {note}
          </Text>
          {action}
        </Flex>
      )}
    </Flex>
  );
});

export default AuthField;
