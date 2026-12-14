'use client';

export interface SkillFileUploadProps {
  /** The skill's name; while it is being created, the name typed so far (it may be empty). */
  skillName: string;
  /** Paths of the skill's current files, so an upload that would replace one can ask first. While the skill is
   * being created, the files staged in the form. */
  existingPaths: string[];
  disabled?: boolean;
  /** Called once a file was added, so the panel reloads the skill's file list. */
  onUploaded: () => Promise<void>;
  /**
   * When set, the skill does not exist yet (the "New skill" form): hand the picked or dropped files to the form,
   * which stages them and sends them with Create, instead of uploading them. The form checks their size, count
   * and path, and asks before one replaces a staged file: the component itself asks nothing then (not even for a
   * path in `existingPaths`), and hands every file it accepts to `onStage`, so the author is asked once.
   */
  onStage?: (files: File[]) => void;
}

/** Adding a file to a skill from an upload. Skill files are written as text here, so there is nothing to show. */
export function SkillFileUpload(_props: SkillFileUploadProps) {
  return null;
}
