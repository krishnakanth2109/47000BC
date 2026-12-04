import { useState } from "react";
import { NavLink, Outlet } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext.jsx";

export default function Layout() {
  const { user, logout } = useAuth();
  const [collapsed, setCollapsed] = useState(
    () => localStorage.getItem("attendance-sidebar-collapsed") === "true"
  );

  function toggleSidebar() {
    setCollapsed((previous) => {
      const next = !previous;
      localStorage.setItem("attendance-sidebar-collapsed", String(next));
      return next;
    });
  }

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900 md:flex-row">
      <aside className={`flex w-full shrink-0 flex-col bg-slate-900 text-white md:sticky md:top-0 md:h-screen md:overflow-y-auto ${collapsed ? "md:w-20" : "md:w-64"}`}>
        <div className={`flex items-center border-b border-white/10 py-5 ${collapsed ? "justify-center gap-1 px-1" : "justify-between gap-3 px-4"}`}>
          <div className="flex items-center gap-3">
            <svg viewBox="0 0 48 48" fill="none" className="h-9 w-9 shrink-0" aria-hidden="true">
              <rect width="48" height="48" rx="10" fill="#2563eb" />
              <path d="M12 18a6 6 0 1 1 12 0 6 6 0 0 1-12 0z" fill="white" />
              <path d="M34 16l8-4v16l-8-4V16z" fill="white" />
            </svg>
            {!collapsed && <span className="text-base font-bold leading-tight">Hexacore</span>}
          </div>
          <button
            type="button"
            onClick={toggleSidebar}
            aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
            title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
            className="flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-lg text-lg text-slate-300 hover:bg-white/10 hover:text-white"
          >
            {collapsed ? ">" : "<"}
          </button>
        </div>

        <nav className="flex flex-1 flex-row flex-wrap gap-1 px-2 py-3 md:flex-col" aria-label="Main navigation">
          <NavItem to="/dashboard" icon="▦" label="Dashboard" collapsed={collapsed} />
          <NavItem to="/employees" icon="♟" label="Employees" collapsed={collapsed} />
          <NavItem to="/attendance" icon="✓" label="Attendance" collapsed={collapsed} />
          <NavItem to="/payroll" icon="₹" label="Payroll" collapsed={collapsed} />
          <NavItem to="/activity" icon="◷" label="Recent Activity" collapsed={collapsed} />
          {user?.is_master && <NavItem to="/admins" icon="♙" label="Admins" collapsed={collapsed} />}
          <NavItem to={user?.is_master ? "/my-profile" : "/profile"} icon="◉" label="My Profile" collapsed={collapsed} />
          {user?.is_master && <NavItem to="/login-access" icon="⛔" label="Login Access" collapsed={collapsed} />}
        </nav>

        {user?.is_master && !collapsed && <MasterAdminLoginControl />}

        <div className="border-t border-white/10 p-4">
          <div className={`mb-3 flex items-center gap-2.5 ${collapsed ? "justify-center" : ""}`}>
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-blue-600 text-sm font-bold text-white">
              {user?.email?.[0]?.toUpperCase() ?? "A"}
            </div>
            {!collapsed && <span className="truncate text-xs text-slate-300">{user?.email ?? "Admin"}</span>}
          </div>
          <button
            type="button"
            onClick={logout}
            aria-label="Sign out"
            className="w-full cursor-pointer rounded-md border border-white/15 bg-white/10 px-3 py-2 text-xs font-medium text-slate-200 transition hover:bg-red-500/30 hover:text-white"
          >
            {collapsed ? "Out" : "Sign out"}
          </button>
        </div>
      </aside>

      <main className="min-w-0 flex-1 overflow-y-auto">
        <Outlet />
      </main>
    </div>
  );
}

function MasterAdminLoginControl() {
  const {
    adminLoginsEnabled: enabled,
    adminLoginsLoading: loading,
    adminLoginsSaving: saving,
    adminLoginsError: error,
    refreshAdminLogins,
    updateAdminLogins,
  } = useAuth();
  const busy = loading || saving || enabled === null;

  return (
    <div className="border-t border-white/10 px-3 py-3">
      <div className="rounded-xl border border-white/10 bg-white/5 p-3">
        <div className="flex items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold text-white">Admin Logins</span>
              {enabled !== null && <span className={`rounded-full px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wide ${enabled ? "bg-emerald-500/20 text-emerald-300" : "bg-red-500/20 text-red-300"}`}>{enabled ? "On" : "Off"}</span>}
            </div>
            <p className="mt-0.5 text-[11px] text-slate-400">
              {loading && enabled === null ? "Checking status..." : saving ? "Updating..." : enabled === null ? "Status unavailable" : enabled ? "Admins can sign in" : "Admin logins paused"}
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={Boolean(enabled)}
            aria-label="Toggle admin logins"
            disabled={busy}
            onClick={() => updateAdminLogins(!enabled)}
            className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border border-white/10 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2 focus:ring-offset-slate-900 disabled:cursor-not-allowed disabled:opacity-50 ${enabled ? "bg-emerald-500" : "bg-slate-600"}`}
          >
            <span className={`inline-block h-4 w-4 transform rounded-full bg-white shadow-sm transition-transform ${enabled ? "translate-x-6" : "translate-x-1"}`} />
          </button>
        </div>
        {error && <div role="alert" className="mt-2 flex items-center justify-between gap-2 rounded-md bg-red-500/15 px-2.5 py-1.5 text-[11px] text-red-200"><span className="truncate" title={error}>{error}</span><button type="button" onClick={refreshAdminLogins} disabled={loading || saving} className="shrink-0 cursor-pointer font-semibold underline hover:text-white disabled:opacity-50">Retry</button></div>}
      </div>
    </div>
  );
}

function NavItem({ to, icon, label, collapsed }) {
  return (
    <NavLink
      to={to}
      title={collapsed ? label : undefined}
      aria-label={label}
      className={({ isActive }) => `flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium transition ${collapsed ? "justify-center" : ""} ${isActive ? "bg-blue-600 text-white shadow-sm" : "text-slate-300 hover:bg-white/10 hover:text-white"}`}
    >
      <span className="text-base leading-none" aria-hidden="true">{icon}</span>
      {!collapsed && <span>{label}</span>}
    </NavLink>
  );
}
