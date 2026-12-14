import { AUTH_API_BASE } from '@/lib/auth/auth-config';

const BASE = `${AUTH_API_BASE}/api/announcements`;

function getCookie(name: string): string | null {
  if (typeof document === 'undefined') return null;
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  const csrf = getCookie('csrftoken');
  const method = (init.method ?? 'GET').toUpperCase();
  if (csrf && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) headers.set('X-CSRFToken', csrf);
  const res = await fetch(`${BASE}${path}`, { ...init, headers, credentials: 'include' });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const msg =
      typeof data.detail === 'string'
        ? data.detail
        : typeof data.file === 'string'
          ? data.file
          : Array.isArray(data.recipients)
            ? String(data.recipients[0])
            : JSON.stringify(data);
    throw new Error(msg || `API error ${res.status}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export type Announcement = {
  id: number;
  title: string;
  body: string;
  created_by: number | null;
  created_by_name: string | null;
  created_at: string;
  updated_at: string;
  status: 'ACTIVE' | 'INACTIVE';
  use_end_date: boolean;
  end_date: string | null;
  category: AnnouncementCategory;
  is_pinned: boolean;
  /** Read by the current user. */
  is_read: boolean;
  attachments: AnnouncementAttachment[];
  audience: AnnouncementAudience;
  /** User IDs; only returned to HR/admin. */
  recipients?: number[];
  recipient_details?: AnnouncementRecipientOption[];
};

/** ALL: semua karyawan. SELECTED: hanya `recipients`. */
export type AnnouncementAudience = 'ALL' | 'SELECTED';

/** Picker option; `id` is the User ID that is stored. */
export type AnnouncementRecipientOption = {
  id: number;
  employee_id: number | null;
  name: string;
  position: string;
  label: string;
};

export function searchAnnouncementRecipients(search: string): Promise<AnnouncementRecipientOption[]> {
  const qs = search ? `?search=${encodeURIComponent(search)}` : '';
  return request<AnnouncementRecipientOption[]>(`/recipient-options/${qs}`);
}

export type AnnouncementAttachment = {
  id: number;
  file_name: string;
  content_type: string;
  size: number;
  created_at: string;
  /** API path, e.g. /api/announcements/3/attachments/7/ */
  url: string;
};

/** Same limits as the backend (announcements/views.py). */
export const ANNOUNCEMENT_MAX_ATTACHMENTS = 5;
export const ANNOUNCEMENT_MAX_ATTACHMENT_MB = 10;
export const ANNOUNCEMENT_ATTACHMENT_ACCEPT =
  '.pdf,.jpg,.jpeg,.png,.webp,.doc,.docx,.xls,.xlsx,.ppt,.pptx';

/** Absolute URL that streams the file (session cookie, permission checked server-side). */
export function attachmentHref(a: AnnouncementAttachment): string {
  return `${AUTH_API_BASE}${a.url}`;
}

/** "2,4 MB" / "830 KB". */
export function formatFileSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1).replace('.', ',')} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function uploadAnnouncementAttachment(id: number, file: File): Promise<AnnouncementAttachment> {
  const fd = new FormData();
  fd.append('file', file);
  return request<AnnouncementAttachment>(`/${id}/attachments/`, { method: 'POST', body: fd });
}

export function deleteAnnouncementAttachment(id: number, attachmentId: number): Promise<void> {
  return request<void>(`/${id}/attachments/${attachmentId}/`, { method: 'DELETE' });
}

export type AnnouncementCategory = 'GENERAL' | 'POLICY' | 'EVENT';

export const ANNOUNCEMENT_CATEGORY_LABEL: Record<AnnouncementCategory, string> = {
  GENERAL: 'Umum',
  POLICY: 'Kebijakan',
  EVENT: 'Acara'
};

export function listAnnouncements(): Promise<Announcement[]> {
  return request<{ results: Announcement[] }>('/').then((d) => d.results ?? []);
}

export function createAnnouncement(input: {
  title: string;
  body: string;
  status?: 'ACTIVE' | 'INACTIVE';
  use_end_date?: boolean;
  end_date?: string | null;
  category?: AnnouncementCategory;
  is_pinned?: boolean;
  audience?: AnnouncementAudience;
  recipients?: number[];
}): Promise<Announcement> {
  return request<Announcement>('/', { method: 'POST', body: JSON.stringify(input) });
}

export function updateAnnouncement(
  id: number,
  input: {
    title?: string;
    body?: string;
    status?: 'ACTIVE' | 'INACTIVE';
    use_end_date?: boolean;
    end_date?: string | null;
    category?: AnnouncementCategory;
    is_pinned?: boolean;
    audience?: AnnouncementAudience;
    recipients?: number[];
  }
): Promise<Announcement> {
  return request<Announcement>(`/${id}/`, { method: 'PATCH', body: JSON.stringify(input) });
}

export function deleteAnnouncement(id: number): Promise<void> {
  return request<void>(`/${id}/`, { method: 'DELETE' });
}

export function markAnnouncementRead(id: number): Promise<void> {
  return request<void>(`/${id}/read/`, { method: 'POST' });
}

export function markAllAnnouncementsRead(): Promise<{ marked: number }> {
  return request<{ marked: number }>('/mark-all-read/', { method: 'POST' });
}
