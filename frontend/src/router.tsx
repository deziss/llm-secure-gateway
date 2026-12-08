import { createRouter } from "@tanstack/react-router";
import { queryClient } from "@/app/query-client";
import { setUnauthorizedHandler } from "@/lib/api";
import { routeTree } from "./routeTree.gen";

export const router = createRouter({
  routeTree,
  basepath: "/app",
  context: { queryClient },
  defaultPreload: "intent",
  defaultPreloadStaleTime: 0,
  scrollRestoration: true,
});

// A lapsed session turns every call into 401: send the user to sign-in once,
// keeping where they were so they land back on it.
let redirecting = false;
setUnauthorizedHandler(() => {
  if (redirecting) return;
  redirecting = true;
  queryClient.removeQueries({ queryKey: ["ui-context"] });
  const next = router.state.location.href;
  void router.navigate({ to: "/login", search: { next } }).finally(() => {
    redirecting = false;
  });
});

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
