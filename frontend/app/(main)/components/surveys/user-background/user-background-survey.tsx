'use client';

import React, { useState } from 'react';
import { Grid } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { submitUserBackgroundSurvey } from '@/app/(main)/onboarding/api';
import { useBrand } from '@/lib/branding';

// ===============================
// DEV FLAG — set to false to hide the survey
// ===============================
const isUserBackgroundSurveyActive = process.env.NEXT_PUBLIC_USER_BACKGROUND_SURVEY_ACTIVE === 'true';

// ===============================
// Role Options
// ===============================

const ROLE_OPTIONS = [
  { value: 'software-developer', label: 'Software Developer' },
  { value: 'product-manager', label: 'Product Manager' },
  { value: 'marketer', label: 'Marketer' },
  { value: 'designer', label: 'Designer' },
  { value: 'project-manager', label: 'Project Manager' },
  { value: 'operations', label: 'Operations' },
  { value: 'it-support', label: 'IT Support Specialist' },
  { value: 'human-resources', label: 'Human Resources' },
  { value: 'finance-officer', label: 'Finance Officer' },
  { value: 'legal', label: 'Legal' },
  { value: 'compliance-officer', label: 'Compliance Officer' },
  { value: 'sales-representative', label: 'Sales Representative' },
  { value: 'data-scientist', label: 'Data Scientist' },
  { value: 'customer-service', label: 'Customer Service' },
];

// ===============================
// Component
// ===============================

const SURVEY_DISMISSED_KEY = 'pipeshub:userBackgroundSurveyDismissed';

export function UserBackgroundSurvey() {
  const brand = useBrand();
  const [isVisible, setIsVisible] = useState(() =>
    isUserBackgroundSurveyActive && !localStorage.getItem(SURVEY_DISMISSED_KEY)
  );
  const [selectedRole, setSelectedRole] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (!isVisible) return null;

  const handleRoleSelect = (role: string) => {
    setSelectedRole((prev) => (prev === role ? null : role));
  };

  const handleSave = async () => {
    if (!selectedRole) return;
    setSubmitting(true);

    try {
      await submitUserBackgroundSurvey(selectedRole);
      localStorage.setItem(SURVEY_DISMISSED_KEY, '1');
      setIsVisible(false);
    } catch {
      // Dismiss on error too — do not re-show on refresh
      localStorage.setItem(SURVEY_DISMISSED_KEY, '1');
      setIsVisible(false);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    // Not dismissable: it asks once and closes on the answer.
    <AppDialog
      open
      onOpenChange={() => {}}
      closeButton={false}
      title="What kind of work do you do?"
      description={`This will help us personalise your ${brand.productName} experience`}
      footer={
        <Button onClick={handleSave} disabled={!selectedRole} loading={submitting} loadingLabel="Saving…">
          Save
        </Button>
      }
    >
      <Grid columns="2" gap="2">
        {ROLE_OPTIONS.map((role) => (
          <Button
            key={role.value}
            intent="secondary"
            active={selectedRole === role.value}
            onClick={() => handleRoleSelect(role.value)}
            disabled={submitting}
            style={{ justifyContent: 'flex-start' }}
          >
            {role.label}
          </Button>
        ))}
      </Grid>
    </AppDialog>
  );
}
