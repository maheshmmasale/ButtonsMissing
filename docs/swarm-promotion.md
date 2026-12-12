# Promotion and rollback checklist

**Hold autonomous promotion.** The observer is separate from the recorder. Changing its mode alone does not turn it into a writer.

| Check | Result on December 12 |
|---|---|
| At least 10 shadow decisions and valid audit | 72 decisions, 82 rows verified |
| No unhandled truncations or refusals | 10 of 10 model calls ended normally |
| Cache read | 10,904 tokens |
| Internal access | Anonymous /swarm returned 401 and authorized access returned 200 |
| Kill switch | Local test passed. Isolated Azure stop and resume test pending |
| One revision and one writer | Recheck immediately before switching. Confirm only one active writer lock and current telemetry |
| In-flight work | Reconcile rejected build receipt 4362 with the operator. Do not replay |
| Approval | Named operator sign-off on #77 outstanding |

1. Capture the active immutable image digest, mode, revision, configuration references and audit cursor for both applications. Keep all keys out of the evidence. Check team spending and remaining credit.
2. Require a clean queue, an isolated Azure stop test, an approved rollback window and signed checklist. Verify the writer rejects missing or expired approvals. Keep the observer read-only.
3. Only after separate live authorization, configure the central worker with the reviewed model configuration, team credentials and SWARM_MODE=live. Keep one replica and verify writer ownership. Confirm it sees the correct ledger, budgets and approval state before admitting work.
4. On unexpected dispatch, stale telemetry, lost lease or budget disagreement, stop the affected writer with authenticated POST /swarm/stop. Confirm dispatch_stopped and no additional submissions. Stopping the observer does not stop the central writer.
5. Restore the previously captured central revision and mode (off at review time). Keep swarm-shadow in shadow mode. Recheck the lease, ledger continuity and receipts before a named operator resumes. Never retry an order with unknown outcome.
