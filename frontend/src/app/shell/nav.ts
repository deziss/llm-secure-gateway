import {
  Activity,
  ArrowLeftRight,
  Bell,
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
  type LucideIcon,
  MessageSquare,
  Network,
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
}

export interface NavGroup {
  label?: string;
  items: NavItem[];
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
        cap: "observability",
      },
      {
        label: "Infrastructure",
        icon: Cpu,
        to: "/observe/infrastructure",
        minRole: "manager",
        cap: "observability",
      },
      {
        label: "Traces",
        icon: Activity,
        to: "/observe/traces",
        minRole: "manager",
        cap: "observability",
      },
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
      { label: "Data sources", icon: Database, to: "/data-sources", minRole: "manager" },
      { label: "Users", icon: Users, to: "/users", minRole: "manager" },
      { label: "Audit history", icon: History, to: "/audit", minRole: "manager" },
      { label: "Settings", icon: Settings, to: "/settings", minRole: "manager" },
    ],
  },
];

export const BrandIcon = Boxes;
