import { useEffect, useState } from "react";
import { apiGet, apiPut } from "../api.js";
import { useAuth } from "../contexts/AuthContext.jsx";

export default function MasterProfilePage() {
  const { refreshUser } = useAuth();
  const [form, setForm] = useState({ full_name: "", company_name: "", phone_number: "", email: "", new_password: "" });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    apiGet("master/profile")
      .then((profile) => setForm((current) => ({ ...current, ...profile })))
      .catch((err) => setError(err.message || "Unable to load profile"))
      .finally(() => setLoading(false));
  }, []);

  function change(event) {
    setForm((current) => ({ ...current, [event.target.name]: event.target.value }));
  }

  async function save(event) {
    event.preventDefault();
    setSaving(true);
    setError("");
    setNotice("");
    try {
      await apiPut("master/profile", { ...form, new_password: form.new_password || null });
      setForm((current) => ({ ...current, new_password: "" }));
      await refreshUser();
      setNotice("Master profile saved.");
    } catch (err) {
      setError(err.message || "Unable to save profile");
    } finally {
      setSaving(false);
    }
  }

  if (loading) return <div className="p-6 text-sm text-slate-500">Loading profile…</div>;

  return (
    <div className="mx-auto max-w-3xl space-y-6 p-6">
      <header>
        <p className="text-sm font-semibold uppercase tracking-wide text-blue-600">Master account</p>
        <h1 className="mt-1 text-2xl font-bold text-slate-900">My Profile</h1>
        <p className="mt-1 text-sm text-slate-500">Update the profile and sign-in details stored for your master account.</p>
      </header>
      {error && <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{error}</div>}
      {notice && <div role="status" className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{notice}</div>}
      <form onSubmit={save} className="grid gap-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:grid-cols-2 sm:p-6">
        <Field label="Full name" name="full_name" value={form.full_name} onChange={change} required />
        <Field label="Company name" name="company_name" value={form.company_name} onChange={change} />
        <Field label="Phone number" name="phone_number" type="tel" value={form.phone_number} onChange={change} />
        <Field label="Email" name="email" type="email" value={form.email} onChange={change} required />
        <Field label="New password (leave blank to keep current)" name="new_password" type="password" minLength="6" value={form.new_password} onChange={change} />
        <div className="sm:col-span-2">
          <button disabled={saving} className="rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-blue-700 disabled:opacity-60">
            {saving ? "Saving…" : "Save profile"}
          </button>
        </div>
      </form>
    </div>
  );
}

function Field({ label, ...props }) {
  return <label className="block text-sm font-medium text-slate-700">{label}<input {...props} className="mt-1.5 w-full rounded-lg border border-slate-300 px-3 py-2.5 text-sm outline-none focus:border-blue-500 focus:ring-4 focus:ring-blue-500/10" /></label>;
}
