// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

'use client';

import React, { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FieldLabel } from '@/app/(main)/workspace/authentication/components/forms/field-label';
import type { XmlUploadFieldDef } from '@/app/(main)/workspace/authentication/constants';
import { parseSamlMetadata } from '../../../../../../lib/auth/saml-metadata';


// ── Component ─────────────────────────────────────────────────

interface XmlUploadFieldProps {
  field: XmlUploadFieldDef;
  onPopulate: (values: Record<string, string>) => void;
}

export function XmlUploadField({ field, onPopulate }: XmlUploadFieldProps) {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement>(null);
  const [fileName, setFileName] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const handleChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    setError(null);
    setFileName(file.name);

    const reader = new FileReader();
    reader.onload = (ev) => {
      const text = ev.target?.result;
      if (typeof text !== 'string') return;
      const result = parseSamlMetadata(text);
      if (result.errorKind) {
        setFileName(null);
        const errorKey = {
          'malformed': 'workspace.authentication.xmlUpload.parseError',
          'not-saml': 'workspace.authentication.xmlUpload.notSamlError',
          'invalid-url': 'workspace.authentication.xmlUpload.invalidUrlError',
          'invalid-cert': 'workspace.authentication.xmlUpload.invalidCertError',
        }[result.errorKind];
        setError(t(errorKey));
        return;
      }
      if (result.values) onPopulate(result.values);
    };
    reader.onerror = () => {
      setFileName(null);
      setError(t('workspace.authentication.xmlUpload.readError'));
    };
    reader.readAsText(file);

    // Reset so the same file can be re-selected after clearing
    e.target.value = '';
  };

  return (
    <Flex direction="column" gap="1">
      <FieldLabel label={field.label} labelSuffix={field.labelSuffix} />

      <Flex align="center" gap="2">
        <Button
          intent="secondary"
          type="button"
          onClick={() => inputRef.current?.click()}
        >
          <MaterialIcon name="upload_file" size={16} color="var(--text-secondary)" />
          Choose XML File
        </Button>

        {fileName && (
          <Flex align="center" gap="1">
            <MaterialIcon name="description" size={14} color="var(--text-secondary)" />
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {fileName}
            </Text>
            <Box
              style={{ cursor: 'pointer', lineHeight: 0 }}
              onClick={() => {
                setFileName(null);
                setError(null);
              }}
            >
              <MaterialIcon name="close" size={14} color="var(--text-secondary)" />
            </Box>
          </Flex>
        )}
      </Flex>

      <input
        ref={inputRef}
        type="file"
        accept=".xml,application/xml,text/xml"
        hidden
        onChange={handleChange}
      />

      {error ? (
        <Text size="1" style={{ color: 'var(--red-9)' }}>
          {error}
        </Text>
      ) : (
        field.helperText && (
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {field.helperText}
          </Text>
        )
      )}
    </Flex>
  );
}
