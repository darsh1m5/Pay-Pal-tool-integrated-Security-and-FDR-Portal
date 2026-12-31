import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Banknote } from 'lucide-react';
import { toast } from 'sonner';
import { ApiError, api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { formatDateTime, inr } from '@/lib/format';
import { Button } from '@/components/ui/button';
import { PaymentStatusPill, SandboxBadge, money } from '@/components/payments/shared';
import type { PaymentDetail, PaymentItem, PaypalConfig } from '@/lib/types';

interface Props {
  fdrId: number;
  fdrNumber: string;
  status: string;
}

/**
 * Release refund through PayPal Payouts (sandbox). Visible on released deposits; only the
 * Competent Authority can send it, and a deposit can be refunded once. PayPal settles payouts after
 * accepting them, so a sent refund is "Pending" until its status is read back.
 */
export function PaypalRefundCard({ fdrId, fdrNumber, status }: Props) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [email, setEmail] = useState('');

  const { data: config } = useQuery<PaypalConfig>({
    queryKey: ['payments', 'config'],
    queryFn: () => api.get<PaypalConfig>('/payments/config'),
  });
  const { data: payments } = useQuery<PaymentItem[]>({
    queryKey: ['payments', 'fdr', fdrId],
    queryFn: () => api.get<PaymentItem[]>(`/payments?fdr_id=${fdrId}`),
  });

  const refund = useMutation({
    mutationFn: (receiver: string) =>
      api.post<PaymentItem>(`/payments/refund/${fdrId}`, { receiver_email: receiver }),
    onSuccess: () => {
      toast.success('PayPal accepted the refund (sandbox)');
      queryClient.invalidateQueries({ queryKey: ['payments'] });
      queryClient.invalidateQueries({ queryKey: ['fdrs'] });
      queryClient.invalidateQueries({ queryKey: ['audit'] });
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : 'Refund failed');
      queryClient.invalidateQueries({ queryKey: ['payments'] });
    },
  });

  const refresh = useMutation({
    mutationFn: (id: number) => api.post<PaymentDetail>(`/payments/${id}/refresh`),
    onSuccess: (payment) => {
      toast.success(`PayPal status: ${payment.provider_status}`);
      queryClient.invalidateQueries({ queryKey: ['payments'] });
    },
    onError: (err) => toast.error(err instanceof ApiError ? err.detail : 'Could not reach PayPal'),
  });

  const refunds = (payments ?? []).filter((p) => p.kind === 'release_refund');
  const sent = refunds.find((p) => p.status === 'completed' || p.status === 'pending');
  const unconfirmed = refunds.find((p) => p.status === 'created');
  const lastClosed = refunds.find((p) => p.status === 'failed' || p.status === 'refunded');
  if (status !== 'released' && refunds.length === 0) return null;

  const canSend = user?.role === 'approver' && status === 'released' && !sent;
  const emailOk = /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.trim());

  return (
    <div className="rounded-[6px] border border-[var(--line)] bg-[var(--surface-2)] p-4 space-y-3" data-testid="paypal-refund-card">
      <div className="flex items-center justify-between pb-2 border-b border-[var(--line)]">
        <div className="flex items-center gap-2">
          <Banknote className="h-4 w-4 text-[var(--ink-2)]" />
          <h3 className="text-xs font-semibold text-[var(--ink)]">Refund via PayPal</h3>
        </div>
        <SandboxBadge />
      </div>

      {sent ? (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1 text-xs">
            <div className="flex items-center gap-2 font-medium text-[var(--ink)]">
              {inr(sent.amount_inr)} ({money(sent.amount_charged, sent.currency)})
              <PaymentStatusPill status={sent.status} />
            </div>
            <div className="text-[11px] text-[var(--ink-3)]">
              To {sent.receiver_email} · payout <span className="font-mono">{sent.paypal_payout_batch_id}</span> ·
              PayPal says {sent.provider_status} · {formatDateTime(sent.updated_at)}
            </div>
          </div>
          {sent.status === 'pending' && user?.role === 'approver' && (
            <Button size="sm" variant="outline" disabled={refresh.isPending} onClick={() => refresh.mutate(sent.id)}>
              {refresh.isPending ? 'Checking…' : 'Check status'}
            </Button>
          )}
        </div>
      ) : canSend && unconfirmed ? (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <p className="text-[11px] text-[var(--warn)]">
            PayPal has not confirmed the refund to {unconfirmed.receiver_email}. Sending it again repeats the same
            request, so it cannot be paid twice.
          </p>
          <Button
            size="sm"
            disabled={!config?.enabled || refund.isPending}
            onClick={() => refund.mutate(unconfirmed.receiver_email ?? '')}
          >
            {refund.isPending ? 'Sending…' : 'Send again'}
          </Button>
        </div>
      ) : canSend ? (
        <div className="space-y-2">
          <p className="text-[11px] text-[var(--ink-3)]">
            The release for FDR {fdrNumber} is sanctioned. The FDR itself stays with the issuing bank; this sends a
            sandbox transfer of the value on the register to the institution&apos;s PayPal account. No real money
            moves.
          </p>
          <div className="flex flex-col gap-2 sm:flex-row">
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="Institution's PayPal sandbox email"
              className="h-8 flex-1 rounded-[6px] border border-[var(--line)] bg-white px-2 text-xs"
              aria-label="PayPal receiver email"
            />
            <Button
              size="sm"
              disabled={!config?.enabled || !emailOk || refund.isPending}
              onClick={() => refund.mutate(email.trim())}
              title={config?.enabled ? undefined : 'PayPal is not configured on the server'}
            >
              {refund.isPending ? 'Sending…' : 'Send refund'}
            </Button>
          </div>
        </div>
      ) : (
        <p className="text-[11px] text-[var(--ink-3)]">
          {user?.role === 'approver'
            ? 'No refund has been sent for this deposit.'
            : 'The Competent Authority sends the refund once a release is sanctioned.'}
        </p>
      )}

      {lastClosed && !sent && !unconfirmed && (
        <p className="text-[11px] text-[var(--risk)]">
          {lastClosed.status === 'failed'
            ? `Last attempt failed: ${lastClosed.failure_reason}`
            : 'The last refund came back unclaimed. It can be sent again.'}
        </p>
      )}
    </div>
  );
}
