import { isSameLocalDay } from '@/lib/utils/local-day';
import { appLocale } from '@/lib/utils/app-locale';

export function formatMessageTime(isoString: string): string {
  const date = new Date(isoString);
  if (isNaN(date.getTime())) return '';
  const isToday = isSameLocalDay(date, Date.now());
  const timeStr = date.toLocaleTimeString(appLocale(), {
    hour: 'numeric',
    minute: '2-digit',
  });
  if (isToday) return timeStr;
  return date.toLocaleDateString(appLocale(), {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}
