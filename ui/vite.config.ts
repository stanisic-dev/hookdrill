import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const api = process.env.HOOKDRILL_API ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  // `npm run dev` shows this code with the data of a running Hookdrill (make up).
  server: { proxy: { "/v1": { target: api, ws: true } } },
  build: { assetsInlineLimit: 0 }, // no data: URLs, the Content-Security-Policy stays strict
  test: { include: ["src/**/*.test.ts"] },
});
