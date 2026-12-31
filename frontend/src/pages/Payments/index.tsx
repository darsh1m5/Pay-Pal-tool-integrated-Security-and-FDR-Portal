import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { ApiError, api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { formatDateTime, inr } from '@/lib/format';
import type { PaymentDetail, PaymentItem, PaymentStatus, PaypalConfig } from '@/lib/types';
import { isInstitution } from '@/pages/Approvals/roleAccess';
import { KIND_LABELS, PAYMENT_STATUS, PaymentStatusPill, SandboxBadge, money } from '@/components/payments/shared';
import { DataTable, type Column } from '@/components/shared/DataTable';
import { EmptyState } from '@/components/shared/EmptyState';
import { ErrorState } from '@/components/shared/ErrorState';
import { FilterBar } from '@/components/shared/FilterBar';
import { Money } from '@/components/shared/Money';
import { PageHeader } from '@/components/shared/PageHeader';
import { Button } from '@/components/ui/button';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { Skeleton } from '@/components/ui/skeleton';

const columns: Column<PaymentItem>[] = [
  { key: 'created_at', header: 'Started', cell: (p) => formatDateTime(p.created_at) },
  { key: 'kind', header: 'Type', cell: (p) => <span className="font-medium">{KIND_LABELS[p.kind]}</span> },
  { key: 'institution', header: 'Institution', cell: (p) => p.institution_name },
  {
    key: 'fdr',
    header: 'FDR',
    cell: (p) => <span className="font-mono text-[13px]">{p.fdr_number ?? '—'}</span>,
  },
  { key: 'amount', header: 'Amount', align: 'right', cell: (p) => <Money amount={p.amount_inr} /> },
  { key: 'charged', header: 'In PayPal', align: 'right', cell: (p) => money(p.amount_charged, p.currency) },
  { key: 'status', header: 'Status', cell: (p) => <PaymentStatusPill status={p.status} /> },
];

function Row({ label, value, mono }: { label: string; value: React.ReactNode; mono?: boolean }) {
  if (value == null || value === '') return null;
  return (
    <div className="flex justify-between gap-4 py-1.5 text-xs">
      <dt className="shrink-0 text-[var(--ink-3)]">{label}</dt>
      <dd className={`min-w-0 break-all text-right text-[var(--ink)] ${mono ? 'font-mono' : ''}`}>{value}</dd>
    </div>
  );
}

function PaymentPanel({ id }: { id: number }) {
  const queryClient = useQueryClient();
  const key = ['payments', 'detail', id];
  const { data: p, error, refetch } = useQuery<PaymentDetail>({
    queryKey: key,
    queryFn: () => api.get<PaymentDetail>(`/payments/${id}`),
  });
  const refresh = useMutation({
    mutationFn: () => api.post<PaymentDetail>(`/payments/${id}/refresh`),
    onSuccess: (fresh) => {
      toast.success(
        fresh.status === p?.status ? 'Checked with PayPal: no change' : `Now ${PAYMENT_STATUS[fresh.status].label.toLowerCase()}`
      );
      queryClient.invalidateQueries({ queryKey: ['payments'] });
      queryClient.invalidateQueries({ queryKey: ['audit'] });
    },
    onError: (err) => toast.error(err instanceof ApiError ? err.detail : 'Could not reach PayPal'),
  });

  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!p) return <Skeleton className="mt-4 h-64 w-full" />;

  return (
    <div className="space-y-4 pt-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="font-mono text-xl font-semibold text-[var(--ink)]">{inr(p.amount_inr)}</div>
          <div className="text-[11px] text-[var(--ink-3)]">
            {money(p.amount_charged, p.currency)} at {p.fx_rate} INR per {p.currency} (demo rate)
          </div>
        </div>
        <PaymentStatusPill status={p.status} />
      </div>

      {p.failure_reason && (
        <p className="rounded-[6px] bg-[var(--risk-bg)] px-3 py-2 text-xs text-[var(--risk)]">{p.failure_reason}</p>
      )}

      <dl className="divide-y divide-[var(--line)] border-y border-[var(--line)]">
        <Row label="Institution" value={p.institution_name} />
        <Row
          label="FDR"
          mono
          value={
            p.fdr_id && (
              <Link to={`/deposits/${p.fdr_id}`} className="text-[var(--primary)] hover:underline">
                {p.fdr_number}
              </Link>
            )
          }
        />
        <Row label="PayPal status" value={p.provider_status} mono />
        <Row label="Paid by" value={p.payer_email} />
        <Row label="Sent to" value={p.receiver_email} />
        <Row label="Amanat reference" value={p.reference} mono />
        <Row label="PayPal order" value={p.paypal_order_id} mono />
        <Row label="PayPal capture" value={p.paypal_capture_id} mono />
        <Row label="PayPal payout" value={p.paypal_payout_batch_id} mono />
        <Row label="Started by" value={p.created_by} />
      </dl>

      {p.can_refresh && (
        <Button size="sm" variant="outline" disabled={refresh.isPending} onClick={() => refresh.mutate()}>
          {refresh.isPending ? 'Checking…' : 'Check status with PayPal'}
        </Button>
      )}

      <div>
        <h3 className="text-xs font-semibold text-[var(--ink)]">History</h3>
        <ol className="mt-2 space-y-2.5 border-l border-[var(--line)] pl-3">
          {p.events.map((event, i) => (
            <li key={i} className="text-xs">
              <div className="font-medium text-[var(--ink)]">{event.label}</div>
              <div className="text-[11px] text-[var(--ink-3)]">
                {formatDateTime(event.at)} · {event.actor ?? 'PayPal notification'}
              </div>
            </li>
          ))}
        </ol>
        <p className="mt-3 text-[11px] text-[var(--ink-3)]">Each step is an entry in the tamper-evident audit log.</p>
      </div>
    </div>
  );
}

export default function PaymentsPage() {
  const { user } = useAuth();
  const own = isInstitution(user?.role);
  const [status, setStatus] = useState<PaymentStatus | 'all'>('all');
  const [search, setSearch] = useState('');
  const [openId, setOpenId] = useState<number | null>(null);

  const payments = useQuery<PaymentItem[]>({
    queryKey: ['payments', 'list', 'all'],
    queryFn: () => api.get<PaymentItem[]>('/payments'),
  });
  const { data: config } = useQuery<PaypalConfig>({
    queryKey: ['payments', 'config'],
    queryFn: () => api.get<PaypalConfig>('/payments/config'),
  });

  const needle = search.trim().toLowerCase();
  const items = (payments.data ?? []).filter(
    (p) =>
      (status === 'all' || p.status === status) &&
      (!needle ||
        [p.institution_name, p.fdr_number, p.reference, p.paypal_order_id, p.paypal_capture_id, p.paypal_payout_batch_id]
          .join(' ')
          .toLowerCase()
          .includes(needle))
  );
  const filtered = status !== 'all' || needle.length > 0;

  return (
    <div className="flex min-w-0 flex-col gap-4">
      <PageHeader
        title="Payments"
        description={
          own
            ? 'Your PayPal payments and refunds. FDRs stay in the Register: a payment never changes one.'
            : 'PayPal payments and refunds. FDRs stay in the Register: a payment never changes one.'
        }
        actions={<SandboxBadge />}
      />
      {config && !config.enabled && (
        <p className="rounded-[6px] border border-[var(--line)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-2)]">
          PayPal is not configured on this server, so new payments are switched off. Past payments are still listed.
        </p>
      )}
      <FilterBar
        searchValue={search}
        onSearchChange={setSearch}
        searchPlaceholder="Search institution, FDR or PayPal ID"
        hasActiveFilters={filtered}
        onReset={() => {
          setSearch('');
          setStatus('all');
        }}
        context={payments.data ? `${items.length} ${items.length === 1 ? 'payment' : 'payments'}` : undefined}
      >
        <Select value={status} onValueChange={(value) => setStatus(value as PaymentStatus | 'all')}>
          <SelectTrigger className="h-8 w-40 text-xs" aria-label="Payment status">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All statuses</SelectItem>
            {Object.entries(PAYMENT_STATUS).map(([value, { label }]) => (
              <SelectItem key={value} value={value}>
                {label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </FilterBar>
      {payments.isError ? (
        <ErrorState error={payments.error} onRetry={() => payments.refetch()} />
      ) : !payments.isLoading && items.length === 0 ? (
        <EmptyState message={filtered ? 'No payments match these filters.' : 'No PayPal payments have been made yet.'} />
      ) : (
        <DataTable
          columns={own ? columns.filter((c) => c.key !== 'institution') : columns}
          data={items}
          isLoading={payments.isLoading}
          onRowClick={(p) => setOpenId(p.id)}
        />
      )}
      <Sheet open={openId !== null} onOpenChange={(open) => !open && setOpenId(null)}>
        <SheetContent className="w-full overflow-y-auto sm:max-w-md">
          <SheetHeader>
            <SheetTitle>Payment details</SheetTitle>
            <SheetDescription>PayPal sandbox: no real money moves.</SheetDescription>
          </SheetHeader>
          {openId !== null && <PaymentPanel id={openId} />}
        </SheetContent>
      </Sheet>
    </div>
  );
}
