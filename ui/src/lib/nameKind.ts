import { BotIcon, BoxesIcon, CableIcon, CornerDownRightIcon, LayersIcon, RouteIcon, type LucideIcon } from "lucide-react";

/** What a name refers to; every place that shows one draws the same icon for its kind. */
export type NameKind = "model" | "alias" | "router" | "group" | "mcp" | "agent";

export const NAME_ICON: Record<NameKind, LucideIcon> = {
  model: BoxesIcon,
  alias: CornerDownRightIcon,
  router: RouteIcon,
  group: LayersIcon,
  mcp: CableIcon,
  agent: BotIcon,
};
