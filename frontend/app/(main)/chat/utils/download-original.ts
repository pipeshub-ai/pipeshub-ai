import { KnowledgeBaseApi } from '@/knowledge-base/api';
import { toastApiFailure } from '@/lib/api/error-toast';
import { i18n } from '@/lib/i18n';

/**
 * The preview's Download for a record. The preview can hold a converted copy (a presentation or .doc as a PDF, a scan
 * with a text layer), so the file is asked for again as it is stored, as the file's card does.
 */
export async function downloadOriginal(recordId: string, name: string, version?: number): Promise<void> {
  try {
    await KnowledgeBaseApi.streamDownloadRecord(recordId, name, { version, suppressErrorToast: true });
  } catch (error) {
    toastApiFailure(error, i18n.t('artifacts.downloadFailed'));
  }
}
