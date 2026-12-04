import { useCallback, useEffect, useState } from "react";
import { apiGet, apiPost, apiPut } from "../api.js";

const initialForm = {
  full_name: "",
  company_name: "",
  email: "",
  phone_number: "",
  employee_count: "",
  password: "",
};

export default function AdminsPage() {
  const [admins, setAdmins] = useState([]);
  const [form, setForm] = useState(initialForm);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadAdmins = useCallback(async () => {
    try {
      const result = await apiGet("admins");
      setAdmins(result.admins || []);
    } catch (err) {
      setError(err.message || "Unable to load administrators");
    }
  }, []);

  useEffect(() => { loadAdmins(); }, [loadAdmins]);

  function change(event) {
    setForm((current) => ({ ...current, [event.target.name]: event.target.value }));
  }

  async function createAdmin(event) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiPost("admins", {
        ...form,
        employee_count: form.employee_count === "" ? null : Number(form.employee_count),
      });
      setForm(initialForm);
      setNotice("Administrator account created. Share the sign-in details securely.");
      await loadAdmins();
    } catch (err) {
      setError(err.message || "Unable to create administrator");
    } finally {
      setBusy(false);
    }
  }

  async function toggleAdmin(admin) {
    setError("");
    try {
      await apiPut(`admins/${encodeURIComponent(admin.uid)}/status`, { active: !admin.active });
      await loadAdmins();
    } catch (err) {
      setError(err.message || "Unable to update administrator login");
    }
  }

  return (
    <div className="mx-auto max-w-7xl space-y-6 p-6">
      <header>
        <p className="text-sm font-semibold uppercase tracking-wide text-blue-600">Master account</p>
        <h1 className="mt-1 text-2xl font-bold tracking-tight text-slate-900">Administrators</h1>
        <p className="mt-1 text-sm text-slate-500">Create administrator accounts and control their sign-in access.</p>
      </header>

      {error && <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}
      {notice && <div role="status" className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{notice}</div>}

      <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:p-6">
        <h2 className="text-lg font-semibold text-slate-900">Create an administrator</h2>
        <form onSubmit={createAdmin} className="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <Field label="Full name" name="full_name" value={form.full_name} onChange={change} required />
          <Field label="Company name" name="company_name" value={form.company_name} onChange={change} required />
          <Field label="Email" name="email" type="email" value={form.email} onChange={change} required />
          <Field label="Phone number" name="phone_number" type="tel" value={form.phone_number} onChange={change} required />
          <Field label="Number of employees (optional)" name="employee_count" type="number" min="0" value={form.employee_count} onChange={change} />
          <Field label="Temporary password" name="password" type="password" minLength="6" value={form.password} onChange={change} required />
          <div className="sm:col-span-2 lg:col-span-3">
            <button disabled={busy} className="rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-blue-700 disabled:opacity-60">
              {busy ? "Creating…" : "Create admin account"}
            </button>
          </div>
        </form>
      </section>

      <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h2 className="text-lg font-semibold text-slate-900">Admin accounts</h2>
          <span className="rounded-full bg-blue-50 px-3 py-1 text-sm font-semibold text-blue-700">{admins.length} total</span>
        </div>
        {admins.length === 0 ? (
          <p className="px-5 py-10 text-center text-sm text-slate-500">No administrator accounts yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[780px] text-left text-sm">
              <thead className="bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
                <tr><th className="px-5 py-3">Administrator</th><th className="px-5 py-3">Company</th><th className="px-5 py-3">Phone</th><th className="px-5 py-3">Employees</th><th className="px-5 py-3">Login</th><th className="px-5 py-3">Access</th></tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {admins.map((admin) => (
                  <tr key={admin.uid}>
                    <td className="px-5 py-4"><div className="font-semibold text-slate-900">{admin.full_name || "—"}</div><div className="text-slate-500">{admin.email}</div></td>
                    <td className="px-5 py-4">{admin.company_name || "—"}</td>
                    <td className="px-5 py-4">{admin.phone_number || "—"}</td>
                    <td className="px-5 py-4">{admin.employee_count ?? "—"}</td>
                    <td className="px-5 py-4"><span className={`rounded-full px-2.5 py-1 text-xs font-semibold ${admin.active ? "bg-emerald-50 text-emerald-700" : "bg-red-50 text-red-700"}`}>{admin.active ? "Enabled" : "Off"}</span></td>
                    <td className="px-5 py-4"><button onClick={() => toggleAdmin(admin)} className="rounded-md border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50">Turn login {admin.active ? "off" : "on"}</button></td>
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

function Field({ label, ...props }) {
  return <label className="block text-sm font-medium text-slate-700">{label}<input {...props} className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2.5 text-sm outline-none focus:border-blue-500 focus:ring-4 focus:ring-blue-500/10" /></label>;
}
