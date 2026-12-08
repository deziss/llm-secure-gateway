import { type QueryKey, useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

/**
 * useMutation with the house rules: error → toast with the server's message,
 * success → optional toast, then invalidate the listed query keys.
 */
export function useApiMutation<TVars, TRes = unknown>(
  fn: (vars: TVars) => Promise<TRes>,
  opts: {
    success?: string | ((res: TRes, vars: TVars) => string);
    invalidate?: QueryKey[];
    onSuccess?: (res: TRes, vars: TVars) => void;
  } = {},
) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onError: (err) => toast.error(err instanceof Error ? err.message : "Request failed"),
    onSuccess: async (res, vars) => {
      if (opts.success) {
        toast.success(typeof opts.success === "function" ? opts.success(res, vars) : opts.success);
      }
      await Promise.all((opts.invalidate ?? []).map((k) => qc.invalidateQueries({ queryKey: k })));
      opts.onSuccess?.(res, vars);
    },
  });
}
