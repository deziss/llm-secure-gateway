import { createContext, type ReactNode, use, useCallback, useRef, useState } from "react";
import { Button } from "./button";
import { Dialog } from "./dialog";

export interface ConfirmOptions {
  title: string;
  body?: ReactNode;
  confirmLabel?: string;
  /** Red confirm button: deletes, revokes, resets. */
  danger?: boolean;
}

type ConfirmFn = (o: ConfirmOptions) => Promise<boolean>;
const Ctx = createContext<ConfirmFn | null>(null);

/** Mount once near the root. Replaces native confirm() everywhere. */
export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [opts, setOpts] = useState<ConfirmOptions | null>(null);
  const resolver = useRef<(v: boolean) => void>(() => {});
  const confirm = useCallback<ConfirmFn>(
    (o) =>
      new Promise<boolean>((resolve) => {
        resolver.current = resolve;
        setOpts(o);
      }),
    [],
  );
  const close = (v: boolean) => {
    resolver.current(v);
    setOpts(null);
  };
  return (
    <Ctx value={confirm}>
      {children}
      <Dialog
        open={opts !== null}
        onOpenChange={(o) => !o && close(false)}
        title={opts?.title ?? ""}
        size="sm"
        footer={
          <>
            <Button onClick={() => close(false)}>Cancel</Button>
            <Button variant={opts?.danger ? "danger" : "primary"} onClick={() => close(true)}>
              {opts?.confirmLabel ?? "Confirm"}
            </Button>
          </>
        }
      >
        {opts?.body && <div className="text-sm text-ink-muted">{opts.body}</div>}
      </Dialog>
    </Ctx>
  );
}

/** `const confirm = useConfirm(); if (await confirm({title, danger: true})) …` */
export function useConfirm(): ConfirmFn {
  const fn = use(Ctx);
  if (!fn) throw new Error("useConfirm needs <ConfirmProvider>");
  return fn;
}
