import type { QueryClient } from "@tanstack/react-query";
import { createRootRouteWithContext, Outlet } from "@tanstack/react-router";
import { Toaster } from "sonner";
import { ConfirmProvider } from "@/components/ui/confirm";
import { uiContextQuery } from "@/features/session/api";

export interface RouterContext {
  queryClient: QueryClient;
}

export const Route = createRootRouteWithContext<RouterContext>()({
  // Every screen needs role + capabilities; load them once before any route renders.
  beforeLoad: ({ context }) => context.queryClient.ensureQueryData(uiContextQuery),
  component: () => (
    <ConfirmProvider>
      <Outlet />
      <Toaster position="bottom-right" theme="system" />
    </ConfirmProvider>
  ),
  notFoundComponent: () => (
    <main className="grid min-h-dvh place-items-center p-8 text-center">
      <div>
        <h1 className="text-xl font-semibold">Page not found</h1>
        <a className="mt-4 inline-block underline" href="/app/">
          Back to the fleet
        </a>
      </div>
    </main>
  ),
});
