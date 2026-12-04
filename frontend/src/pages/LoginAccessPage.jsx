import { useEffect } from "react";
import { useAuth } from "../contexts/AuthContext.jsx";

export default function LoginAccessPage() {
  const {
    user,
    adminLoginsEnabled: enabled,
    adminLoginsLoading: loading,
    adminLoginsSaving: saving,
    adminLoginsError: error,
    refreshAdminLogins,
    updateAdminLogins,
  } = useAuth();

  useEffect(() => {
    if (user?.is_master) {
      refreshAdminLogins();
    }
  }, [user?.is_master, refreshAdminLogins]);

  if (user && !user.is_master) {
    return (
      <div className="mx-auto max-w-3xl p-6">
        <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          Master administrator access required.
        </div>
      </div>
    );
  }

  const showLoading = loading && enabled === null;

  return (
    <div className="mx-auto max-w-3xl space-y-6 p-6">
      <header>
        <p className="text-sm font-semibold uppercase tracking-wide text-blue-600">Master controls</p>
        <h1 className="mt-1 text-2xl font-bold text-slate-900">Login Access</h1>
        <p className="mt-1 text-sm text-slate-500">Pause or resume sign-in for all administrator accounts. Master access remains available.</p>
      </header>
      {error && <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
        {showLoading ? (
          <p className="text-sm text-slate-500">Loading login access…</p>
        ) : (
          <>
            <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <h2 className="text-lg font-semibold text-slate-900">Administrator sign-in</h2>
                <p className="mt-1 text-sm text-slate-500">
                  Current status:{" "}
                  <span className={enabled ? "font-semibold text-emerald-700" : "font-semibold text-red-700"}>
                    {enabled === null ? "Unavailable" : enabled ? "Enabled" : "Disabled"}
                  </span>
                </p>
              </div>
              <button
                disabled={saving || enabled === null}
                onClick={() => updateAdminLogins(!enabled)}
                className={`rounded-lg px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-60 ${enabled ? "bg-red-600 hover:bg-red-700" : "bg-emerald-600 hover:bg-emerald-700"}`}
              >
                {saving ? "Updating…" : enabled ? "Stop admin logins" : "Allow admin logins"}
              </button>
            </div>
            <p className="mt-5 rounded-lg bg-amber-50 px-4 py-3 text-sm text-amber-900">
              When disabled, admin sign-in is rejected and existing admin sessions lose access on their next request. You can still sign in as master to restore access.
            </p>
          </>
        )}
      </section>
    </div>
  );
}
