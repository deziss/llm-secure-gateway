import { QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "@tanstack/react-router";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { z } from "zod";
import { queryClient } from "@/app/query-client";
import { initTheme } from "@/app/theme";
import "@/styles/app.css";

// Disable Zod v4's `new Function("")` probe before any route module creates a schema
// so strict CSP (`script-src 'self'`) never logs a `Missing 'unsafe-eval'` violation.
z.config({ jitless: true });

initTheme();

const root = document.getElementById("root");
if (!root) throw new Error("#root missing from index.html");

void import("@/router").then(({ router }) => {
  createRoot(root).render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </StrictMode>,
  );
});
