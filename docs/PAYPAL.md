# PayPal in Amanat: assessment and design

## Where PayPal fits, and where it does not

| Concept | Who holds the truth | PayPal's part |
|---|---|---|
| **FDR** | The issuing bank. Amanat records it | None. PayPal does not issue, hold, verify, renew or release an FDR |
| **Security deposit** (the obligation) | The bureau's register in Amanat | None. Paying does not mark a deposit approved or create an FDR |
| **Payment** | PayPal. Amanat keeps a verified copy | Orders v2 for a shortfall, Payouts for a release refund |
| **Record of who did what** | Amanat's hash-chained audit log | Each payment step is one entry |

**Release refund caveat.** In real life, releasing an FDR lifts the lien and the *bank* pays the depositor.
The PayPal transfer demonstrates a settlement step in the sandbox. A bureau would use it only for money it
holds itself, never on top of the bank's own payment.

## Rules the code enforces

1. **PayPal is the only witness.** A redirect or a webhook is a hint to look. Status is read back from the API, and
   a capture counts only if amount, currency and reference match.
2. **One door for changes.** `transition()` in `backend/app/payments.py` is the only code that changes a payment's
   status. It is a compare-and-set, so of two simultaneous confirmations one wins, and it writes the audit entry.
3. **Unknown is not failed.** After a timeout the payment stays open and the same idempotency key is reused.
4. **The database backs it up.** Partial unique indexes allow one open order per institution and one live refund per
   deposit.

```mermaid
stateDiagram-v2
    [*] --> created: order or refund started
    created --> pending: accepted or on hold
    created --> completed: money confirmed
    created --> cancelled: payer cancelled, expired or replaced
    created --> failed: refused or mismatched
    pending --> completed
    pending --> failed
    pending --> refunded
    completed --> refunded: money went back
```

(A top-up can also move from `failed` or `cancelled` to `pending` or `completed` if PayPal later proves the money
arrived. A refund that failed or came back is retried as a new payment.)

| Problem | What happens |
|---|---|
| Pay clicked twice, or in two tabs | The open order is reused |
| Payer closes the tab after approving | The `CHECKOUT.ORDER.APPROVED` webhook completes the payment |
| Shortfall changes during checkout | The order is not captured, so nothing is charged |
| Card declined | The order stays open and the payer returns to PayPal |
| Capture reply lost | "Check again" reads the order; no second capture |
| Payout reply lost | "Send again" repeats the same `sender_batch_id` |
| Refund never claimed | Status becomes "Money returned" and it can be sent again |
| Forged, repeated or out-of-order webhook | Rejected, ignored, or harmless because status is re-read |

## Webhooks

`POST /api/payments/webhook` is verified with PayPal's `verify-webhook-signature` API, sending the event exactly as
received. If `PAYPAL_WEBHOOK_ID` is not set, every webhook is refused.

1. Expose the backend on a public HTTPS address (for example with a tunnel).
2. In the sandbox app, add a webhook for `https://<address>/api/payments/webhook` with these events: *Checkout order
   approved*, *Payment capture completed / pending / denied / refunded / reversed*, and all *Payment payouts-item*
   events.
3. Put its ID in `backend/.env` as `PAYPAL_WEBHOOK_ID` and restart.

PayPal's Webhooks Simulator will be rejected: its mock events cannot be verified through that API. Test with a real
sandbox payment. Without webhooks everything still works; use **Check status with PayPal**.

## PayPal's AI tools: considered, not built in

PayPal has an official [MCP server](https://developer.paypal.com/ai-tools/mcp-server) and
[Agent Toolkit](https://github.com/paypal/agent-toolkit). They let an AI assistant call PayPal APIs.

**Amanat does not use them at runtime.** Its AI Copilot has one firm rule: it writes text and cannot act. Giving a
language model tools that move money would break that, and the payments here need fixed, testable steps. The PayPal
integration is a conventional REST integration, and the Copilot is a separate feature that does not touch it.

The MCP server is useful to a **developer**, for instance to look up a sandbox order while debugging. To try it, add
this to an MCP client's configuration, outside this repository, and sign in with a sandbox account:

```json
{ "mcpServers": { "paypal-sandbox": {
  "command": "npx", "args": ["mcp-remote", "https://mcp.sandbox.paypal.com/http"] } } }
```

## Limits

- Automated tests use a fake PayPal. The payment and refund were also [run by hand in the real
  sandbox](../README.md#tested-in-the-paypal-sandbox); webhooks have not been.
- A capture that PayPal reports as *partially* refunded still counts as fully paid; review it by hand.
- Token cache and audit lock are per process, so run one backend process.
- Add rate limiting in front of the public webhook address before any real deployment.
