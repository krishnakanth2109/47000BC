import { createContext, useContext, useEffect, useState, useCallback, useRef } from "react";
import { apiGet, apiPost, apiPut, apiDelete } from "../api.js";

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(undefined); // undefined = still loading
  const [loading, setLoading] = useState(true);
  const [adminLoginsEnabled, setAdminLoginsEnabled] = useState(null);
  const [adminLoginsLoading, setAdminLoginsLoading] = useState(false);
  const [adminLoginsSaving, setAdminLoginsSaving] = useState(false);
  const [adminLoginsError, setAdminLoginsError] = useState("");
  const isMasterRef = useRef(false);
  isMasterRef.current = Boolean(user?.is_master);

  // On mount — check if we already have a valid session cookie
  useEffect(() => {
    apiGet("me")
      .then((data) => setUser(data))
      .catch(() => setUser(null))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (!user?.is_master) {
      setAdminLoginsEnabled(null);
      setAdminLoginsLoading(false);
      setAdminLoginsSaving(false);
      setAdminLoginsError("");
      return;
    }

    let active = true;
    setAdminLoginsLoading(true);
    setAdminLoginsError("");
    apiGet("master/login-settings")
      .then((settings) => {
        if (active) setAdminLoginsEnabled(Boolean(settings.admin_logins_enabled));
      })
      .catch((err) => {
        if (active) setAdminLoginsError(err.message || "Unable to load login settings");
      })
      .finally(() => {
        if (active) setAdminLoginsLoading(false);
      });

    return () => {
      active = false;
    };
  }, [user?.is_master, user?.uid]);

  const login = useCallback(async (email, password) => {
    await apiPost("auth/login", { email, password });
    const me = await apiGet("me");
    setUser(me);
    return me;
  }, []);

  const masterLogin = useCallback(async (email, password) => {
    await apiPost("master/login", { email, password });
    const me = await apiGet("me");
    setUser(me);
    return me;
  }, []);

  const logout = useCallback(async () => {
    await apiDelete("session");
    setUser(null);
  }, []);

  const refreshUser = useCallback(async () => {
    const currentUser = await apiGet("me");
    setUser(currentUser);
    return currentUser;
  }, []);

  const refreshAdminLogins = useCallback(async () => {
    setAdminLoginsLoading(true);
    setAdminLoginsError("");
    try {
      const settings = await apiGet("master/login-settings");
      const enabled = Boolean(settings.admin_logins_enabled);
      if (isMasterRef.current) setAdminLoginsEnabled(enabled);
      return enabled;
    } catch (err) {
      if (isMasterRef.current) {
        setAdminLoginsError(err.message || "Unable to load login settings");
      }
      return null;
    } finally {
      if (isMasterRef.current) setAdminLoginsLoading(false);
    }
  }, []);

  const updateAdminLogins = useCallback(async (nextEnabled) => {
    setAdminLoginsSaving(true);
    setAdminLoginsError("");
    try {
      const settings = await apiPut("master/login-settings", { enabled: nextEnabled });
      const enabled = Boolean(settings.admin_logins_enabled);
      if (isMasterRef.current) setAdminLoginsEnabled(enabled);
      return enabled;
    } catch (err) {
      if (isMasterRef.current) {
        setAdminLoginsError(err.message || "Unable to update login settings");
      }
      return null;
    } finally {
      if (isMasterRef.current) setAdminLoginsSaving(false);
    }
  }, []);

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        login,
        masterLogin,
        logout,
        refreshUser,
        adminLoginsEnabled,
        adminLoginsLoading,
        adminLoginsSaving,
        adminLoginsError,
        refreshAdminLogins,
        updateAdminLogins,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
