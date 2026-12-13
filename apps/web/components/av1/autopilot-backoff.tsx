"use client";

import { RotateCcw } from "lucide-react";
import { useState } from "react";

import { folderOf } from "@/components/av1/use-encoder";
import { Button, Card, InlineState, StatusChip } from "@/components/mg/primitives";
import { useToast } from "@/components/mg/toast";
import { api } from "@/lib/api/client";
import type { AutopilotBackoff, AutopilotBackoffItem, AutopilotRequeueResult } from "@/lib/api/contracts";
import { useResource } from "@/lib/api/hooks";
import { useI18n } from "@/lib/i18n";
import { useSession } from "@/lib/session";

/** Bestanden die de AV1-autopilot (nog) niet aanbiedt: wacht op backoff of definitief afgekeurd.
 *  Zelfde bron als de autopilot zelf; "Opnieuw aanbieden" wist backoff en afkeuring. */
export function AutopilotBackoffCard() {
  const { t, num, dateTime } = useI18n();
  const { can } = useSession();
  const toast = useToast();
  const res = useResource<AutopilotBackoff>("/encoding/autopilot/backoff", undefined, 60_000, { liveSlowdown: true });
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [pending, setPending] = useState<string | null>(null);
  const data = res.data;
  if (!data && res.error) {
    return (
      <Card title={t("av1.backoff.title")} id="autopilot-backoff">
        <InlineState tone="unknown" role="alert">{t("av1.backoff.loadError", { message: res.error.message })}</InlineState>
      </Card>
    );
  }
  if (!data || data.total === 0) return null;
  // één actie tegelijk: elke knop en keuze is vergrendeld zolang er een verzoek loopt (N5)
  const busy = pending !== null;
  const operator = can("operator");
  const rows = data.items;
  const allChosen = rows.length > 0 && rows.every((i) => selected.has(i.path));

  const requeue = async (key: string, paths: string[]) => {
    setPending(key);
    try {
      const r = await api.post<AutopilotRequeueResult>("/encoding/autopilot/requeue", { paths, run_now: true });
      toast.push(r.skipped.length ? "info" : "success", t("av1.backoff.requeued", { count: r.requeued, skipped: r.skipped.length }),
        r.skipped.length ? r.skipped.map((s) => `${s.path}: ${s.reason_nl}`).join("\n") : undefined);
      setSelected(new Set());
      await res.reload();
    } catch (e) {
      toast.push("danger", t("av1.failed", { message: e instanceof Error ? e.message : String(e) }));
    } finally {
      setPending(null);
    }
  };
  const toggle = (path: string) => setSelected((old) => { const n = new Set(old); if (n.has(path)) n.delete(path); else n.add(path); return n; });
  const chip = (i: AutopilotBackoffItem) => i.permanent
    ? <StatusChip tone="danger" icon={null}>{t("av1.backoff.permanent")}</StatusChip>
    : <StatusChip tone="warning" icon={null}>{i.disposition === "onleesbaar" ? t("av1.backoff.unreadable") : t("av1.backoff.waiting")}</StatusChip>;

  return (
    <Card title={t("av1.backoff.title")} flush collapsible="av1.backoff" count={data.total} id="autopilot-backoff"
      sub={<>
        {data.waiting ? t("av1.backoff.waitingUntil", { count: num(data.waiting), when: dateTime(data.earliest_retry_after) }) : null}
        {data.waiting && data.permanent ? " · " : null}
        {data.permanent ? t("av1.backoff.permanentCount", { count: num(data.permanent) }) : null}
        {data.unreadable ? ` · ${t("av1.backoff.unreadableCount", { count: num(data.unreadable) })}` : null}
      </>}>
      {selected.size && operator ? (
        <div className="bulkbar" role="toolbar" aria-label={t("av1.queue.selected", { count: selected.size })}>
          <strong>{t("av1.queue.selected", { count: selected.size })}</strong>
          <Button size="sm" icon={RotateCcw} pending={pending === "bulk"} disabled={busy} onClick={() => void requeue("bulk", [...selected])}>{t("av1.backoff.requeueMany", { count: selected.size })}</Button>
        </div>
      ) : null}
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th style={{ width: 52 }}>{operator ? <label className="check-hit"><input type="checkbox" className="check" aria-label={t("av1.queue.selectAll")} disabled={busy} checked={allChosen} onChange={() => setSelected(allChosen ? new Set() : new Set(rows.map((i) => i.path)))} /></label> : null}</th>
              <th>{t("av1.queue.file")}</th>
              <th className="hide-md">{t("av1.queue.reason")}</th>
              <th className="num hide-md">{t("av1.backoff.attempts")}</th>
              <th className="hide-md">{t("av1.backoff.retryAfter")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {rows.map((i) => (
              <tr key={i.path} aria-selected={selected.has(i.path)}>
                <td>{operator ? <label className="check-hit"><input type="checkbox" className="check" aria-label={t("av1.backoff.select", { title: i.title })} disabled={busy} checked={selected.has(i.path)} onChange={() => toggle(i.path)} /></label> : null}</td>
                <td><div className="cell-file"><strong title={i.path}>{i.title}</strong><span title={folderOf(i.path)}>{folderOf(i.path)}</span><div className="show-md" style={{ marginTop: 6 }}>{chip(i)} <span className="t-3" style={{ fontSize: 14 }}>{i.reason_nl}</span></div></div></td>
                <td className="hide-md" style={{ maxWidth: 420 }}><div className="stack-sm" style={{ gap: 4 }}>{chip(i)}<span className="t-2" style={{ fontSize: 14 }} title={i.code}>{i.reason_nl}</span></div></td>
                <td className="num hide-md">{num(i.attempts)}</td>
                <td className="hide-md">{i.permanent ? t("av1.backoff.never") : dateTime(i.retry_after)}</td>
                <td>{operator ? <Button size="sm" variant="ghost" icon={RotateCcw} pending={pending === i.path} disabled={busy} onClick={() => void requeue(i.path, [i.path])}>{t("av1.backoff.requeue")}</Button> : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {data.truncated ? <div className="card-body t-3" style={{ fontSize: 14 }}>{t("av1.backoff.truncated", { shown: num(rows.length), total: num(data.total) })}</div> : null}
    </Card>
  );
}
