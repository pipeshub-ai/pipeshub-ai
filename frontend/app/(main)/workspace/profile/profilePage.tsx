"use client";

import { ProfileSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text, Heading } from '@radix-ui/themes';
import { ConfirmationDialog, SettingsSaveBar } from '../components';
import {
  ChangePasswordDialog,
  ChangeEmailDialog,
  GeneralSection,
  RolesPermissionsSection,
  PasswordSecuritySection,
  DemoDataSection,
  ChatPanelSection,
  PersonalInstructionsSection,
} from "./components";
import { ProfileExtraSections } from "@/config";
import { useProfilePage } from "./hooks/use-profile-page";
import { USER_ROLES } from "../constants";
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';

// ========================================
// Main Page
// ========================================

export default function ProfilePage() {
  const { t } = useTranslation();
  const {
    avatarInputRef,
    userId,
    changePasswordOpen,
    hasPassword,
    passwordStatusFailed,
    retryPasswordStatus,
    settingPassword,
    setPasswordDialogOpen,
    setSetPasswordDialogOpen,
    handleSetPasswordClick,
    handleSetPasswordConfirm,
    setChangePasswordOpen,
    changeEmailOpen,
    setChangeEmailOpen,
    email,
    emailLoading,
    avatarUrl,
    avatarUploading,
    avatarInitial,
    role,
    form,
    errors,
    discardDialogOpen,
    isLoading,
    setField,
    setErrors,
    setDiscardDialogOpen,
    isFormDirty,
    handleSave,
    handlePasswordChangeSuccess,
    handleEmailVerificationSent,
    handleDiscard,
    handleDiscardConfirm,
    handleAvatarChange,
    handleAvatarDelete,
  } = useProfilePage();

  if (isLoading) {
    return (
      <ProfileSkeleton />
    );
  }

  return (
    <Box style={{ height: "100%", overflowY: "auto", position: "relative" }}>
      {/* Hidden avatar file input */}
      <input
        ref={avatarInputRef}
        type="file"
        accept="image/*"
        style={{ display: "none" }}
        onChange={handleAvatarChange}
      />

      {/* Page content */}
      <SettingsPageContainer>
        {/* ── Page header ── */}
        <Box style={{ marginBottom: 'var(--space-6)' }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('workspace.profile.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--gray-11)', marginTop: 'var(--space-1)', display: 'block' }}>
            {t('workspace.profile.subtitle')}
          </Text>
        </Box>

        {/* ── General section ── */}
        <Box style={{ marginBottom: 'var(--space-5)' }}>
          <GeneralSection
            avatarUrl={avatarUrl}
            avatarInitial={avatarInitial}
            avatarUploading={avatarUploading}
            onEditAvatarClick={() => avatarInputRef.current?.click()}
            onDeleteAvatarClick={handleAvatarDelete}
            fullName={form.fullName}
            fullNameError={errors.fullName}
            onFullNameChange={(value) => {
              setField("fullName", value);
              if (errors.fullName) setErrors({});
            }}
            designation={form.designation}
            onDesignationChange={(value) => setField("designation", value)}
            email={email}
            emailLoading={emailLoading}
            onEditEmailClick={() => setChangeEmailOpen(true)}
          />
        </Box>

        {/* ── Roles & Permissions section ── */}
        <Box style={{ marginBottom: 'var(--space-5)' }}>
          <RolesPermissionsSection role={role} />
        </Box>

        {/* ── Chat section: how the context panel starts ── */}
        <ChatPanelSection />

        {/* ── How the person wants the assistant to answer them ── */}
        <PersonalInstructionsSection userId={userId} />

        {/* ── Demo data section (only while the Acme Corp demo exists) ── */}
        <DemoDataSection isAdmin={role === USER_ROLES.ADMIN} />

        <ProfileExtraSections />

        {/* ── Password & Security section ── */}
        {/* Extra bottom padding so save bar doesn't overlap last section */}
        <Box style={{ marginBottom: 80 }}>
          <PasswordSecuritySection
            onChangePasswordClick={() => setChangePasswordOpen(true)}
            hasPassword={hasPassword}
            statusFailed={passwordStatusFailed}
            onRetryStatus={retryPasswordStatus}
            onSetPasswordClick={handleSetPasswordClick}
          />
        </Box>
      </SettingsPageContainer>

      {/* ── Change Password Dialog ── */}
      <ChangePasswordDialog
        open={changePasswordOpen}
        onOpenChange={setChangePasswordOpen}
        onSuccess={handlePasswordChangeSuccess}
      />

      {/* ── Set Password Confirmation Dialog ── */}
      <ConfirmationDialog
        open={setPasswordDialogOpen}
        onOpenChange={setSetPasswordDialogOpen}
        title={t('workspace.profile.passwordSecurity.setPasswordDialogTitle')}
        message={t('workspace.profile.passwordSecurity.setPasswordDialogMessage')}
        confirmLabel={t('workspace.profile.passwordSecurity.setPasswordDialogConfirm')}
        confirmVariant="primary"
        isLoading={settingPassword}
        onConfirm={handleSetPasswordConfirm}
      />

      {/* ── Change Email Dialog ── */}
      <ChangeEmailDialog
        open={changeEmailOpen}
        onOpenChange={setChangeEmailOpen}
        userId={userId}
        onSuccess={handleEmailVerificationSent}
      />

      {/* ── Discard Confirmation Dialog ── */}
      <ConfirmationDialog
        open={discardDialogOpen}
        onOpenChange={setDiscardDialogOpen}
        title={t('workspace.profile.discardTitle')}
        message={t('workspace.profile.discardMessage')}
        confirmLabel={t('workspace.profile.discardConfirm')}
        cancelLabel={t('workspace.profile.discardCancel')}
        confirmVariant="danger"
        onConfirm={handleDiscardConfirm}
      />

      {/* ── Settings Save Bar (visible when form has unsaved changes) ── */}
      <SettingsSaveBar
        visible={isFormDirty}
        onDiscard={handleDiscard}
        onSave={handleSave}
      />
    </Box>
  );
}
