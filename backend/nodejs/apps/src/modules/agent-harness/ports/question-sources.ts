import type { AdmitRunCommand } from '../domain/admission';

/**
 * The sources the asker of an agent brings with a question: those they name in it and its attached files. The
 * conversation module says which, as it stores the question's scope.
 */
export type QuestionSources = (
  input: AdmitRunCommand['input'],
) => readonly string[];
