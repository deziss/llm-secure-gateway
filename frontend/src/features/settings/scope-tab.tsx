import { Plus, X } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import type { UIContext } from "@/features/session/api";
import { type SettingValues, useSaveSetting } from "./controls";
import {
  BUILTIN_RULES,
  parseScopeRules,
  type ScopeRule,
  serializeScopeRules,
  validateScopeRule,
} from "./logic";

type Row = { prefix: string; scope: string; source: "Custom" | "Built-in"; index?: number };

export function ScopeTab({ ctx, values }: { ctx: UIContext; values: SettingValues }) {
  const confirm = useConfirm();
  const custom = parseScopeRules(values.get("SCOPE_RULES"));
  const save = useSaveSetting();
  const [prefix, setPrefix] = useState("");
  const [scope, setScope] = useState("");
  const [errors, setErrors] = useState<{ prefix?: string; scope?: string }>({});

  const writeRules = (rules: ScopeRule[], message: string) =>
    save.mutate(
      { key: "SCOPE_RULES", value: serializeScopeRules(rules) },
      { onSuccess: () => toast.success(message) },
    );

  const add = () => {
    const found = validateScopeRule(prefix, scope);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    const p = prefix.trim();
    writeRules([...custom, [p, scope]], `Rule added: ${p} to ${scope}`);
    setPrefix("");
    setScope("");
  };

  const remove = async (index: number) => {
    const rule = custom[index];
    if (!rule) return;
    const ok = await confirm({
      title: "Remove this rule?",
      body: `${rule[0]} to ${rule[1]}. The built-in default applies again.`,
      confirmLabel: "Remove rule",
    });
    if (ok)
      writeRules(
        custom.filter((_, i) => i !== index),
        "Rule removed. Built-in defaults apply.",
      );
  };

  const rows: Row[] = [
    ...custom.map((r, i) => ({ prefix: r[0], scope: r[1], source: "Custom" as const, index: i })),
    ...BUILTIN_RULES.map((r) => ({ prefix: r[0], scope: r[1], source: "Built-in" as const })),
  ];

  const columns: Column<Row>[] = [
    {
      id: "prefix",
      header: "Endpoint prefix",
      sortValue: (r) => r.prefix,
      cell: (r) => (
        <span
          className={
            r.source === "Custom" ? "readout font-semibold text-ink" : "readout text-ink-muted"
          }
        >
          {r.prefix}
        </span>
      ),
    },
    {
      id: "scope",
      header: "Required scope",
      sortValue: (r) => r.scope,
      cell: (r) => <Badge tone={r.source === "Custom" ? "accent" : "neutral"}>{r.scope}</Badge>,
    },
    {
      id: "source",
      header: "Source",
      sortValue: (r) => r.source,
      cell: (r) =>
        r.source === "Custom" ? <Badge tone="warn">Custom</Badge> : <Badge>Built-in</Badge>,
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (r) =>
        r.index === undefined ? (
          <span className="text-micro text-ink-faint">read-only</span>
        ) : (
          <Button
            size="icon"
            variant="ghost"
            aria-label={`Remove rule ${r.prefix}`}
            onClick={() => remove(r.index as number)}
          >
            <X aria-hidden />
          </Button>
        ),
    },
  ];

  return (
    <div className="grid gap-4">
      <Panel>
        <PanelHeader
          title="Scope policy rules"
          description="Map an endpoint prefix to the scope a key needs. Custom rules override the built-in defaults. Changes apply within 30 seconds."
        />
        <form
          className="grid gap-3 border-b border-hairline p-4 sm:grid-cols-[1fr_1fr_auto] sm:items-end"
          onSubmit={(e) => {
            e.preventDefault();
            add();
          }}
          noValidate
        >
          <Field label="Endpoint prefix" error={errors.prefix}>
            {(p) => (
              <Input
                {...p}
                className="readout"
                placeholder="/v2/custom/endpoint"
                value={prefix}
                onChange={(e) => setPrefix(e.target.value)}
                autoComplete="off"
              />
            )}
          </Field>
          <Field
            label="Required scope"
            hint={ctx.scope_options.find((o) => o.value === scope)?.help}
            error={errors.scope}
          >
            {(p) => (
              <Select {...p} value={scope} onChange={(e) => setScope(e.target.value)}>
                <option value="">Select a scope</option>
                {ctx.scope_options.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.value}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Button type="submit" variant="primary" loading={save.isPending}>
            <Plus aria-hidden />
            Add rule
          </Button>
        </form>
        <DataTable
          caption="Scope policy rules"
          rows={rows}
          columns={columns}
          rowKey={(r) => `${r.source}-${r.prefix}`}
          initialSort={{ id: "prefix" }}
          empty={<EmptyState title="No rules">Add a prefix and the scope it needs.</EmptyState>}
        />
      </Panel>
    </div>
  );
}
