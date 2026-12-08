"use client";

import { RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/mg/primitives";
import { useAction } from "@/lib/api/actions";
import { useI18n } from "@/lib/i18n";
import { useSession } from "@/lib/session";

/** MG-146: plant een volledige bibliotheeksynchronisatie in voor één instantie. */
export function FullSyncButton({ instanceId }: { instanceId: string }) {
  const { t } = useI18n();
  const { can } = useSession();
  const { run, pending } = useAction();
  const [queued, setQueued] = useState(false);
  useEffect(() => {
    if (!queued) return;
    const timer = setTimeout(() => setQueued(false), 15000);
    return () => clearTimeout(timer);
  }, [queued]);
  const key = `fullsync-${instanceId}`;
  const start = async () => {
    const ok = await run(key, "post", `/library/sync?instance_id=${encodeURIComponent(instanceId)}&full=true`, {}, t("instancesPage.fullSyncQueued"));
    if (ok !== undefined) setQueued(true);
  };
  return (
    <Button size="sm" icon={RefreshCw} title={t("instancesPage.fullSyncHint")} disabled={!can("operator") || queued} pending={pending === key} onClick={() => void start()}>
      {queued ? t("instancesPage.fullSyncQueued") : t("instancesPage.fullSync")}
    </Button>
  );
}
