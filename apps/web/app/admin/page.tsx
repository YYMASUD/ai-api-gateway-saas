"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

import { PageHeader } from "@/components/page-header";
import { Button } from "@/components/ui/button";
import {
  type AdminAuditLogEntry,
  type AdminOverview,
  type AdminUserDetail,
  type AdminUserKey,
  type AdminUserSummary,
  type ApiClient,
  ApiError,
  createApiClient,
  isSessionInvalidError,
} from "@/lib/api-client";
import { getAccessToken } from "@/lib/auth-token";

const PAGE_SIZE = 10;

const microcreditsToUsd = (value: number) => (value / 1_000_000).toFixed(2);

const formatDate = (value: string | null) =>
  value ? new Date(value).toLocaleString() : "—";

export default function AdminPage() {
  const [client, setClient] = useState<ApiClient | null>(null);
  const [authError, setAuthError] = useState<string | null>(null);
  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [users, setUsers] = useState<AdminUserSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"" | "active" | "suspended">("");
  const [selected, setSelected] = useState<AdminUserDetail | null>(null);
  const [keys, setKeys] = useState<AdminUserKey[]>([]);
  const [audit, setAudit] = useState<AdminAuditLogEntry[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    const token = getAccessToken();
    if (!token) {
      setAuthError("Sign in with an administrator account to open this page.");
      return;
    }
    setClient(createApiClient({ token }));
  }, []);

  const refresh = useCallback(
    async (activeClient: ApiClient, nextOffset = offset) => {
      setBusy(true);
      setMessage(null);
      try {
        const [overviewBody, userPage, auditLog] = await Promise.all([
          activeClient.getAdminOverview(),
          activeClient.listAdminUsers({
            query: query || undefined,
            status: statusFilter || undefined,
            limit: PAGE_SIZE,
            offset: nextOffset,
          }),
          activeClient.listAdminAuditLogs({ limit: 20 }),
        ]);
        setOverview(overviewBody);
        setUsers(userPage.items);
        setTotal(userPage.total);
        setAudit(auditLog);
      } catch (cause) {
        if (isSessionInvalidError(cause)) {
          setAuthError("Your session expired. Sign in again as an administrator.");
        } else if (cause instanceof ApiError && cause.status === 403) {
          setAuthError("This account does not have administrator access.");
        } else {
          setMessage(cause instanceof Error ? cause.message : "Request failed.");
        }
      } finally {
        setBusy(false);
      }
    },
    [offset, query, statusFilter],
  );

  useEffect(() => {
    if (client) void refresh(client, offset);
  }, [client, offset, refresh]);

  const selectUser = async (userId: string) => {
    if (!client) return;
    setBusy(true);
    try {
      const [detail, userKeys] = await Promise.all([
        client.getAdminUser(userId),
        client.listAdminUserKeys(userId),
      ]);
      setSelected(detail);
      setKeys(userKeys);
    } catch (cause) {
      setMessage(cause instanceof Error ? cause.message : "Could not load user.");
    } finally {
      setBusy(false);
    }
  };

  const runAction = async (action: () => Promise<void>) => {
    setBusy(true);
    setMessage(null);
    try {
      await action();
      if (client) await refresh(client, offset);
    } catch (cause) {
      setMessage(cause instanceof Error ? cause.message : "Action failed.");
    } finally {
      setBusy(false);
    }
  };

  const toggleStatus = () => {
    if (!client || !selected) return;
    const nextStatus = selected.status === "active" ? "suspended" : "active";
    void runAction(async () => {
      const updated = await client.updateAdminUserStatus(selected.id, nextStatus);
      setSelected(updated);
      setMessage(`User is now ${nextStatus}.`);
    });
  };

  const updateSpendCap = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!client || !selected) return;
    const raw = new FormData(event.currentTarget).get("cap");
    const cap = Number(raw);
    if (!Number.isFinite(cap) || cap < 0) {
      setMessage("Enter a spend cap in credits (0 disables the cap).");
      return;
    }
    event.currentTarget.reset();
    void runAction(async () => {
      const updated = await client.setAdminSpendCap(selected.id, Math.round(cap));
      setSelected(updated);
      setMessage("Spend cap updated.");
    });
  };

  const adjustCredits = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!client || !selected) return;
    const form = new FormData(event.currentTarget);
    const amount = Math.round(Number(form.get("amount")));
    const reason = String(form.get("reason") ?? "").trim();
    if (!Number.isFinite(amount) || amount === 0 || !reason) {
      setMessage("Enter a non-zero amount and a reason.");
      return;
    }
    event.currentTarget.reset();
    void runAction(async () => {
      await client.adjustAdminUserCredits(selected.id, {
        amount_microcredits: amount,
        reason,
        idempotency_key: crypto.randomUUID(),
      });
      setSelected(await client.getAdminUser(selected.id));
      setMessage("Credits adjusted and written to the audit log.");
    });
  };

  const revokeKey = (keyId: string) => {
    if (!client || !selected) return;
    void runAction(async () => {
      await client.revokeAdminUserKey(selected.id, keyId);
      setKeys(await client.listAdminUserKeys(selected.id));
      setMessage("API key revoked.");
    });
  };

  const resetBreaker = () => {
    if (!client) return;
    void runAction(async () => {
      await client.resetAdminCircuitBreaker();
      setMessage("Spend circuit breaker reset for the current UTC day.");
    });
  };

  const pageCount = useMemo(() => Math.max(1, Math.ceil(total / PAGE_SIZE)), [total]);
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1;

  return (
    <>
      <PageHeader
        title="Admin"
        description="Tenant, spend and abuse controls for the gateway."
        action={
          <Button size="sm" variant="outline" onClick={resetBreaker} disabled={!client || busy}>
            Reset spend breaker
          </Button>
        }
      />

      {authError ? (
        <p className="mt-6 rounded-lg border border-destructive/40 bg-destructive/5 p-4 text-sm">
          {authError}
        </p>
      ) : null}

      {message ? (
        <p aria-live="polite" className="mt-4 text-sm text-muted-foreground">
          {message}
        </p>
      ) : null}

      {overview ? (
        <dl className="mt-6 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {[
            { label: "Users", value: overview.users_total },
            { label: "Suspended", value: overview.users_suspended },
            {
              label: "Wallet balance (USD)",
              value: `$${microcreditsToUsd(overview.total_balance_microcredits)}`,
            },
            {
              label: "Spent today (USD)",
              value: `$${microcreditsToUsd(overview.spent_today_microcredits)}`,
            },
          ].map((item) => (
            <div key={item.label} className="rounded-lg border border-border bg-card p-5">
              <dt className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                {item.label}
              </dt>
              <dd className="mt-2 text-2xl font-semibold tabular-nums">{item.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      {overview ? (
        <p className="mt-3 text-xs text-muted-foreground">
          Spend breaker: ${microcreditsToUsd(overview.circuit_breaker.spent_microcredits)} of $
          {microcreditsToUsd(overview.circuit_breaker.cap_microcredits)} cap ·{" "}
          {overview.circuit_breaker.tripped ? "tripped" : "closed"}
        </p>
      ) : null}

      <section className="mt-8 grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <div className="rounded-lg border border-border bg-card">
          <form
            className="flex flex-wrap items-center gap-2 border-b border-border p-3"
            onSubmit={(event) => {
              event.preventDefault();
              setOffset(0);
              if (client) void refresh(client, 0);
            }}
          >
            <input
              aria-label="Search users"
              className="min-w-0 flex-1 rounded-md border border-border bg-background px-3 py-2 text-sm"
              placeholder="Search email or name"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
            <select
              aria-label="Filter by status"
              className="rounded-md border border-border bg-background px-2 py-2 text-sm"
              value={statusFilter}
              onChange={(event) => {
                setStatusFilter(event.target.value as "" | "active" | "suspended");
                setOffset(0);
              }}
            >
              <option value="">All</option>
              <option value="active">Active</option>
              <option value="suspended">Suspended</option>
            </select>
            <Button size="sm" type="submit" disabled={!client || busy}>
              Search
            </Button>
          </form>
          <ul className="divide-y divide-border">
            {users.map((user) => (
              <li key={user.id}>
                <button
                  className={`flex w-full flex-col gap-1 p-3 text-left hover:bg-muted ${
                    selected?.id === user.id ? "bg-muted" : ""
                  }`}
                  onClick={() => void selectUser(user.id)}
                  type="button"
                >
                  <span className="flex items-center justify-between gap-2 text-sm font-medium">
                    <span className="truncate">{user.email}</span>
                    <span
                      className={
                        user.status === "active"
                          ? "text-xs text-emerald-600"
                          : "text-xs text-amber-600"
                      }
                    >
                      {user.status}
                    </span>
                  </span>
                  <span className="text-xs text-muted-foreground">
                    ${microcreditsToUsd(user.balance_microcredits)} balance ·{" "}
                    {user.role}
                  </span>
                </button>
              </li>
            ))}
            {!users.length ? (
              <li className="p-4 text-sm text-muted-foreground">No users match.</li>
            ) : null}
          </ul>
          <div className="flex items-center justify-between border-t border-border p-3 text-xs text-muted-foreground">
            <span>
              Page {currentPage} of {pageCount}
            </span>
            <span className="flex gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={offset === 0 || busy}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                Previous
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={offset + PAGE_SIZE >= total || busy}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                Next
              </Button>
            </span>
          </div>
        </div>

        <div className="flex flex-col gap-4">
          {selected ? (
            <div className="rounded-lg border border-border bg-card p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="text-lg font-semibold">{selected.email}</h2>
                  <p className="text-xs text-muted-foreground">
                    {selected.role} · joined {formatDate(selected.created_at)} · last login{" "}
                    {formatDate(selected.last_login_at)}
                  </p>
                </div>
                <Button size="sm" variant="outline" onClick={toggleStatus} disabled={busy}>
                  {selected.status === "active" ? "Suspend" : "Reactivate"}
                </Button>
              </div>

              <dl className="mt-4 grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
                <div>
                  <dt className="text-xs text-muted-foreground">Balance</dt>
                  <dd className="tabular-nums">${microcreditsToUsd(selected.balance_microcredits)}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Reserved</dt>
                  <dd className="tabular-nums">${microcreditsToUsd(selected.reserved_microcredits)}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Active keys</dt>
                  <dd className="tabular-nums">{selected.active_key_count}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">7d spend</dt>
                  <dd className="tabular-nums">
                    ${microcreditsToUsd(selected.usage_last_7_days.cost_microcredits)}
                  </dd>
                </div>
              </dl>

              <div className="mt-4 grid gap-4 sm:grid-cols-2">
                <form className="flex flex-col gap-2" onSubmit={updateSpendCap}>
                  <label className="text-xs font-medium" htmlFor="cap">
                    Monthly spend cap (credits, 0 = off)
                  </label>
                  <input
                    id="cap"
                    name="cap"
                    type="number"
                    min="0"
                    step="1"
                    defaultValue={selected.spend_cap_monthly_microcredits ?? 0}
                    className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  />
                  <Button size="sm" type="submit" disabled={busy}>
                    Save cap
                  </Button>
                </form>
                <form className="flex flex-col gap-2" onSubmit={adjustCredits}>
                  <label className="text-xs font-medium" htmlFor="amount">
                    Credit adjustment (signed)
                  </label>
                  <input
                    id="amount"
                    name="amount"
                    type="number"
                    step="1"
                    required
                    className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  />
                  <input
                    name="reason"
                    required
                    maxLength={500}
                    placeholder="Reason (audited)"
                    className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  />
                  <Button size="sm" type="submit" disabled={busy}>
                    Apply adjustment
                  </Button>
                </form>
              </div>

              <div className="mt-5">
                <h3 className="text-sm font-semibold">API keys</h3>
                <ul className="mt-2 divide-y divide-border text-sm">
                  {keys.map((key) => (
                    <li key={key.id} className="flex items-center justify-between gap-3 py-2">
                      <span className="min-w-0">
                        <span className="block truncate font-medium">{key.name}</span>
                        <span className="text-xs text-muted-foreground">
                          {key.prefix}… · {key.revoked_at ? "revoked" : "active"}
                        </span>
                      </span>
                      {!key.revoked_at ? (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => revokeKey(key.id)}
                        >
                          Revoke
                        </Button>
                      ) : null}
                    </li>
                  ))}
                  {!keys.length ? (
                    <li className="py-2 text-muted-foreground">No keys.</li>
                  ) : null}
                </ul>
              </div>
            </div>
          ) : (
            <div className="rounded-lg border border-border bg-card p-6 text-sm text-muted-foreground">
              Select a user to manage their status, spend cap, credits and keys.
            </div>
          )}

          <div className="rounded-lg border border-border bg-card p-4">
            <h2 className="text-sm font-semibold">Recent admin actions</h2>
            <ul className="mt-2 divide-y divide-border text-sm">
              {audit.map((entry) => (
                <li key={entry.id} className="flex items-center justify-between gap-3 py-2">
                  <span className="min-w-0">
                    <span className="block truncate font-medium">{entry.action}</span>
                    <span className="text-xs text-muted-foreground">
                      {entry.target_type ?? "—"} {entry.target_id ?? ""} {entry.ip ?? ""}
                    </span>
                  </span>
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {formatDate(entry.created_at)}
                  </span>
                </li>
              ))}
              {!audit.length ? (
                <li className="py-2 text-muted-foreground">No admin actions yet.</li>
              ) : null}
            </ul>
          </div>
        </div>
      </section>
    </>
  );
}
