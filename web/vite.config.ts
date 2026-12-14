import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

declare const process: { env: Record<string, string | undefined> };

// The loop folder is served by `python3 -m hopt.web serve INV` (port 8790 by default).
const api = process.env.HOPT_WEB_API ?? "http://127.0.0.1:8790";

export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": api } },
  test: { include: ["src/**/*.test.{ts,tsx}"] },
});
