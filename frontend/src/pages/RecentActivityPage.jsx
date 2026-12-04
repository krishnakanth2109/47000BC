import { useEffect, useState } from "react";
import { apiGet } from "../api.js";

export default function RecentActivityPage() {
  const [activities, setActivities] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    apiGet("activity/recent?limit=50")
      .then(setActivities)
      .catch((err) => setError(err.message || "Unable to load recent activity"))
      .finally(() => setLoading(false));
  }, []);

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      <header>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900">Recent Activity</h1>
        <p className="mt-1 text-sm text-slate-500">Recent administrator and attendance changes across the system.</p>
      </header>
      {error && <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}
      <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
        {loading ? (
          <p className="p-8 text-center text-sm text-slate-500">Loading activity…</p>
        ) : activities.length === 0 ? (
          <p className="p-8 text-center text-sm text-slate-500">No recent activity has been recorded.</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {activities.map((item) => (
              <li key={item.id} className="flex flex-col gap-2 px-5 py-4 sm:flex-row sm:items-start sm:justify-between">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded-full bg-blue-50 px-2.5 py-1 text-xs font-semibold text-blue-700">{item.action.replaceAll("_", " ")}</span>
                    <span className="text-sm font-medium text-slate-800">{item.actor || "Admin"}</span>
                  </div>
                  <p className="mt-1 text-sm text-slate-600">{item.description || "Activity recorded"}</p>
                </div>
                <time className="shrink-0 text-xs text-slate-500" dateTime={item.created_at}>
                  {new Date(item.created_at).toLocaleString()}
                </time>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
