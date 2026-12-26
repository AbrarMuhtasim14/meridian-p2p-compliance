const configuredBaseUrl = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();

export const API_BASE_URL =
  configuredBaseUrl !== undefined && configuredBaseUrl !== ""
    ? configuredBaseUrl.replace(/\/+$/, "")
    : typeof window !== "undefined" &&
        !["localhost", "127.0.0.1"].includes(window.location.hostname)
      ? ""
      : "http://127.0.0.1:8000";

export interface ComplianceFinding {
  id: number;
  finding_type: string;
  severity: "info" | "warning" | "high" | "critical" | string;
  amount_impact_cents: number;
  clause_citation: string;
  explanation: string;
}

export interface LineMatchDetail {
  sku: string;
  description: string;
  invoiced_qty: number;
  po_qty: number;
  received_qty: number;
  invoiced_unit_cents: number;
  po_unit_cents: number;
  invoiced_total_cents: number;
  expected_total_cents: number;
  variance_cents: number;
  issue: string;
}

export interface AuditLogEntry {
  id: number;
  correlation_id: string;
  flow_id: string;
  invoice_id: number | null;
  actor: string;
  action: string;
  payload_sha256: string;
  details_json: Record<string, unknown>;
  created_at: string;
}

export interface InvoiceSummary {
  id: number;
  flow_id: string;
  vendor_code: string;
  po_number: string;
  invoice_number: string;
  invoice_date: string | null;
  due_date: string | null;
  subtotal_cents: number;
  tax_cents: number;
  total_cents: number;
  leakage_cents: number;
  policy_decision: string;
  status: string;
  reviewer_note: string | null;
  created_at: string;
  updated_at: string;
}

export interface InvoiceDetail extends InvoiceSummary {
  pdf_path: string;
  pdf_sha256: string;
  extracted_json: Record<string, unknown>;
  match_summary_json: {
    matched?: boolean;
    contract_number?: string;
    leakage_cents?: number;
    prohibited_surcharge_cents?: number;
    missed_rebate_cents?: number;
    potential_early_pay_savings_cents?: number;
    applicable_tier_rebate_bps?: number;
    ytd_spend_before_cents?: number;
    ytd_spend_after_cents?: number;
    line_matches?: LineMatchDetail[];
    audit_report?: {
      recommended_outcome?: string;
      risk_score?: number;
      executive_summary?: string;
      cited_contract_clauses?: string[];
      controller_action_options?: string[];
    };
    policy_evaluation?: {
      outcome?: string;
      reasons?: string[];
      hard_block?: boolean;
      requires_human_approval?: boolean;
    };
    uncertain_fields?: string[];
    quality_warnings?: string[];
    controller_corrected_fields?: string[];
    llm_usage?: {
      mode?: string;
      extraction_mode?: string;
      source_kind?: string;
      total_tokens?: number;
      extraction?: {
        prompt_tokens?: number;
        completion_tokens?: number;
        total_tokens?: number;
        image_tokens?: number;
      };
    };
  };
  findings: ComplianceFinding[];
  audit_logs: AuditLogEntry[];
}

export interface PendingApprovalItem {
  flow_id: string;
  method_name: string;
  invoice_id: number | null;
  invoice_number: string;
  vendor_code: string;
  po_number: string;
  total_cents: number;
  leakage_cents: number;
  status: string;
  prompt_message: string;
  emit_options: string[];
  findings: ComplianceFinding[];
  executive_summary: string;
  created_at: string;
}

export interface VendorContractItem {
  id: number;
  vendor_code: string;
  name: string;
  tax_id: string;
  status: string;
  payment_terms: string;
  ytd_spend_cents: number;
  contracts: Array<{
    id: number;
    contract_number: string;
    effective_from: string;
    effective_to: string;
    early_pay_discount_bps: number;
    early_pay_days: number;
    discount_tiers_json: Array<Record<string, unknown>>;
    surcharge_rules_json: Record<string, unknown>;
  }>;
}

export interface SampleInvoiceMeta {
  filename: string;
  title: string;
  scenario: string;
}

async function handleJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = (await res.json()) as { detail?: string };
      if (body?.detail) detail = body.detail;
    } catch {
      // ignore json parse failure on error body
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export function formatCents(cents: number | null | undefined): string {
  const safe = Number.isFinite(Number(cents)) ? Number(cents) : 0;
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
  }).format(safe / 100);
}

export async function listInvoices(): Promise<InvoiceSummary[]> {
  const res = await fetch(`${API_BASE_URL}/api/invoices`, { cache: "no-store" });
  return handleJson<InvoiceSummary[]>(res);
}

export async function getInvoice(invoiceId: number): Promise<InvoiceDetail> {
  const res = await fetch(`${API_BASE_URL}/api/invoices/${invoiceId}`, {
    cache: "no-store",
  });
  return handleJson<InvoiceDetail>(res);
}

export async function listSampleInvoices(): Promise<SampleInvoiceMeta[]> {
  const res = await fetch(`${API_BASE_URL}/api/samples`, { cache: "no-store" });
  return handleJson<SampleInvoiceMeta[]>(res);
}

export async function uploadInvoicePdf(file: File): Promise<InvoiceDetail> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${API_BASE_URL}/api/invoices/upload`, {
    method: "POST",
    body: form,
  });
  return handleJson<InvoiceDetail>(res);
}

export async function runSampleInvoice(filename: string): Promise<InvoiceDetail> {
  const res = await fetch(
    `${API_BASE_URL}/api/invoices/sample/${encodeURIComponent(filename)}`,
    { method: "POST" }
  );
  return handleJson<InvoiceDetail>(res);
}

export async function listPendingApprovals(): Promise<PendingApprovalItem[]> {
  const res = await fetch(`${API_BASE_URL}/api/approvals/pending`, {
    cache: "no-store",
  });
  return handleJson<PendingApprovalItem[]>(res);
}

export async function decideApproval(
  flowId: string,
  decision: "approved" | "disputed" | "rejected",
  reviewerNote: string
): Promise<InvoiceDetail> {
  const res = await fetch(
    `${API_BASE_URL}/api/approvals/${encodeURIComponent(flowId)}/decide`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision, reviewer_note: reviewerNote }),
    }
  );
  return handleJson<InvoiceDetail>(res);
}

export async function listVendors(): Promise<VendorContractItem[]> {
  const res = await fetch(`${API_BASE_URL}/api/vendors`, { cache: "no-store" });
  return handleJson<VendorContractItem[]>(res);
}

export async function listAuditLogs(): Promise<AuditLogEntry[]> {
  const res = await fetch(`${API_BASE_URL}/api/audit-logs`, {
    cache: "no-store",
  });
  return handleJson<AuditLogEntry[]>(res);
}

export function getInvoicePdfUrl(invoiceId: number): string {
  return `${API_BASE_URL}/api/invoices/${invoiceId}/pdf`;
}

export interface ExtractionCorrectionPayload {
  vendor_code?: string;
  vendor_name?: string;
  po_number?: string;
  invoice_number?: string;
  invoice_date?: string;
  due_date?: string;
  notes?: string;
  confirm_legibility?: boolean;
}

export async function correctInvoiceExtraction(
  invoiceId: number,
  payload: ExtractionCorrectionPayload
): Promise<InvoiceDetail> {
  const res = await fetch(`${API_BASE_URL}/api/invoices/${invoiceId}/correct`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return handleJson<InvoiceDetail>(res);
}
