import {
  Activity,
  AppWindow,
  ArrowLeftRight,
  Bell,
  BookOpen,
  Boxes,
  ChartLine,
  Columns2,
  Cpu,
  Database,
  DollarSign,
  FileBarChart,
  FlaskConical,
  FolderKey,
  History,
  Layers,
  Link2,
  type LucideIcon,
  MessageSquare,
  Network,
  Plug,
  Server,
  Settings,
  Users,
} from "lucide-react";
import type { Role } from "@/features/session/api";

export interface NavItem {
  label: string;
  icon: LucideIcon;
  /** Route inside the app (relative to /app). */
  to: string;
  minRole?: Role;
  cap?: string;
  /** Capability the page needs in full; the item stays visible without it, tagged "Pro". */
  proCap?: string;
}

export interface NavGroup {
  label?: string;
  items: NavItem[];
  /** Render the group header as a collapsible dropdown in the sidebar. */
  collapsible?: boolean;
  /** Hide this group in the mobile navigation drawer (< lg). */
  desktopOnly?: boolean;
}

export const NAV: NavGroup[] = [
  {
    items: [
      { label: "Dashboard", icon: ChartLine, to: "/" },
      { label: "Model servers", icon: Server, to: "/servers", minRole: "manager" },
      {
        label: "Projects & keys",
        icon: FolderKey,
        to: "/projects",
        minRole: "developer",
        cap: "projects",
      },
      { label: "Spend", icon: DollarSign, to: "/spend", minRole: "manager" },
      { label: "Aliases", icon: ArrowLeftRight, to: "/aliases", minRole: "manager" },
      { label: "MCP servers", icon: Plug, to: "/mcp-servers", minRole: "manager" },
      { label: "MCP clients", icon: AppWindow, to: "/mcp-clients", minRole: "manager" },
      { label: "Connected apps", icon: Link2, to: "/connected-apps" },
    ],
  },
  {
    label: "Observe",
    items: [
      {
        label: "Models",
        icon: Boxes,
        to: "/observe/models",
        minRole: "manager",
        cap: "observability_live",
      },
      {
        label: "Infrastructure",
        icon: Cpu,
        to: "/observe/infrastructure",
        minRole: "manager",
        cap: "observability_live",
      },
      {
        label: "Traces",
        icon: Activity,
        to: "/observe/traces",
        minRole: "manager",
        cap: "observability_live",
        proCap: "observability",
      },
      { label: "Context", icon: Layers, to: "/observe/context", minRole: "manager" },
      { label: "Reports", icon: FileBarChart, to: "/reports", minRole: "manager" },
      {
        label: "Alerts",
        icon: Bell,
        to: "/observe/alerts",
        minRole: "admin",
        cap: "alert_center",
      },
    ],
  },
  {
    label: "Playgrounds",
    collapsible: true,
    items: [
      { label: "API tester", icon: FlaskConical, to: "/playground" },
      { label: "Chat", icon: MessageSquare, to: "/playground/chat" },
      { label: "Embeddings", icon: Network, to: "/playground/embed" },
      { label: "Compare models", icon: Columns2, to: "/playground/compare" },
    ],
  },
  {
    label: "System",
    items: [
      { label: "Conman", icon: Boxes, to: "/conman", minRole: "manager" },
      { label: "Data sources", icon: Database, to: "/data-sources", minRole: "manager" },
      { label: "Users", icon: Users, to: "/users", minRole: "manager" },
      { label: "Audit history", icon: History, to: "/audit", minRole: "manager" },
      { label: "Settings", icon: Settings, to: "/settings", minRole: "manager" },
    ],
  },
  {
    label: "Resources",
    desktopOnly: true,
    items: [{ label: "Docs & guides", icon: BookOpen, to: "/guides" }],
  },
];

export const BrandIcon = Boxes;
