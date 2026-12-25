import { useQuery } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { AliasDialog, ChainDialog } from "./alias-dialogs";
import {
  aliasesQuery,
  aliasKeys,
  chainsQuery,
  type FallbackChain,
  type ModelAlias,
  serverOptionsQuery,
} from "./api";
import { OptimizerPanel } from "./optimizer-panel";

export function AliasesPage() {
  const aliases = useQuery(aliasesQuery);
  const chains = useQuery(chainsQuery);
  const servers = useQuery(serverOptionsQuery);
  const confirm = useConfirm();
  const [aliasOpen, setAliasOpen] = useState(0);
  const [chainOpen, setChainOpen] = useState(0);
  const [dialog, setDialog] = useState<"alias" | "chain" | null>(null);
  const [aliasServerFilter, setAliasServerFilter] = useState("");
  const [aliasRoutingFilter, setAliasRoutingFilter] = useState("");
  const [chainServerFilter, setChainServerFilter] = useState("");

  const aliasServers = useMemo(
    () => Array.from(new Set((aliases.data ?? []).map((a) => a.backend_name))).sort(),
    [aliases.data],
  );
  const chainServers = useMemo(
    () =>
      Array.from(
        new Set((chains.data ?? []).flatMap((c) => c.targets.map((t) => t.backend_name))),
      ).sort(),
    [chains.data],
  );

  const filteredAliases = useMemo(
    () =>
      aliases.data?.filter((a) => {
        if (aliasServerFilter && a.backend_name !== aliasServerFilter) return false;
        if (aliasRoutingFilter === "direct" && a.fallback_chain_id != null) return false;
        if (aliasRoutingFilter === "chain" && a.fallback_chain_id == null) return false;
        return true;
      }),
    [aliases.data, aliasServerFilter, aliasRoutingFilter],
  );

  const filteredChains = useMemo(
    () =>
      chains.data?.filter((c) => {
        if (chainServerFilter && !c.targets.some((t) => t.backend_name === chainServerFilter))
          return false;
        return true;
      }),
    [chains.data, chainServerFilter],
  );

  const chainById = new Map((chains.data ?? []).map((c) => [c.id, c]));

  const removeAlias = useApiMutation(
    (name: string) => api(`/admin/aliases/${encodeURIComponent(name)}`, { method: "DELETE" }),
    {
      success: (_r, name) => `Alias '${name}' deleted`,
      invalidate: [aliasKeys.aliases],
    },
  );
  const removeChain = useApiMutation(
    (id: number) => api(`/admin/fallback-chains/${id}`, { method: "DELETE" }),
    {
      success: "Chain deleted",
      invalidate: [aliasKeys.chains, aliasKeys.aliases],
    },
  );

  const onDeleteAlias = async (a: ModelAlias) => {
    if (
      await confirm({
        title: `Delete alias ${a.alias}?`,
        body: "Clients sending this name get an error until it is added back.",
        confirmLabel: "Delete alias",
        danger: true,
      })
    ) {
      removeAlias.mutate(a.alias);
    }
  };
  const onDeleteChain = async (c: FallbackChain) => {
    if (
      await confirm({
        title: `Delete chain #${c.id} ${c.name}?`,
        body: "Aliases that use this chain lose their fallback.",
        confirmLabel: "Delete chain",
        danger: true,
      })
    ) {
      removeChain.mutate(c.id);
    }
  };

  const aliasColumns: Column<ModelAlias>[] = [
    {
      id: "alias",
      header: "Virtual alias",
      sortValue: (a) => a.alias,
      cell: (a) => <span className="readout font-semibold">{a.alias}</span>,
    },
    {
      id: "server",
      header: "Target server",
      sortValue: (a) => a.backend_name,
      cell: (a) => a.backend_name,
    },
    {
      id: "model",
      header: "Real model",
      sortValue: (a) => a.model_name,
      cell: (a) => <span className="readout">{a.model_name}</span>,
    },
    {
      id: "chain",
      header: "Fallback chain",
      sortValue: (a) => a.fallback_chain_id ?? 0,
      cell: (a) => {
        if (a.fallback_chain_id == null) return <span className="text-ink-faint">None</span>;
        const c = chainById.get(a.fallback_chain_id);
        return (
          <Badge tone="accent">{`Chain #${a.fallback_chain_id}${c ? ` ${c.name}` : ""}`}</Badge>
        );
      },
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (a) => (
        <RowActions
          actions={[
            {
              icon: Trash2,
              label: `Delete alias ${a.alias}`,
              tone: "danger",
              onClick: () => void onDeleteAlias(a),
            },
          ]}
        />
      ),
    },
  ];

  const chainColumns: Column<FallbackChain>[] = [
    {
      id: "id",
      header: "Chain ID",
      sortValue: (c) => c.id,
      cell: (c) => <span className="readout">#{c.id}</span>,
    },
    {
      id: "name",
      header: "Name",
      sortValue: (c) => c.name,
      cell: (c) => <span className="font-semibold text-ink">{c.name}</span>,
    },
    {
      id: "targets",
      header: "Targets",
      sortValue: (c) => c.targets.length,
      cell: (c) => (
        <ol className="grid gap-1">
          {c.targets.map((t, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: read-only list, order is the priority
            <li key={`${c.id}-${i}`} className="flex flex-wrap items-center gap-2 text-sm">
              <span className="readout text-ink-faint">{i + 1}.</span>
              <span>{t.backend_name}</span>
              <span className="readout text-ink-muted">{t.model}</span>
              {t.translate && <Badge tone="warn">Translates</Badge>}
            </li>
          ))}
        </ol>
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (c) => (
        <RowActions
          actions={[
            {
              icon: Trash2,
              label: `Delete chain ${c.name}`,
              tone: "danger",
              onClick: () => void onDeleteChain(c),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <Page>
      <PageHeader
        title="Aliases"
        description="Virtual model names and the fallback chains that back them. Create or delete here; to change one, delete and add it again."
        actions={
          <>
            <Button
              variant="secondary"
              onClick={() => {
                setChainOpen((n) => n + 1);
                setDialog("chain");
              }}
            >
              New fallback chain
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                setAliasOpen((n) => n + 1);
                setDialog("alias");
              }}
            >
              <Plus aria-hidden />
              Add alias
            </Button>
          </>
        }
      />

      <Panel>
        <PanelHeader
          title="Aliases"
          description="Clients send the virtual name; the gateway routes to the real model."
        />
        {aliases.isError ? (
          <p className="p-4 text-sm text-ink">
            Couldn't load aliases. {aliases.error instanceof Error ? aliases.error.message : ""}
          </p>
        ) : aliases.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="Aliases"
            rows={filteredAliases}
            columns={aliasColumns}
            rowKey={(a) => a.alias}
            searchText={(a) => `${a.alias} ${a.backend_name} ${a.model_name}`}
            searchLabel="Filter aliases"
            toolbar={
              <>
                <Select
                  aria-label="Filter aliases by target server"
                  className="h-8 w-auto text-xs"
                  value={aliasServerFilter}
                  onChange={(e) => setAliasServerFilter(e.target.value)}
                >
                  <option value="">All servers</option>
                  {aliasServers.map((s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter aliases by routing"
                  className="h-8 w-auto text-xs"
                  value={aliasRoutingFilter}
                  onChange={(e) => setAliasRoutingFilter(e.target.value)}
                >
                  <option value="">All routing</option>
                  <option value="direct">Direct</option>
                  <option value="chain">With chain</option>
                </Select>
              </>
            }
            initialSort={{ id: "alias" }}
            empty={
              aliasServerFilter || aliasRoutingFilter ? (
                "No aliases match the selected filters."
              ) : (
                <EmptyState
                  title="No aliases yet"
                  action={
                    <Button
                      variant="primary"
                      onClick={() => {
                        setAliasOpen((n) => n + 1);
                        setDialog("alias");
                      }}
                    >
                      Add alias
                    </Button>
                  }
                >
                  An alias lets clients use a short name such as smart-model. Add one after a model
                  server has synced its models.
                </EmptyState>
              )
            }
          />
        )}
      </Panel>

      <OptimizerPanel servers={servers.data ?? []} />

      <Panel>
        <PanelHeader
          title="Fallback chains"
          description="Ordered targets tried when the first one returns 429 or 5xx."
        />
        {chains.isError ? (
          <p className="p-4 text-sm text-ink">
            Couldn't load fallback chains.{" "}
            {chains.error instanceof Error ? chains.error.message : ""}
          </p>
        ) : chains.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="Fallback chains"
            rows={filteredChains}
            columns={chainColumns}
            rowKey={(c) => String(c.id)}
            searchText={(c) =>
              `${c.name} ${c.targets.map((t) => `${t.backend_name} ${t.model}`).join(" ")}`
            }
            searchLabel="Filter chains"
            toolbar={
              <Select
                aria-label="Filter chains by target server"
                className="h-8 w-auto text-xs"
                value={chainServerFilter}
                onChange={(e) => setChainServerFilter(e.target.value)}
              >
                <option value="">All servers</option>
                {chainServers.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </Select>
            }
            initialSort={{ id: "id" }}
            empty={
              chainServerFilter ? (
                "No fallback chains match the selected server."
              ) : (
                <EmptyState
                  title="No fallback chains yet"
                  action={
                    <Button
                      variant="secondary"
                      onClick={() => {
                        setChainOpen((n) => n + 1);
                        setDialog("chain");
                      }}
                    >
                      New fallback chain
                    </Button>
                  }
                >
                  A chain lists backup servers in order. Attach one to an alias so requests reroute
                  when the first target fails.
                </EmptyState>
              )
            }
          />
        )}
      </Panel>

      <AliasDialog
        key={`alias-${aliasOpen}`}
        open={dialog === "alias"}
        onOpenChange={(o) => !o && setDialog(null)}
        servers={servers.data ?? []}
        chains={chains.data ?? []}
      />
      <ChainDialog
        key={`chain-${chainOpen}`}
        open={dialog === "chain"}
        onOpenChange={(o) => !o && setDialog(null)}
        servers={servers.data ?? []}
      />
    </Page>
  );
}
