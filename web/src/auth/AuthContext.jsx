import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { AUTH_EXPIRED_EVENT, authApi, errorText } from "../api.js";

const AuthContext = createContext(null);

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth 必须在 AuthProvider 内使用");
  return value;
}

export function useAuthOptional() {
  return useContext(AuthContext);
}

export function AuthProvider({ children }) {
  const [state, setState] = useState({
    phase: "loading", // loading | anonymous | ready
    initialized: true,
    user: null,
    menus: [],
    preferences: {},
    error: null,
  });

  const applySession = useCallback((payload) => {
    setState({
      phase: "ready",
      initialized: true,
      user: payload.user,
      menus: payload.menus || [],
      preferences: payload.preferences || {},
      error: null,
    });
  }, []);

  const refresh = useCallback(async () => {
    try {
      const status = await authApi.status();
      if (!status.initialized) {
        setState((prev) => ({
          ...prev, phase: "anonymous", initialized: false, user: null, menus: [], preferences: {},
        }));
        return;
      }
      const payload = await authApi.me();
      applySession(payload);
    } catch (error) {
      if (error?.status === 401) {
        setState((prev) => ({ ...prev, phase: "anonymous", user: null, menus: [] }));
      } else {
        setState((prev) => ({ ...prev, phase: "anonymous", error: errorText(error) }));
      }
    }
  }, [applySession]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    const onExpired = () => {
      setState((prev) => (prev.phase === "anonymous" ? prev : {
        ...prev, phase: "anonymous", user: null, menus: [], preferences: {},
      }));
    };
    window.addEventListener(AUTH_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, onExpired);
  }, []);

  const login = useCallback(async (username, password) => {
    const payload = await authApi.login(username, password);
    applySession(payload);
    return payload.user;
  }, [applySession]);

  const bootstrap = useCallback(async (form) => {
    const payload = await authApi.bootstrap(form);
    applySession(payload);
    return payload.user;
  }, [applySession]);

  const logout = useCallback(async () => {
    try {
      await authApi.logout();
    } finally {
      setState((prev) => ({ ...prev, phase: "anonymous", user: null, menus: [], preferences: {} }));
    }
  }, []);

  const changePassword = useCallback(async (currentPassword, newPassword) => {
    await authApi.changePassword(currentPassword, newPassword);
    setState((prev) => ({
      ...prev,
      user: prev.user ? { ...prev.user, must_change_password: false } : prev.user,
    }));
  }, []);

  const updatePreferences = useCallback(async (settings) => {
    const payload = await authApi.savePreferences(settings);
    setState((prev) => ({ ...prev, preferences: payload.settings || {} }));
    return payload.settings || {};
  }, []);

  const value = useMemo(() => ({
    ...state,
    menuCodes: new Set(state.menus.map((menu) => menu.code)),
    login,
    logout,
    bootstrap,
    refresh,
    changePassword,
    updatePreferences,
  }), [state, login, logout, bootstrap, refresh, changePassword, updatePreferences]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
