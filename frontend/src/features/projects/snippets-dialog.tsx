import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Segmented } from "@/components/ui/segmented";
import { Tabs } from "@/components/ui/tabs";
import { fillSnippetKey, type Snippets, snippetsQuery } from "./api";

type Tab = "claude_code" | "cursor" | "python_sdk" | "continue_dev" | "curl";
type Variant = "openai" | "anthropic";

const TABS: { value: Tab; label: string }[] = [
  { value: "claude_code", label: "Claude Code" },
  { value: "cursor", label: "Cursor" },
  { value: "python_sdk", label: "Python SDK" },
  { value: "continue_dev", label: "Continue.dev" },
  { value: "curl", label: "cURL" },
];

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

/** Ready-to-paste client setup. The key is never stored; paste the full key here. */
export function SnippetsDialog({
  open,
  initialKey,
  onClose,
}: {
  open: boolean;
  initialKey: string;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => !o && onClose()}
      title="Client setup snippets"
      description="Paste a full API key to fill it into the snippets."
      size="lg"
      footer={<Button onClick={onClose}>Done</Button>}
    >
      {open && <SnippetsBody initialKey={initialKey} />}
    </Dialog>
  );
}

function SnippetsBody({ initialKey }: { initialKey: string }) {
  const [key, setKey] = useState(initialKey);
  const [model, setModel] = useState("default");
  const [tab, setTab] = useState<Tab>("claude_code");
  const [pyVariant, setPyVariant] = useState<Variant>("openai");
  const [curlVariant, setCurlVariant] = useState<Variant>("openai");
  const debouncedModel = useDebounced(model.trim(), 200);
  const snippets = useQuery(snippetsQuery(debouncedModel || "default"));

  const { title, code, variant } = pick(
    tab,
    snippets.data && fillSnippetKey(snippets.data, key.trim()),
    {
      py: pyVariant,
      curl: curlVariant,
      setPy: setPyVariant,
      setCurl: setCurlVariant,
    },
  );

  return (
    <div className="grid gap-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="API key" hint="Stays in this page only.">
          {(p) => (
            <Input
              {...p}
              value={key}
              onChange={(e) => setKey(e.target.value)}
              autoComplete="off"
              spellCheck={false}
              className="readout"
              placeholder="llm-…"
            />
          )}
        </Field>
        <Field label="Model">
          {(p) => (
            <Input
              {...p}
              value={model}
              onChange={(e) => setModel(e.target.value)}
              className="readout"
            />
          )}
        </Field>
      </div>

      <Tabs value={tab} onValueChange={setTab} tabs={TABS} label="Client" />

      {variant && (
        <Segmented<Variant>
          label="Format"
          value={variant.value}
          options={variant.options}
          onChange={variant.set}
        />
      )}

      <div className="grid gap-2">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-ink">{title}</h3>
          <CopyButton value={code} label="Copy" />
        </div>
        {snippets.isError ? (
          <p role="alert" className="text-caption text-down">
            Snippets could not be loaded. Check the connection and try again.
          </p>
        ) : (
          <pre className="readout max-h-80 overflow-auto rounded-control border border-hairline bg-inset p-3 text-caption whitespace-pre-wrap break-all text-ink">
            {snippets.isPending ? "Loading…" : code || "No snippet for this choice."}
          </pre>
        )}
      </div>
    </div>
  );
}

function pick(
  tab: Tab,
  s: Snippets | undefined,
  {
    py,
    curl,
    setPy,
    setCurl,
  }: {
    py: Variant;
    curl: Variant;
    setPy: (v: Variant) => void;
    setCurl: (v: Variant) => void;
  },
): {
  title: string;
  code: string;
  variant?: {
    value: Variant;
    options: { value: Variant; label: string }[];
    set: (v: Variant) => void;
  };
} {
  switch (tab) {
    case "claude_code":
      return { title: "Bash environment variables (Claude Code)", code: s?.claude_code ?? "" };
    case "cursor":
      return { title: "Cursor settings", code: s?.cursor ?? "" };
    case "continue_dev":
      return { title: "~/.continue/config.json", code: s?.continue_dev ?? "" };
    case "python_sdk":
      return {
        title: py === "openai" ? "Python (OpenAI SDK)" : "Python (Anthropic SDK)",
        code: (py === "openai" ? s?.python_openai : s?.python_anthropic) ?? "",
        variant: {
          value: py,
          options: [
            { value: "openai", label: "OpenAI SDK" },
            { value: "anthropic", label: "Anthropic SDK" },
          ],
          set: (v) => setPy(v),
        },
      };
    case "curl":
      return {
        title: curl === "openai" ? "cURL (OpenAI chat API)" : "cURL (Anthropic messages API)",
        code: (curl === "openai" ? s?.curl_openai : s?.curl_anthropic) ?? "",
        variant: {
          value: curl,
          options: [
            { value: "openai", label: "OpenAI format" },
            { value: "anthropic", label: "Anthropic format" },
          ],
          set: (v) => setCurl(v),
        },
      };
  }
}
