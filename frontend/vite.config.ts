/// <reference types="vitest/config" />

import { fileURLToPath, URL } from "node:url";
import babel from "@rolldown/plugin-babel";
import tailwindcss from "@tailwindcss/vite";
import { tanstackRouter } from "@tanstack/router-plugin/vite";
import react, { reactCompilerPreset } from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The gateway (FastAPI) serves the built UI from src/llm_gateway/static/app at /.
// In dev, Vite serves the UI and proxies every backend path to the gateway.
const GATEWAY = process.env.GATEWAY_URL ?? "http://localhost:8000";
const backend = { target: GATEWAY, changeOrigin: false };

export default defineConfig({
  base: "/",
  plugins: [
    tanstackRouter({ target: "react", autoCodeSplitting: true }),
    react(),
    // React Compiler (stable Babel build) memoises components automatically.
    babel({ presets: [reactCompilerPreset()] }),
    tailwindcss(),
  ],
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  build: {
    outDir: "../src/llm_gateway/static/app",
    emptyOutDir: true,
    // CSP is script-src 'self': no inline module-preload polyfill.
    modulePreload: { polyfill: false },
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (id.includes("/react/") || id.includes("/react-dom/") || id.includes("/scheduler/")) {
            return "react-vendor";
          }
          if (id.includes("/@tanstack/")) {
            return "tanstack-vendor";
          }
          if (id.includes("/@base-ui/")) {
            return "baseui-vendor";
          }
          if (id.includes("/lucide-react/")) {
            return "icons-vendor";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/admin": backend,
      "/auth": backend,
      "/v1": backend,
      "/api": backend,
      "/metrics": backend,
      // Playground direct-provider and per-server routes.
      "/provider": backend,
      "/direct": backend,
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/**/*.test.{ts,tsx}"],
  },
});
