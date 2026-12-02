import { AUTH_API_BASE } from '@/lib/auth/auth-config';

const BASE = `${AUTH_API_BASE}/api/payroll`;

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
    const msg = extractError(data) || `API error ${res.status}`;
    throw new Error(msg);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

// ponytail: unwrap DRF paginated {count, results}; drop when payroll endpoints set pagination_class=None
function unwrapList<T>(data: T[] | { results?: T[] }): T[] {
  return Array.isArray(data) ? data : (data.results ?? []);
}

export type PayrollComponent = {
  id: number;
  name: string;
  code: string;
  category: 'EARNING_FIXED' | 'EARNING_VARIABLE' | 'DEDUCTION';
  calculation_type: 'FIXED_AMOUNT' | 'VARIABLE' | 'PERCENTAGE';
  default_amount: string | null;
  is_active: boolean;
  description: string;
  sort_order: number;
  is_reimbursement: boolean;
  /** PRD 4.2 "Kena Pajak?" — false = excluded from the PPh 21 TER base. */
  is_taxable: boolean;
};

export type SalaryStructure = {
  id: number;
  employee: number;
  employee_name: string;
  effective_from: string;
  effective_to: string | null;
  basic_salary: string;
  components: { code: string; name: string; amount: string }[];
  is_active: boolean;
  created_at: string;
};

export function listComponents(): Promise<PayrollComponent[]> {
  return request<PayrollComponent[]>('/components/').then(unwrapList);
}

export function createComponent(data: Record<string, unknown>): Promise<PayrollComponent> {
  return request<PayrollComponent>('/components/', { method: 'POST', body: JSON.stringify(data) });
}

export function updateComponent(id: number, data: Record<string, unknown>): Promise<PayrollComponent> {
  return request<PayrollComponent>(`/components/${id}/`, { method: 'PATCH', body: JSON.stringify(data) });
}

export function deleteComponent(id: number): Promise<void> {
  return request<void>(`/components/${id}/`, { method: 'DELETE' });
}

export async function listStructures(params?: Record<string, string>): Promise<SalaryStructure[]> {
  const structures: SalaryStructure[] = [];
  let query = params ? `?${new URLSearchParams(params)}` : '';
  do {
    const page = await request<SalaryStructure[] | { results: SalaryStructure[]; next: string | null }>(
      `/salary-structures/${query}`
    );
    if (Array.isArray(page)) return page;

    structures.push(...page.results);
    query = page.next ? new URL(page.next).search : '';
  } while (query);

  return structures;
}

export function createStructure(data: Record<string, unknown>): Promise<SalaryStructure> {
  return request<SalaryStructure>('/salary-structures/', { method: 'POST', body: JSON.stringify(data) });
}

export function historyStructures(employeeId: number): Promise<SalaryStructure[]> {
  return request<SalaryStructure[]>(`/salary-structures/${employeeId}/history/`).then(unwrapList);
}

export function activeStructure(): Promise<SalaryStructure | null> {
  return request<SalaryStructure | null>('/salary-structures/active/');
}

export function deactivateStructure(id: number, effectiveTo?: string): Promise<SalaryStructure> {
  return request<SalaryStructure>(`/salary-structures/${id}/deactivate/`, {
    method: 'POST',
    body: JSON.stringify(effectiveTo ? { effective_to: effectiveTo } : {}),
  });
}

export function deleteStructure(id: number): Promise<void> {
  return request<void>(`/salary-structures/${id}/`, { method: 'DELETE' });
}

// ---------- Payroll Processing (Tahap 2) ----------

export type PayrollPeriod = {
  id: number;
  period_month: number;
  period_year: number;
  period_start: string;
  period_end: string;
  status: string;
  status_display: string;
  /** IMPORT = payroll taken from HR's Excel (engine Hitung/Sync disabled). */
  source: 'ENGINE' | 'IMPORT';
  last_import: {
    file_name: string;
    row_count: number;
    skipped_freelance: number;
    imported_by: string | null;
    created_at: string;
  } | null;
  created_by: number | null;
  notes: string;
  payroll_count: number;
  created_at: string;
  updated_at: string;
};

export type PayrollItem = {
  id: number;
  payroll: number;
  payroll_component: number | null;
  component_name: string;
  component_code: string;
  category: 'EARNING_FIXED' | 'EARNING_VARIABLE' | 'DEDUCTION';
  amount: string;
  source: 'SYSTEM' | 'MANUAL';
  description: string;
  created_at: string;
};

export type Payroll = {
  id: number;
  period: number;
  employee: number;
  employee_name: string;
  basic_salary: string;
  total_fixed_earning: string;
  total_variable_earning: string;
  total_deduction: string;
  reimbursement_total: string;
  gross_salary: string;
  net_salary: string;
  /** Tahap 3a engine fields (PRD). */
  pro_rata_factor: string;
  unpaid_leave_days: number;
  ptkp_status_snapshot: string;
  ter_category_snapshot: string;
  /** True = PPh printed on slip but not taken from the actual transfer. */
  is_dtp: boolean;
  /** Amount Finance actually transfers (differs from net_salary when DTP). */
  transfer_amount: string;
  items: PayrollItem[];
  created_at: string;
  updated_at: string;
};

/** Payroll as exposed to the self-service payslip page (adds period info). */
export type MyPayroll = Payroll & {
  period_status: string;
  period_label: string;
};

// ---------- Tax config (Tahap 3a) ----------

export type TerBracket = {
  id: number;
  tax_config: number;
  ter_category: 'A' | 'B' | 'C';
  bruto_lower: string;
  bruto_upper: string | null;
  rate_pct: string;
};

export type AnnualTaxBracket = {
  id: number;
  tax_config: number;
  layer_order: number;
  pkp_lower: string;
  pkp_upper: string | null;
  rate_pct: string;
};

export type TaxConfig = {
  id: number;
  year: number;
  is_active: boolean;
  dtp_threshold: string;
  annual_layer_limits: string[] | null;
  ter_brackets: TerBracket[];
  annual_brackets: AnnualTaxBracket[];
  notes: string;
  created_at: string;
  updated_at: string;
};

export type EmployeeTaxProfile = {
  id: number;
  employee: number;
  employee_name: string;
  ptkp_status: string;
  tax_scheme: 'NORMAL' | 'GROSS_UP';
  updated_at: string;
};

export function listPeriods(): Promise<PayrollPeriod[]> {
  return request<PayrollPeriod[]>('/periods/').then(unwrapList);
}

export function createPeriod(data: Record<string, unknown>): Promise<PayrollPeriod> {
  return request<PayrollPeriod>('/periods/', { method: 'POST', body: JSON.stringify(data) });
}

export function deletePeriod(id: number): Promise<void> {
  return request<void>(`/periods/${id}/`, { method: 'DELETE' });
}

export function transitionPeriod(id: number, action: string): Promise<PayrollPeriod> {
  return request<PayrollPeriod>(`/periods/${id}/${action}/`, { method: 'POST' });
}

export function recalculatePeriod(id: number): Promise<PayrollPeriod> {
  return request<PayrollPeriod>(`/periods/${id}/recalculate/`, { method: 'POST' });
}

export function listPayrolls(periodId: number): Promise<Payroll[]> {
  return request<Payroll[]>(`/payrolls/?period=${periodId}`).then(unwrapList);
}

export type ReviewRow = {
  payroll_id: number;
  employee_id: number;
  employee_name: string;
  basic_salary: number;
  total_fixed_earning: number;
  total_variable_earning: number;
  reimbursement_total: number;
  gross_salary: number;
  pph21: number;
  total_deduction: number;
  net_salary: number;
  transfer_amount: number;
  is_dtp: boolean;
  items: PayrollItem[];
};

export type ReviewData = {
  period: PayrollPeriod;
  summary: {
    employee_count: number;
    total_gross: number;
    total_pph21: number;
    total_deduction: number;
    total_thp: number;
    total_transfer: number;
  };
  employees: ReviewRow[];
};

export type EligibilityData = {
  ready_count: number;
  not_ready_count: number;
  not_ready: { id: number; employee_id: string; full_name: string }[];
};

export function getPeriodReview(periodId: number): Promise<ReviewData> {
  return request<ReviewData>(`/periods/${periodId}/review/`);
}

export function getPeriodEligibility(periodId: number): Promise<EligibilityData> {
  return request<EligibilityData>(`/periods/${periodId}/eligibility/`);
}

export function addManualItem(payrollId: number, componentCode: string, amount: string, description?: string): Promise<Payroll> {
  return request<Payroll>(`/payrolls/${payrollId}/manual_item/`, {
    method: 'POST',
    body: JSON.stringify({ component_code: componentCode, amount, description }),
  });
}

export function removeManualItem(payrollId: number, componentCode: string): Promise<Payroll> {
  return request<Payroll>(`/payrolls/${payrollId}/remove_manual_item/`, {
    method: 'POST',
    body: JSON.stringify({ component_code: componentCode }),
  });
}

// ---------- Tax config API (Tahap 3a) ----------

export function listTaxConfigs(): Promise<TaxConfig[]> {
  return request<TaxConfig[]>('/tax-config/').then(unwrapList);
}

export function createTaxConfig(data: Record<string, unknown>): Promise<TaxConfig> {
  return request<TaxConfig>('/tax-config/', { method: 'POST', body: JSON.stringify(data) });
}

export function updateTaxConfig(id: number, data: Record<string, unknown>): Promise<TaxConfig> {
  return request<TaxConfig>(`/tax-config/${id}/`, { method: 'PATCH', body: JSON.stringify(data) });
}

export function replaceTaxBrackets(
  configId: number,
  brackets: { ter_category: string; bruto_lower: string; bruto_upper: string | null; rate_pct: string }[],
): Promise<TaxConfig> {
  return request<TaxConfig>(`/tax-config/${configId}/brackets/`, {
    method: 'POST',
    body: JSON.stringify({ brackets }),
  });
}

export function replaceAnnualBrackets(
  configId: number,
  brackets: { layer_order: number; pkp_lower: string; pkp_upper: string | null; rate_pct: string }[],
): Promise<TaxConfig> {
  return request<TaxConfig>(`/tax-config/${configId}/annual_brackets/`, {
    method: 'POST',
    body: JSON.stringify({ brackets }),
  });
}

export function listTaxProfiles(): Promise<EmployeeTaxProfile[]> {
  return request<EmployeeTaxProfile[]>('/tax-profiles/').then(unwrapList);
}

export function upsertTaxProfile(
  employeeId: number,
  data: { ptkp_status: string; tax_scheme?: string },
): Promise<EmployeeTaxProfile> {
  return request<EmployeeTaxProfile>('/tax-profiles/', {
    method: 'POST',
    body: JSON.stringify({ employee: employeeId, ...data }),
  });
}

export function resetTaxProfile(profileId: number): Promise<void> {
  return request<void>(`/tax-profiles/${profileId}/reset/`, { method: 'DELETE' });
}

// ---------- Tahap 3c: payslip PDF + recap XLSX (blob downloads) ----------

async function downloadFile(path: string, fallbackName: string): Promise<void> {
  const res = await fetch(`${BASE}${path}`, { credentials: 'include' });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(extractError(data) || `API error ${res.status}`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = res.headers.get('Content-Disposition')?.match(/filename="?([^";]+)"?/)?.[1] ?? fallbackName;
  a.click();
  URL.revokeObjectURL(url);
}

export function downloadPayslip(payrollId: number, employeeName: string): Promise<void> {
  return downloadFile(`/payrolls/${payrollId}/payslip/`, `slip-gaji-${employeeName}.pdf`);
}

export function downloadRecap(periodId: number, label: string): Promise<void> {
  return downloadFile(`/periods/${periodId}/recap/`, `rekap-payroll-${label}.xlsx`);
}

// ---------- Employee self-service payslip ----------

export function listMyPayslips(): Promise<MyPayroll[]> {
  return request<MyPayroll[]>('/payrolls/my-payslips/');
}

// ---------- Excel import (HR's payroll spreadsheet) ----------

export type ImportEmployee = {
  id: number;
  employee_id: string;
  full_name: string;
  position_name: string | null;
  employment_status: string;
};

export type ImportLine = { label: string; code: string; category: PayrollItem['category']; amount: string };

export type ImportRow = {
  row: number;
  excel_name: string;
  position: string;
  match: {
    /** auto = exact name, mapped = remembered/chosen pairing, needs_mapping/ambiguous = HR must pick. */
    status: 'auto' | 'mapped' | 'needs_mapping' | 'ambiguous';
    employee: ImportEmployee | null;
    suggestions: ImportEmployee[];
  };
  earnings: ImportLine[];
  deductions: ImportLine[];
  bruto: string;
  bruto_excel: string | null;
  pph21: string;
  kasbon: string;
  thp: string;
  thp_excel: string | null;
  is_dtp: boolean;
  transfer: string;
  errors: string[];
  warnings: string[];
};

export type ImportPreview = {
  period: { id: number; month: number; year: number; status: string };
  dtp_threshold: string;
  warnings: string[];
  rows: ImportRow[];
  freelance_skipped: { count: number; total_fee: string; rows: { row: number; excel_name: string; fee_gross: string }[] };
  summary: {
    inhouse_rows: number;
    ready: number;
    needs_mapping: number;
    with_errors: number;
    with_warnings: number;
    total_bruto: string;
    total_pph21: string;
    total_kasbon: string;
    total_transfer: string;
    can_import: boolean;
  };
};

function importForm(file: File, mappings: Record<string, number>): FormData {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('mappings', JSON.stringify(mappings));
  return fd;
}

/** Read the Excel and show what would be imported (saves nothing). */
export function previewPayrollImport(periodId: number, file: File, mappings: Record<string, number> = {}): Promise<ImportPreview> {
  return request<ImportPreview>(`/periods/${periodId}/import/preview/`, { method: 'POST', body: importForm(file, mappings) });
}

/** Replace the period's payroll with the Excel rows (refused while rows are unpaired/invalid). */
export function importPayrollExcel(
  periodId: number,
  file: File,
  mappings: Record<string, number> = {}
): Promise<{ period: PayrollPeriod; summary: ImportPreview['summary']; file_saved: boolean }> {
  return request(`/periods/${periodId}/import/`, { method: 'POST', body: importForm(file, mappings) });
}
