import { useCallback, useEffect, useRef, useState } from "react";
import { useAuthOptional } from "../auth/AuthContext.jsx";
import { loadMaWindows, normalizeMaWindows, saveMaWindows } from "../maWindows.js";

export default function useMaWindows() {
  const auth = useAuthOptional();
  const updatePreferences = auth?.updatePreferences;
  const serverValue = auth?.preferences?.ma_windows;
  const serverOnes = Array.isArray(serverValue) && serverValue.length
    ? normalizeMaWindows(serverValue)
    : null;
  const [maWindows, setMaWindowsState] = useState(() => serverOnes || loadMaWindows());
  const migrated = useRef(false);
  const serverKey = serverOnes?.join(",") || "";

  useEffect(() => {
    if (serverOnes) setMaWindowsState(serverOnes);
  }, [serverKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    // 旧版本只存 localStorage：首次登录后迁移到用户偏好
    if (migrated.current || serverOnes || !updatePreferences) return;
    migrated.current = true;
    updatePreferences({ ma_windows: loadMaWindows() }).catch(() => {});
  }, [serverOnes, updatePreferences]);

  const setMaWindows = useCallback((next) => {
    const normalized = saveMaWindows(next);
    setMaWindowsState(normalized);
    updatePreferences?.({ ma_windows: normalized }).catch(() => {});
  }, [updatePreferences]);

  return [maWindows, setMaWindows];
}
