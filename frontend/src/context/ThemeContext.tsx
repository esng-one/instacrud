// context/ThemeContext.tsx
"use client";

import type React from "react";
import { createContext, useContext, useEffect, useSyncExternalStore } from "react";

type Theme = "light" | "dark";

type ThemeContextType = {
  theme: Theme;
  toggleTheme: () => void;
};

const ThemeContext = createContext<ThemeContextType | undefined>(undefined);

// The saved theme lives in localStorage (also read by the inline script in app/layout.tsx)
const themeListeners = new Set<() => void>();
const subscribeTheme = (onChange: () => void) => {
  themeListeners.add(onChange);
  return () => {
    themeListeners.delete(onChange);
  };
};
const readSavedTheme = (): Theme => (localStorage.getItem("theme") as Theme | null) || "light"; // Default to light theme
const serverTheme = (): Theme => "light";
const subscribeNever = () => () => {};

export const ThemeProvider: React.FC<{ children: React.ReactNode }> = ({
  children,
}) => {
  const theme = useSyncExternalStore(subscribeTheme, readSavedTheme, serverTheme);
  // False while rendering on the server and during hydration, true afterwards
  const isInitialized = useSyncExternalStore(subscribeNever, () => true, () => false);

  useEffect(() => {
    if (isInitialized) {
      localStorage.setItem("theme", theme);
      if (theme === "dark") {
        document.documentElement.classList.add("dark");
      } else {
        document.documentElement.classList.remove("dark");
      }
    }
  }, [theme, isInitialized]);

  const toggleTheme = () => {
    const nextTheme: Theme = readSavedTheme() === "light" ? "dark" : "light";
    localStorage.setItem("theme", nextTheme);
    themeListeners.forEach((notify) => notify());
  };

  return (
    <ThemeContext.Provider value={{ theme, toggleTheme }}>
      {children}
    </ThemeContext.Provider>
  );
};

export const useTheme = () => {
  const context = useContext(ThemeContext);
  if (context === undefined) {
    throw new Error("useTheme must be used within a ThemeProvider");
  }
  return context;
};
