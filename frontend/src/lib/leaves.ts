import { AUTH_API_BASE } from '@/lib/auth/auth-config';

const BASE = `${AUTH_API_BASE}/api/leaves`;

function getCookie(name: string): string | null {
  if (typeof document === 'undefined') return null;
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

function extractError(data: unknown): string | null {
  if (!data || typeof data !== 'object') return null;
  const d = data as Record<string, unknown>;
  if (typeof d.detail === 'string') return d.detail;
  for (const key of Object.keys(d)) {
    const v = d[key];
    if (typeof v === 'string') return v;
    if (Array.isArray(v)) {
      const first = v.find((x) => typeof x === 'string');
      if (first) return first;
    }
  }
  return null;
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
    throw new Error(extractError(data) || `API error ${res.status}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export type LeaveType = {
  id: number;
  name: string;
  code: string;
  kind: string;
  is_active: boolean;
  default_quota: number;
  requires_attachment: boolean;
  max_days_per_request: number | null;
  min_tenure_months: number | null;
  max_days_without_attachment: number;
  carry_forward_max: number;
  deducts_from: number | null;
  /** Half Day selectable; only for types deducting Cuti Tahunan (which itself always allows it). */
  allow_half_day: boolean;
  is_paid: boolean;
  description: string;
  /** Submit at least N days before the first leave day (0 = no minimum). */
  min_notice_days: number;
};

export type LeaveBalance = {
  id: number;
  employee: number;
  employee_name: string;
  leave_type: number;
  leave_type_name: string;
  year: number;
  allocated_days: number;
  /** Sum of HR quota adjustments (base quota is never edited). */
  adjustment_days: number;
  used_days: number;
  remaining_days: number;
};

/** Own remaining quota "per hari ini" (GET /balances/me/). */
export type MyBalance = {
  leave_type: number;
  leave_type_name: string;
  leave_type_code: string;
  year: number;
  as_of: string;
  allocated_days: number;
  adjustment_days: number;
  used_days: number;
  remaining_days: number;
  pending_days: number;
};

export type LeaveQuotaAdjustment = {
  id: number;
  employee: number;
  employee_name: string;
  leave_type: number;
  leave_type_name: string;
  year: number;
  amount: number;
  reason: string;
  created_by_name: string | null;
  created_at: string;
};

export type LeaveDayPortion = 'FULL' | 'HALF';
/** Which half a Half Day covers; '' for Full Day and older Half Day requests. */
export type LeaveHalfSession = 'MORNING' | 'AFTERNOON' | '';

export const HALF_SESSION_LABEL: Record<Exclude<LeaveHalfSession, ''>, string> = {
  MORNING: 'Pagi-siang',
  AFTERNOON: 'Siang-sore'
};

/** Indonesian decimal label for leave days: 2.5 -> "2,5", 3 -> "3". */
export function formatDays(value: number | null | undefined): string {
  const n = Number(value ?? 0);
  return Number.isInteger(n) ? String(n) : String(n).replace('.', ',');
}

export type LeaveRequest = {
  id: number;
  employee: number;
  employee_name: string;
  employee_manager_name: string | null;
  leave_type: number;
  leave_type_name: string;
  leave_type_kind: string;
  start_date: string;
  end_date: string;
  /** Actual leave days (explicit picks, or expanded start..end for legacy rows). */
  leave_dates: string[];
  /** Per-day portion: Full Day = 1, Half Day = 0,5. */
  leave_days: { date: string; portion: LeaveDayPortion; session?: LeaveHalfSession }[];
  /** e.g. "01 Sep, 02 Sep (½), 05 Sep 2026". */
  leave_dates_display: string;
  total_days: number;
  reason: string;
  attachment_name: string;
  attachment_url: string | null;
  status: string;
  submitted_at: string;
  approved_at: string | null;
  rejected_at: string | null;
  approver: number | null;
  approver_name: string;
  rejection_reason: string;
  created_at: string;
  updated_at: string;
  /** Viewer may approve/reject this PENDING request (direct Reporting To or HR). */
  can_decide?: boolean;
};

export type LeaveNotification = {
  id: number;
  leave_request: number;
  message: string;
  is_read: boolean;
  created_at: string;
};

export function listLeaveTypes(): Promise<LeaveType[]> {
  return request<LeaveType[]>('/types/');
}

/** "Who's Off Today" widget: approved izin/cuti covering today (company-wide). */
export type OffTodayCategory = 'ANNUAL' | 'SICK' | 'OTHER';

export type OffTodayItem = {
  id: number;
  employee_id: number;
  employee_name: string;
  department_name: string | null;
  photo_url: string | null;
  leave_type_name: string;
  category: OffTodayCategory;
  start_date: string;
  end_date: string;
  /** Actual leave days (ISO); start..end may skip days. */
  leave_dates?: string[];
  half_day: boolean;
  half_session?: LeaveHalfSession;
};

/** Optional dashboard filters: department / position id. */
export type OffTodayFilter = { department?: number | null; position?: number | null };

export function getWhosOffToday(filter: OffTodayFilter = {}): Promise<{ date: string; results: OffTodayItem[] }> {
  const q = new URLSearchParams();
  if (filter.department) q.set('department', String(filter.department));
  if (filter.position) q.set('position', String(filter.position));
  const qs = q.toString() ? `?${q}` : '';
  return request<{ date: string; results: OffTodayItem[] }>(`/whos-off-today/${qs}`, { cache: 'no-store' });
}

export function updateLeaveType(
  id: number,
  data: Partial<Pick<LeaveType, 'min_notice_days' | 'is_active' | 'deducts_from' | 'allow_half_day'>>
): Promise<LeaveType> {
  return request<LeaveType>(`/types/${id}/`, { method: 'PATCH', body: JSON.stringify(data) });
}

export type NewLeaveType = Pick<
  LeaveType,
  'name' | 'kind' | 'default_quota' | 'min_notice_days' | 'requires_attachment' | 'is_paid' | 'description' | 'deducts_from' | 'allow_half_day'
>;

/** Code is generated by the backend from the name. */
export function createLeaveType(data: NewLeaveType): Promise<LeaveType> {
  return request<LeaveType>('/types/', { method: 'POST', body: JSON.stringify(data) });
}

/**
 * Delete a category. Unused custom categories are removed (returns null);
 * used or built-in ones are deactivated instead (returns the updated type).
 */
export async function deleteLeaveType(id: number): Promise<{ deactivated: LeaveType | null; detail?: string }> {
  const res = await request<{ deactivated: boolean; detail: string; leave_type: LeaveType } | undefined>(`/types/${id}/`, {
    method: 'DELETE'
  });
  return res?.deactivated ? { deactivated: res.leave_type, detail: res.detail } : { deactivated: null };
}

// ponytail: unwrap DRF paginated {count, results}; drop when all leave endpoints set pagination_class=None
function unwrapList<T>(data: T[] | { results?: T[] }): T[] {
  return Array.isArray(data) ? data : (data.results ?? []);
}

export function listBalances(params?: Record<string, string>): Promise<LeaveBalance[]> {
  const qs = params ? `?${new URLSearchParams(params)}` : '';
  return request<LeaveBalance[]>(`/balances/${qs}`).then(unwrapList);
}

export function getMyBalances(): Promise<MyBalance[]> {
  return request<MyBalance[]>('/balances/me/', { cache: 'no-store' });
}

export type EmployeeQuotaPage = {
  count: number;
  page: number;
  page_size: number;
  total_pages: number;
  results: { employee: number; employee_name: string; rows: MyBalance[] }[];
};

/** HR: every ACTIVE employee's quota for a year, 10 employees per page. */
export function getAllBalanceSummary(year: number, page = 1, search = ''): Promise<EmployeeQuotaPage> {
  const qs = new URLSearchParams({ year: String(year), page: String(page) });
  if (search) qs.set('search', search);
  return request<EmployeeQuotaPage>(`/balances/summary/?${qs}`, { cache: 'no-store' });
}

/** HR: an employee's quota for a year, computed by the quota engine (no history needed). */
export function getBalanceSummary(employeeId: number, year: number): Promise<MyBalance[]> {
  const qs = new URLSearchParams({ employee: String(employeeId), year: String(year) });
  return request<MyBalance[]>(`/balances/summary/?${qs}`, { cache: 'no-store' });
}

export function listQuotaAdjustments(params?: Record<string, string>): Promise<LeaveQuotaAdjustment[]> {
  const qs = params ? `?${new URLSearchParams(params)}` : '';
  return request<LeaveQuotaAdjustment[] | { results?: LeaveQuotaAdjustment[] }>(`/adjustments/${qs}`).then(unwrapList);
}

export function createQuotaAdjustment(data: {
  employee: number;
  leave_type: number;
  year: number;
  amount: number;
  reason: string;
}): Promise<LeaveQuotaAdjustment> {
  return request<LeaveQuotaAdjustment>('/adjustments/', { method: 'POST', body: JSON.stringify(data) });
}

export function listLeaveRequests(params?: Record<string, string>): Promise<LeaveRequest[]> {
  const qs = params ? `?${new URLSearchParams(params)}` : '';
  return request<LeaveRequest[]>(`/requests/${qs}`).then(unwrapList);
}

export function createLeaveRequest(data: Record<string, unknown>): Promise<LeaveRequest> {
  return request<LeaveRequest>('/requests/', { method: 'POST', body: JSON.stringify(data) });
}

export function approveLeave(id: number): Promise<LeaveRequest> {
  return request<LeaveRequest>(`/requests/${id}/approve/`, { method: 'POST' });
}

export function rejectLeave(id: number, rejection_reason: string): Promise<LeaveRequest> {
  return request<LeaveRequest>(`/requests/${id}/reject/`, {
    method: 'POST',
    body: JSON.stringify({ rejection_reason }),
  });
}

export function cancelLeave(id: number): Promise<LeaveRequest> {
  return request<LeaveRequest>(`/requests/${id}/cancel/`, { method: 'POST' });
}

export function hardDeleteLeave(id: number): Promise<void> {
  return request<void>(`/requests/${id}/hard-delete/`, { method: 'DELETE' });
}

export function uploadLeaveAttachment(id: number, file: File): Promise<LeaveRequest> {
  const fd = new FormData();
  fd.append('file', file);
  return request<LeaveRequest>(`/requests/${id}/attachment/`, { method: 'POST', body: fd });
}

export function listLeaveNotifications(): Promise<LeaveNotification[]> {
  return request<LeaveNotification[]>('/requests/notifications/');
}
