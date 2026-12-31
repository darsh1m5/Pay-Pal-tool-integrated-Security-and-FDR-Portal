import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { Ban, CheckCircle2, Clock, XCircle } from 'lucide-react';
import { ApiError, api } from '@/lib/api';
import { inr } from '@/lib/format';
import { Button } from '@/components/ui/button';
import type { PaymentItem } from '@/lib/types';

type State =
  | { phase: 'working' }
  | { phase: 'done'; payment: PaymentItem }
  | { phase: 'error'; message: string; canRetry: boolean };

/**
 * PayPal sends the payer back here with `?token=<order id>` (plus `cancelled=1` from its cancel link).
 * The address proves nothing: the server asks PayPal what happened and this page shows its answer.
 */
export default function PaymentReturnPage() {
  const [params] = useSearchParams();
  const orderId = params.get('token');
  const cancelled = params.has('cancelled');
  const queryClient = useQueryClient();
  const [state, setState] = useState<State>({ phase: 'working' });
  const started = useRef(false);

  const confirm = useCallback(() => {
    if (!orderId) {
      setState({ phase: 'error', message: 'PayPal did not return an order reference.', canRetry: false });
      return;
    }
    setState({ phase: 'working' });
    api
      .post<PaymentItem>(`/payments/shortfall/${cancelled ? 'cancel' : 'capture'}`, { order_id: orderId })
      .then((payment) => setState({ phase: 'done', payment }))
      .catch((err) =>
        setState({
          phase: 'error',
          message: err instanceof ApiError ? err.detail : 'Could not reach the portal to confirm the payment.',
          // Only an unknown outcome is worth asking about again; a refusal will not change.
          canRetry: !(err instanceof ApiError) || err.status >= 500,
        }),
      )
      .finally(() => {
        queryClient.invalidateQueries({ queryKey: ['payments'] });
        queryClient.invalidateQueries({ queryKey: ['dashboard'] });
      });
  }, [orderId, cancelled, queryClient]);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    confirm();
  }, [confirm]);

  const payment = state.phase === 'done' ? state.payment : null;

  return (
    <div className="mx-auto mt-16 max-w-md rounded-lg border border-[var(--line)] bg-white p-6 text-center" aria-live="polite">
      {state.phase === 'working' && (
        <>
          <div className="mx-auto mb-3 h-6 w-6 animate-spin rounded-full border-2 border-[var(--primary)] border-t-transparent" />
          <p className="text-sm text-[var(--ink-2)]">Checking with PayPal…</p>
        </>
      )}
      {payment?.status === 'completed' && (
        <>
          <CheckCircle2 className="mx-auto mb-3 h-8 w-8 text-[var(--ok)]" />
          <h1 className="text-base font-semibold text-[var(--ink)]">Payment received</h1>
          <p className="mt-2 text-xs text-[var(--ink-3)]">
            {inr(payment.amount_inr)} recorded against {payment.institution_name}. PayPal capture{' '}
            <span className="font-mono">{payment.paypal_capture_id}</span>. This payment is now part of the audit trail.
          </p>
        </>
      )}
      {payment?.status === 'pending' && (
        <>
          <Clock className="mx-auto mb-3 h-8 w-8 text-[var(--info)]" />
          <h1 className="text-base font-semibold text-[var(--ink)]">PayPal is processing your payment</h1>
          <p className="mt-2 text-xs text-[var(--ink-3)]">
            {inr(payment.amount_inr)} is on hold at PayPal. Do not pay again: it counts as received once PayPal settles
            it.
          </p>
        </>
      )}
      {payment && payment.status !== 'completed' && payment.status !== 'pending' && (
        <>
          <Ban className="mx-auto mb-3 h-8 w-8 text-[var(--ink-3)]" />
          <h1 className="text-base font-semibold text-[var(--ink)]">
            {payment.status === 'refunded' ? 'Payment returned' : 'Payment cancelled'}
          </h1>
          <p className="mt-2 text-xs text-[var(--ink-3)]">
            {payment.status === 'refunded'
              ? 'PayPal returned this payment to you.'
              : 'You were not charged. You can start again whenever you are ready.'}
          </p>
        </>
      )}
      {state.phase === 'error' && (
        <>
          <XCircle className="mx-auto mb-3 h-8 w-8 text-[var(--risk)]" />
          <h1 className="text-base font-semibold text-[var(--ink)]">
            {state.canRetry ? 'Payment not confirmed yet' : 'Payment not completed'}
          </h1>
          <p className="mt-2 text-xs text-[var(--ink-3)]">{state.message}</p>
        </>
      )}
      {state.phase !== 'working' && (
        <div className="mt-5 flex justify-center gap-2">
          {state.phase === 'error' && state.canRetry && (
            <Button size="sm" onClick={confirm}>
              Check again
            </Button>
          )}
          <Button asChild size="sm" variant={state.phase === 'error' && state.canRetry ? 'outline' : 'default'}>
            <Link to="/">Back to home</Link>
          </Button>
          <Button asChild size="sm" variant="outline">
            <Link to="/payments">Payment history</Link>
          </Button>
        </div>
      )}
    </div>
  );
}
