import { useQuery } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { cn } from '@/lib/utils';
import type { PaymentKind, PaymentStatus, PaypalConfig } from '@/lib/types';

export const money = (value: number, currency: string) =>
  new Intl.NumberFormat('en-US', { style: 'currency', currency }).format(value);

export const KIND_LABELS: Record<PaymentKind, string> = {
  shortfall_topup: 'Shortfall payment',
  release_refund: 'Release refund',
};

export const PAYMENT_STATUS: Record<PaymentStatus, { label: string; style: string }> = {
  created: { label: 'Not confirmed', style: 'bg-[#EEF1F5] text-[#475467]' },
  pending: { label: 'Pending', style: 'bg-[#E8F1FB] text-[#0B5CAD]' },
  completed: { label: 'Completed', style: 'bg-[var(--ok-bg)] text-[var(--ok)]' },
  failed: { label: 'Failed', style: 'bg-[var(--risk-bg)] text-[var(--risk)]' },
  cancelled: { label: 'Cancelled', style: 'bg-[#EEF1F5] text-[#475467]' },
  refunded: { label: 'Money returned', style: 'bg-[var(--violet-bg)] text-[var(--violet)]' },
};

/** Same shape as StatusPill, for payments: a payment's status is never a deposit's status. */
export function PaymentStatusPill({ status }: { status: PaymentStatus }) {
  const { label, style } = PAYMENT_STATUS[status];
  return (
    <span
      className={cn(
        'inline-flex h-[22px] shrink-0 select-none items-center gap-1.5 whitespace-nowrap rounded-full px-2 text-[11.5px] font-medium leading-none',
        style
      )}
    >
      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-current" aria-hidden="true" />
      {label}
    </span>
  );
}

/** Says which PayPal environment the *server* uses; the browser cannot choose it. */
export function SandboxBadge() {
  const { data: config } = useQuery<PaypalConfig>({
    queryKey: ['payments', 'config'],
    queryFn: () => api.get<PaypalConfig>('/payments/config'),
  });
  return (
    <span className="shrink-0 whitespace-nowrap rounded-full bg-[var(--info-bg)] px-2 py-0.5 text-[10px] font-medium text-[var(--info)]">
      PayPal {config?.environment ?? 'sandbox'} · test money
    </span>
  );
}
