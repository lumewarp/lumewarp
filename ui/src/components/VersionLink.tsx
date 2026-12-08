import { ExternalLink } from "lucide-react";

import { releaseUrl } from "@/lib/docs";
import { cn } from "@/lib/utils";

/** External link to the running version's GitHub release notes. Hidden when version is unknown. */
export function VersionLink({
  version,
  label,
  className,
  testId,
}: {
  version: string | undefined;
  label?: string;
  className?: string;
  testId?: string;
}) {
  if (!version) return null;
  const text = label ?? `v${version}`;
  return (
    <a
      href={releaseUrl(version)}
      target="_blank"
      rel="noopener noreferrer"
      data-testid={testId}
      className={cn(
        "inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors hover:text-foreground",
        className,
      )}
    >
      <span>{text}</span>
      <ExternalLink className="size-3 shrink-0" aria-hidden="true" />
    </a>
  );
}
