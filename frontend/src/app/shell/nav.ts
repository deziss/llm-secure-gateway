import {
  Activity,
  ArrowLeftRight,
  Boxes,
  ChartLine,
  Columns2,
  DollarSign,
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
      {
        label: "Observability",
        icon: Activity,
        to: "/observability",
        minRole: "manager",
        cap: "observability",
      },
      { label: "Users", icon: Users, to: "/users", minRole: "manager" },
      { label: "Audit history", icon: History, to: "/audit", minRole: "manager" },
      { label: "Settings", icon: Settings, to: "/settings", minRole: "manager" },
    ],
  },
];

export const BrandIcon = Boxes;
