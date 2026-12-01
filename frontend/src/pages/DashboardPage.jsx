
import { useState, useCallback, useEffect } from "react";
import { apiGet, apiPost, apiUrl } from "../api.js";
import { useWebSocket } from "../hooks/useWebSocket.js";

export default function DashboardPage() {
  const [data, setData] = useState(null);
  const [cameraStatus, setCameraStatus] = useState("Loading...");
  const [cameraLoading, setCameraLoading] = useState(false);
  const [error, setError] = useState("");
  const [streamKey, setStreamKey] = useState(0);

  const fetchDashboard = useCallback(async () => {
    try {
      const result = await apiGet("dashboard");
      setData(result);
      setError("");
    } catch (err) {
      setError(err.message || "Unable to load dashboard");
    }
  }, []);

  const fetchCameraStatus = useCallback(async () => {
    try {
      const result = await apiGet("camera/status");
      const nextStatus = result?.status || "Unknown";

      setCameraStatus((previousStatus) => {
        if (previousStatus !== "Live" && nextStatus === "Live") {
          setStreamKey((key) => key + 1);
        }
        return nextStatus;
      });
    } catch (err) {
      setCameraStatus("Unavailable");
    }
  }, []);

  useEffect(() => {
    fetchDashboard();
    fetchCameraStatus();

    const dashboardTimer = setInterval(fetchDashboard, 30000);
    const cameraTimer = setInterval(fetchCameraStatus, 2000);

    return () => {
      clearInterval(dashboardTimer);
      clearInterval(cameraTimer);
    };
  }, [fetchDashboard, fetchCameraStatus]);

  const handleWsMessage = useCallback(
    (msg) => {
      if (msg === "refresh") {
        fetchDashboard();
      }
    },
    [fetchDashboard]
  );

  const { connected: wsConnected } = useWebSocket(handleWsMessage, true);

  async function handleCamera(action) {
    setCameraLoading(true);
    setError("");

    try {
      const result = await apiPost(`camera/${action}`);

      if (result?.status) {
        setCameraStatus(result.status);
      }

      await fetchCameraStatus();
      await fetchDashboard();
    } catch (err) {
      setError(err.message || `Unable to ${action} camera`);
    } finally {
      setCameraLoading(false);
    }
  }

  const stats = data?.stats;
  const events = data?.events ?? [];
  const isCameraLive = cameraStatus === "Live";

  return (
    <div className="mx-auto max-w-7xl space-y-6 p-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900">
          Dashboard
        </h1>
        <p className="mt-1 text-sm text-slate-500">
          CCTV attendance monitoring and employee activity
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {error}
        </div>
      )}

      {/* Dashboard statistics */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard
          label="Present Today"
          value={stats?.present_today ?? "—"}
          color="green"
        />

        <StatCard
          label="Total Active Employees"
          value={stats?.total_active ?? "—"}
          color="blue"
        />

        <StatCard
          label="Camera"
          value={cameraStatus}
          color={isCameraLive ? "green" : "orange"}
        />

        <StatCard
          label="WebSocket"
          value={wsConnected ? "Connected" : "Reconnecting..."}
          color={wsConnected ? "green" : "red"}
        />
      </div>

      {/* Camera controls */}
      <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Camera Control
            </h2>
            <p className="mt-1 text-sm text-slate-500">
              Tapo C500 CCTV camera
            </p>
          </div>

          <span
            className={`rounded-full px-3 py-1 text-xs font-semibold ${
              isCameraLive
                ? "bg-emerald-100 text-emerald-700"
                : "bg-amber-100 text-amber-700"
            }`}
          >
            {cameraStatus}
          </span>
        </div>

        <div className="mt-5 flex flex-wrap gap-3">
          <button
            type="button"
            className="rounded-lg bg-blue-600 px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            disabled={cameraLoading || isCameraLive}
            onClick={() => handleCamera("start")}
          >
            {cameraLoading ? "Please wait..." : "▶ Start Camera"}
          </button>

          <button
            type="button"
            className="rounded-lg bg-red-600 px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-50"
            disabled={cameraLoading || cameraStatus === "Stopped"}
            onClick={() => handleCamera("stop")}
          >
            {cameraLoading ? "Please wait..." : "■ Stop Camera"}
          </button>
        </div>
      </section>

      {/* Live CCTV video */}
      <section className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-6 py-4">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Live CCTV Feed
            </h2>
            <p className="mt-1 text-sm text-slate-500">
              Tapo C500 real-time camera stream
            </p>
          </div>

          <span
            className={`flex items-center gap-2 text-xs font-semibold ${
              isCameraLive ? "text-emerald-600" : "text-slate-400"
            }`}
          >
            <span
              className={`h-2.5 w-2.5 rounded-full ${
                isCameraLive ? "animate-pulse bg-red-500" : "bg-slate-300"
              }`}
            />
            {isCameraLive ? "LIVE" : "OFFLINE"}
          </span>
        </div>

        <div className="flex min-h-[280px] items-center justify-center bg-slate-950 p-2 sm:min-h-[420px]">
          {isCameraLive ? (
            <img
              key={streamKey}
              src={apiUrl("camera/stream")}
              alt="Live Tapo C500 CCTV feed"
              className="max-h-[650px] w-full rounded-lg object-contain"
              onError={() =>
                setError(
                  "Unable to display CCTV stream. Check the backend camera stream endpoint."
                )
              }
            />
          ) : (
            <div className="px-6 py-12 text-center text-white">
              <div className="mb-3 text-4xl">📹</div>
              <p className="text-lg font-semibold">Camera is not streaming</p>
              <p className="mt-2 text-sm text-slate-400">
                Click Start Camera to connect to your Tapo C500 CCTV.
              </p>
              <p className="mt-2 text-xs text-slate-500">
                Current status: {cameraStatus}
              </p>
            </div>
          )}
        </div>
      </section>

      {/* Recent attendance events */}
      <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
        <h2 className="mb-4 text-lg font-semibold text-slate-900">
          Recent Attendance Events
        </h2>

        {events.length === 0 ? (
          <p className="py-8 text-center text-sm text-slate-400">
            No attendance recorded yet.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-sm">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wider text-slate-500">
                  <th className="px-3 py-3">Employee</th>
                  <th className="px-3 py-3">Time</th>
                  <th className="px-3 py-3">Direction</th>
                  <th className="px-3 py-3">Capture</th>
                </tr>
              </thead>

              <tbody className="divide-y divide-slate-100">
                {events.map((event) => (
                  <tr key={event.id} className="hover:bg-slate-50">
                    <td className="px-3 py-3">
                      <span className="block font-semibold text-slate-900">
                        {event.name}
                      </span>
                      <span className="block text-xs text-slate-400">
                        {event.employee_id}
                      </span>
                    </td>

                    <td className="px-3 py-3 text-slate-700">
                      {event.occurred_at
                        ? new Date(event.occurred_at).toLocaleString()
                        : "—"}
                    </td>

                    <td className="px-3 py-3">
                      <span
                        className={`inline-flex rounded-full px-2.5 py-1 text-xs font-semibold ${
                          event.direction === "in"
                            ? "bg-emerald-100 text-emerald-800"
                            : "bg-amber-100 text-amber-800"
                        }`}
                      >
                        {event.direction === "in"
                          ? "✓ Check In"
                          : "← Check Out"}
                      </span>
                    </td>

                    <td className="px-3 py-3">
                      {event.image_url ? (
                        <a
                          href={apiUrl(`events/${event.id}/snapshot`)}
                          target="_blank"
                          rel="noreferrer"
                          className="font-medium text-blue-600 hover:underline"
                        >
                          View Photo
                        </a>
                      ) : (
                        <span className="text-slate-300">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

const STAT_BORDER = {
  green: "border-l-emerald-500",
  blue: "border-l-blue-600",
  orange: "border-l-amber-500",
  red: "border-l-red-500",
};

function StatCard({ label, value, color }) {
  return (
    <div
      className={`flex flex-col gap-1 rounded-xl border border-slate-200 border-l-4 ${
        STAT_BORDER[color] || "border-l-blue-600"
      } bg-white p-5 shadow-sm`}
    >
      <span className="text-2xl font-bold text-slate-900">{value}</span>
      <span className="text-xs font-medium text-slate-500">{label}</span>
    </div>
  );
}
