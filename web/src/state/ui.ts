import { create } from "zustand";

export type Theme = "light" | "dark";
/** On a phone the graph and the panel take turns on screen; wider windows show both and ignore this. */
export type PhoneView = "graph" | "details";

interface UiStore {
  selectedId: string | null;
  sessionId: string | null;
  follow: boolean;
  theme: Theme | null;
  view: PhoneView;
  select(id: string | null): void;
  openSession(id: string): void;
  closeSession(): void;
  setFollow(on: boolean): void;
  toggleTheme(systemDark: boolean): void;
  setView(view: PhoneView): void;
}

function storedTheme(): Theme | null {
  try {
    const v = localStorage.getItem("hopt-theme");
    return v === "light" || v === "dark" ? v : null;
  } catch {
    return null;
  }
}

export const useUi = create<UiStore>()((set, get) => ({
  selectedId: null,
  sessionId: null,
  follow: true,
  theme: storedTheme(),
  view: "graph",
  select: (id) => set((s) => ({ selectedId: id, sessionId: s.sessionId && id ? id : s.sessionId })),
  openSession: (id) => set({ selectedId: id, sessionId: id }),
  closeSession: () => set({ sessionId: null }),
  setFollow: (follow) => set({ follow }),
  setView: (view) => set({ view }),
  toggleTheme: (systemDark) => {
    const current = get().theme ?? (systemDark ? "dark" : "light");
    const theme: Theme = current === "dark" ? "light" : "dark";
    try {
      localStorage.setItem("hopt-theme", theme);
    } catch {
      /* private mode: the choice lasts for this page only */
    }
    set({ theme });
  },
}));
