import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { serversQuery } from "@/features/servers/api";
import { api } from "@/lib/api";
import { fmtNumber } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import {
  type ModelPricing,
  type ModelSpend,
  modelSpendQuery,
  type OwnerSpend,
  ownerSpendQuery,
  pricingQuery,
  spendKeys,
} from "./api";
import { fmt4, fmtRate, fmtTokens } from "./logic";
import { PricingDialog } from "./pricing-dialog";

function Kpis({ owners }: { owners: OwnerSpend[] }) {
  const total = owners.reduce((a, r) => a + r.total_cost, 0);
  const input = owners.reduce((a, r) => a + r.total_input_tokens, 0);
  const output = owners.reduce((a, r) => a + r.total_output_tokens, 0);
  const requests = owners.reduce((a, r) => a + r.request_count, 0);
  return (
    <dl className="grid grid-cols-2 gap-4 rounded-panel bg-raised p-4 sm:grid-cols-4">
      <Stat label="Spend this month" value={fmt4(total)} />
      <Stat label="Input tokens" value={fmtTokens(input)} sub={fmtNumber(input)} />
      <Stat label="Output tokens" value={fmtTokens(output)} sub={fmtNumber(output)} />
      <Stat label="Invocations" value={fmtNumber(requests)} />
    </dl>
  );
}

export function SpendPage() {
  const qc = useQueryClient();
  const owners = useQuery(ownerSpendQuery);
  const models = useQuery(modelSpendQuery);
  const pricing = useQuery(pricingQuery);
  const servers = useQuery(serversQuery);
  const confirm = useConfirm();
  const [dialog, setDialog] = useState<{ open: boolean; editing?: ModelPricing; n: number }>({
    open: false,
    n: 0,
  });
  const [modelProviderFilter, setModelProviderFilter] = useState("");
  const [pricingProviderFilter, setPricingProviderFilter] = useState("");
  const [pricingSourceFilter, setPricingSourceFilter] = useState("");

  const modelProviders = useMemo(
    () => Array.from(new Set((models.data ?? []).map((m) => m.provider))).sort(),
    [models.data],
  );
  const pricingProviders = useMemo(
    () => Array.from(new Set((pricing.data ?? []).map((p) => p.provider))).sort(),
    [pricing.data],
  );

  const filteredModels = useMemo(
    () =>
      models.data?.filter((m) => {
        if (modelProviderFilter && m.provider !== modelProviderFilter) return false;
        return true;
      }),
    [models.data, modelProviderFilter],
  );

  const filteredPricing = useMemo(
    () =>
      pricing.data?.filter((p) => {
        if (pricingProviderFilter && p.provider !== pricingProviderFilter) return false;
        if (pricingSourceFilter === "provider_catalog" && p.source !== "provider_catalog")
          return false;
        if (pricingSourceFilter === "manual" && p.source === "provider_catalog") return false;
        return true;
      }),
    [pricing.data, pricingProviderFilter, pricingSourceFilter],
  );

  const remove = useApiMutation((id: number) => api(`/admin/pricing/${id}`, { method: "DELETE" }), {
    success: "Rate deleted",
    invalidate: [spendKeys.pricing],
  });

  const sync = useApiMutation(
    () => api<{ count: number }>("/admin/pricing/sync-catalog", { method: "POST", body: {} }),
    {
      onSuccess: (r) => {
        void qc.invalidateQueries({ queryKey: spendKeys.pricing });
        void qc.invalidateQueries({ queryKey: spendKeys.models });
        toast.success(`Synced ${r.count} rates from the provider catalog`);
      },
    },
  );

  const onDelete = async (p: ModelPricing) => {
    const ok = await confirm({
      title: `Delete the rate for ${p.model}?`,
      body: `Spend for ${p.model} will be priced at the catalog rate, or not at all, until a new rate is saved.`,
      confirmLabel: "Delete rate",
      danger: true,
    });
    if (ok) remove.mutate(p.id);
  };

  const ownerColumns: Column<OwnerSpend>[] = [
    {
      id: "owner",
      header: "Project",
      sortValue: (r) => r.owner_id,
      cell: (r) => <span className="readout">{r.owner_id}</span>,
    },
    {
      id: "requests",
      header: "Requests",
      align: "right",
      sortValue: (r) => r.request_count,
      cell: (r) => <span className="readout">{fmtNumber(r.request_count)}</span>,
    },
    {
      id: "input",
      header: "Input",
      align: "right",
      sortValue: (r) => r.total_input_tokens,
      cell: (r) => <span className="readout">{fmtTokens(r.total_input_tokens)}</span>,
    },
    {
      id: "output",
      header: "Output",
      align: "right",
      sortValue: (r) => r.total_output_tokens,
      cell: (r) => <span className="readout">{fmtTokens(r.total_output_tokens)}</span>,
    },
    {
      id: "cost",
      header: "Total cost",
      align: "right",
      sortValue: (r) => r.total_cost,
      cell: (r) => <span className="readout font-semibold">{fmt4(r.total_cost)}</span>,
    },
  ];

  const modelColumns: Column<ModelSpend>[] = [
    {
      id: "model",
      header: "Model",
      sortValue: (r) => r.model,
      cell: (r) => <span className="readout">{r.model}</span>,
    },
    {
      id: "provider",
      header: "Provider",
      sortValue: (r) => r.provider,
      cell: (r) => <Badge>{r.provider}</Badge>,
    },
    {
      id: "requests",
      header: "Requests",
      align: "right",
      sortValue: (r) => r.request_count,
      cell: (r) => <span className="readout">{fmtNumber(r.request_count)}</span>,
    },
    {
      id: "cost",
      header: "Total cost",
      align: "right",
      sortValue: (r) => r.total_cost,
      cell: (r) => <span className="readout font-semibold">{fmt4(r.total_cost)}</span>,
    },
  ];

  const pricingColumns: Column<ModelPricing>[] = [
    {
      id: "model",
      header: "Model",
      sortValue: (p) => p.model,
      cell: (p) => <span className="readout">{p.model}</span>,
    },
    {
      id: "provider",
      header: "Provider",
      sortValue: (p) => p.provider,
      cell: (p) => <Badge>{p.provider}</Badge>,
    },
    {
      id: "input",
      header: "Input / 1M",
      align: "right",
      sortValue: (p) => p.input_cost_per_1m,
      cell: (p) => <span className="readout">{fmtRate(p.input_cost_per_1m)}</span>,
    },
    {
      id: "output",
      header: "Output / 1M",
      align: "right",
      sortValue: (p) => p.output_cost_per_1m,
      cell: (p) => <span className="readout">{fmtRate(p.output_cost_per_1m)}</span>,
    },
    {
      id: "cached",
      header: "Cached input / 1M",
      align: "right",
      className: "hidden md:table-cell",
      sortValue: (p) => p.cached_input_cost_per_1m,
      cell: (p) => <span className="readout">{fmtRate(p.cached_input_cost_per_1m)}</span>,
    },
    {
      id: "source",
      header: "Source",
      sortValue: (p) => p.source,
      cell: (p) =>
        p.source === "provider_catalog" ? (
          <Badge tone="accent">Catalog</Badge>
        ) : (
          <Badge>Manual</Badge>
        ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (p) => (
        <RowActions
          actions={[
            {
              icon: Pencil,
              label: `Edit rate for ${p.model}`,
              onClick: () => setDialog((d) => ({ open: true, editing: p, n: d.n + 1 })),
            },
            {
              icon: Trash2,
              label: `Delete rate for ${p.model}`,
              tone: "danger",
              onClick: () => void onDelete(p),
            },
          ]}
        />
      ),
    },
  ];

  const ownerRows = owners.data;

  return (
    <Page>
      <PageHeader
        title="Spend"
        description="What the gateway spent this month, by project and by model, and the token rates used to price it."
        actions={
          <Button
            variant="secondary"
            onClick={() => void qc.invalidateQueries({ queryKey: ["spend"] })}
          >
            <RefreshCw aria-hidden />
            Refresh spend
          </Button>
        }
      />

      {owners.isPending ? (
        <div className="grid grid-cols-2 gap-4 rounded-panel bg-raised p-4 sm:grid-cols-4">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-12" />
          ))}
        </div>
      ) : owners.isError ? (
        <p className="rounded-panel bg-raised p-4 text-sm">
          Couldn't load spend. {owners.error instanceof Error ? owners.error.message : ""}
        </p>
      ) : (
        <Kpis owners={owners.data} />
      )}

      <Panel>
        <PanelHeader
          title="Spend by project"
          description="Requests and cost per owner this calendar month."
        />
        <DataTable
          caption="Spend by project"
          rows={ownerRows}
          columns={ownerColumns}
          rowKey={(r) => r.owner_id}
          loading={owners.isPending}
          searchText={(r) => r.owner_id}
          searchLabel="Filter projects"
          initialSort={{ id: "cost", desc: true }}
          empty={
            <EmptyState title="No spend recorded this month">
              Spend appears here once requests are served with a priced model. Check the rates below
              if a model shows zero.
            </EmptyState>
          }
        />
      </Panel>

      <Panel>
        <PanelHeader
          title="Spend by model"
          description="Requests and cost per model, across projects."
        />
        <DataTable
          caption="Spend by model"
          rows={filteredModels}
          columns={modelColumns}
          rowKey={(r) => `${r.provider}/${r.model}`}
          loading={models.isPending}
          searchText={(r) => `${r.model} ${r.provider}`}
          searchLabel="Filter models"
          toolbar={
            <Select
              aria-label="Filter model spend by provider"
              className="h-8 w-auto text-xs"
              value={modelProviderFilter}
              onChange={(e) => setModelProviderFilter(e.target.value)}
            >
              <option value="">All providers</option>
              {modelProviders.map((prov) => (
                <option key={prov} value={prov}>
                  {prov}
                </option>
              ))}
            </Select>
          }
          initialSort={{ id: "cost", desc: true }}
          empty={
            modelProviderFilter ? (
              "No model spend matches the selected provider."
            ) : (
              <EmptyState title="No model spend this month">
                Nothing has been priced yet.
              </EmptyState>
            )
          }
        />
      </Panel>

      <Panel>
        <PanelHeader
          title="Token rates"
          description="USD per 1,000,000 tokens. Manual rates win over the provider catalog for the same model and provider."
          actions={
            <>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => sync.mutate(undefined)}
                loading={sync.isPending}
              >
                Sync catalog
              </Button>
              <Button
                size="sm"
                variant="primary"
                onClick={() => setDialog((d) => ({ open: true, n: d.n + 1 }))}
              >
                <Plus aria-hidden />
                Add or override rate
              </Button>
            </>
          }
        />
        {pricing.isError ? (
          <p className="p-4 text-sm">
            Couldn't load rates. {pricing.error instanceof Error ? pricing.error.message : ""}
          </p>
        ) : (
          <DataTable
            caption="Token rates"
            rows={filteredPricing}
            columns={pricingColumns}
            rowKey={(p) => String(p.id)}
            loading={pricing.isPending}
            searchText={(p) => `${p.model} ${p.provider}`}
            searchLabel="Filter rates"
            toolbar={
              <>
                <Select
                  aria-label="Filter rates by provider"
                  className="h-8 w-auto text-xs"
                  value={pricingProviderFilter}
                  onChange={(e) => setPricingProviderFilter(e.target.value)}
                >
                  <option value="">All providers</option>
                  {pricingProviders.map((prov) => (
                    <option key={prov} value={prov}>
                      {prov}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter rates by source"
                  className="h-8 w-auto text-xs"
                  value={pricingSourceFilter}
                  onChange={(e) => setPricingSourceFilter(e.target.value)}
                >
                  <option value="">All sources</option>
                  <option value="provider_catalog">Catalog</option>
                  <option value="manual">Manual</option>
                </Select>
              </>
            }
            initialSort={{ id: "model" }}
            empty={
              pricingProviderFilter || pricingSourceFilter ? (
                "No token rates match the selected filters."
              ) : (
                <EmptyState
                  title="No rates yet"
                  action={
                    <Button variant="secondary" onClick={() => sync.mutate(undefined)}>
                      Sync catalog
                    </Button>
                  }
                >
                  Sync the provider catalog for list prices, or add a rate for a model the catalog
                  does not know.
                </EmptyState>
              )
            }
          />
        )}
      </Panel>

      <PricingDialog
        key={`pricing-${dialog.n}`}
        open={dialog.open}
        editing={dialog.editing}
        servers={servers.data ?? []}
        onOpenChange={(o) => !o && setDialog((d) => ({ ...d, open: false }))}
      />
    </Page>
  );
}
