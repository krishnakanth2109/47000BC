import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiGet } from "../api.js";

export default function MasterDashboardPage() {
  const [admins, setAdmins] = useState([]);
  const [loginEnabled, setLoginEnabled] = useState(null);
  const [activity, setActivity] = useState([]);
  const [error, setError] = useState("");

  useEffect(() => {
    Promise.all([
      apiGet("admins"),
      apiGet("master/login-settings"),
      apiGet("activity/recent?limit=6"),
    ])
      .then(([adminResult, settings, recent]) => {
        setAdmins(adminResult.admins || []);
        setLoginEnabled(Boolean(settings.admin_logins_enabled));
        setActivity(recent || []);
      })
      .catch((err) => setError(err.message || "Unable to load master dashboard"));
  }, []);

  const enabledAdmins = admins.filter((admin) => admin.active).length;

  return (
    <div className="mx-auto max-w-7xl space-y-6 p-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="text-sm font-semibold uppercase tracking-wide text-blue-600">Master control</p>
          <h1 className="mt-1 text-2xl font-bold tracking-tight text-slate-900">Dashboard</h1>
          <p className="mt-1 text-sm text-slate-500">Manage administrator accounts and sign-in access.</p>
        </div>
        <div className="flex gap-2">
          <Link to="/admins" className="rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-blue-700">Manage admins</Link>
          <Link to="/login-access" className="rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-semibold text-slate-700 hover:bg-slate-50">Login access</Link>
        </div>
      </header>

      {error && <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}

      <section className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4" aria-label="Admin account summary">
        <Stat label="Total admins" value={admins.length} />
        <Stat label="Enabled accounts" value={enabledAdmins} />
        <Stat label="Disabled accounts" value={admins.length - enabledAdmins} />
        <Stat label="Admin logins" value={loginEnabled === null ? "Loading..." : loginEnabled ? "Enabled" : "Paused"} />
      </section>

      <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h2 className="text-lg font-semibold text-slate-900">Recent admin activity</h2>
          <Link to="/activity" className="text-sm font-semibold text-blue-600 hover:text-blue-700">View all</Link>
        </div>
        {activity.length === 0 ? (
          <p className="px-5 py-8 text-sm text-slate-500">No recent activity to show.</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {activity.map((item) => (
              <li key={item.id} className="flex flex-wrap items-center justify-between gap-2 px-5 py-3">
                <div>
                  <span className="font-medium text-slate-800">{item.action.replaceAll("_", " ")}</span>
                  <span className="ml-2 text-sm text-slate-500">{item.description}</span>
                </div>
                <time className="text-xs text-slate-500" dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function Stat({ label, value }) {
  return <article className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm"><p className="text-sm font-medium text-slate-500">{label}</p><p className="mt-2 text-3xl font-bold tracking-tight text-slate-900">{value}</p></article>;
}
