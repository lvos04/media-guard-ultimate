"use client";

import { AudioLines, RefreshCw, Wrench } from "lucide-react";
import { useState } from "react";

import { DangerDialog } from "@/components/mg/domain";
import { Button, Card, InlineState, StatusChip, type Tone } from "@/components/mg/primitives";
import { useAction } from "@/lib/api/actions";
import { useResource } from "@/lib/api/hooks";
import { useCoreEvents } from "@/lib/events";
import { useI18n } from "@/lib/i18n";
import type { MessageKey } from "@/lib/i18n/messages";
import { useSession } from "@/lib/session";

export interface InterleaveItem {
  id: number;
  pad: string;
  status: "nieuw" | "ok" | "afwijkend" | "onbeslist" | "ontbrekend";
  max_offset_s: number | null;
  toelichting: string | null;
  herstel_status: "wachtend" | "bezig" | "hersteld" | "mislukt" | null;
  herstel_fout: string | null;
  ernst?: "ernstig" | "licht" | null;
}

interface JobView { id: number; status: string; progress: number | null; error: string | null; active: boolean }

export interface InterleaveOverview {
  telling: Record<string, number>;
  totaal: number;
  gescand: number;
  te_herstellen: number;
  scan: JobView | null;
  herstel: JobView | null;
  items: InterleaveItem[];
}

/** Toon en tekst per bestand: de hersteltoestand gaat voor de controle-uitkomst. */
export function itemState(i: InterleaveItem): { tone: Tone; key: MessageKey } {
  switch (i.herstel_status) {
    case "bezig": return { tone: "info", key: "interleave.state.repairing" };
    case "wachtend": return { tone: "neutral", key: "interleave.state.queued" };
    case "hersteld": return { tone: "success", key: "interleave.state.repaired" };
    case "mislukt": return { tone: "danger", key: "interleave.state.failed" };
  }
  if (i.status === "afwijkend") return { tone: "warning", key: "interleave.state.deviating" };
  if (i.status === "ontbrekend") return { tone: "unknown", key: "interleave.state.missing" };
  if (i.status === "ok") return { tone: "success", key: "interleave.state.ok" };
  return { tone: "unknown", key: "interleave.state.undecided" };
}

/** MG-144: oude AV1-bestanden waarvan het geluid niet afgewisseld met het beeld op schijf staat. */
export function InterleaveRepair() {
  const { t, num } = useI18n();
  const { can } = useSession();
  const data = useResource<InterleaveOverview>("/encoding/interleave", undefined, 15_000);
  useCoreEvents("encoding.interleave", () => void data.reload());
  const { run, pending } = useAction();
  const [confirm, setConfirm] = useState(false);
  const ov = data.data;
  const scanning = Boolean(ov?.scan?.active);
  const repairing = Boolean(ov?.herstel?.active);
  const operator = can("operator");

  const scan = async () => {
    await run("scan", "post", "/encoding/interleave/scan", {}, t("interleave.scanStarted"));
    void data.reload();
  };
  const repairOne = async (i: InterleaveItem) => {
    await run(`r-${i.id}`, "post", `/encoding/interleave/${i.id}/repair`, {}, t("interleave.repairStarted"));
    void data.reload();
  };
  const repairAll = async () => {
    const r = await run("all", "post", "/encoding/interleave/repair-all", {}, t("interleave.repairStarted"));
    if (r !== undefined) setConfirm(false);
    void data.reload();
  };

  const deviating = ov?.te_herstellen ?? 0;
  let summary;
  if (data.error && !ov) {
    summary = <InlineState tone="unknown" role="status">{t("interleave.loadError")}</InlineState>;
  } else if (!ov) {
    summary = <InlineState tone="neutral" role="status">{t("interleave.loading")}</InlineState>;
  } else if (scanning) {
    summary = <InlineState tone="info" icon={RefreshCw} role="status">{t("interleave.scanning", { pct: num(Math.round((ov.scan?.progress ?? 0) * 100)) })}</InlineState>;
  } else if (!ov.gescand) {
    summary = <InlineState tone="neutral" role="status">{t("interleave.neverScanned")}</InlineState>;
  } else if (deviating > 0) {
    summary = <InlineState tone="warning" role="alert"><strong>{t("interleave.found", { n: num(deviating) })}</strong> {t("interleave.foundExplain")}</InlineState>;
  } else {
    summary = <InlineState tone="success" role="status">{t("interleave.clean", { n: num(ov.gescand) })}</InlineState>;
  }

  return (
    <section id="interleave" style={{ marginBottom: 16 }} aria-label={t("interleave.title")} data-testid="interleave-repair">
      <Card title={<>{t("interleave.title")}{deviating ? <> <span className="chip">{num(deviating)}</span></> : null}</>} icon={AudioLines} flush collapsible="av1.interleave"
        tone={deviating > 0 ? "warning" : undefined}
        actions={operator ? (
          <span style={{ display: "inline-flex", gap: 6, flexWrap: "wrap" }}>
            <Button size="sm" icon={RefreshCw} pending={pending === "scan" || scanning} disabled={scanning} onClick={() => void scan()}>{t("interleave.scan")}</Button>
            {deviating > 0 ? <Button size="sm" variant="primary" icon={Wrench} disabled={repairing} pending={pending === "all"} onClick={() => setConfirm(true)}>{t("interleave.repairAll")}</Button> : null}
          </span>
        ) : undefined}>
        <div className="list">
          <div className="list-row"><div className="list-main">
            <div className="list-sub" style={{ whiteSpace: "normal" }}>{t("interleave.explain")}</div>
            <div style={{ marginTop: 8 }}>{summary}</div>
            {repairing ? <div style={{ marginTop: 8 }}><InlineState tone="info" role="status">{t("interleave.repairing", { n: num((ov?.telling.wachtend ?? 0) + (ov?.telling.bezig ?? 0)) })}</InlineState></div> : null}
            {ov?.herstel && !ov.herstel.active && ov.herstel.error ? <div style={{ marginTop: 8 }}><InlineState tone="danger" role="alert">{ov.herstel.error}</InlineState></div> : null}
          </div></div>
          {(ov?.items ?? []).map((i) => {
            const st = itemState(i);
            const canRepair = operator && i.status === "afwijkend" && (i.herstel_status === null || i.herstel_status === "mislukt");
            return (
              <div className="list-row" key={i.id} data-testid={`interleave-${i.id}`}>
                <div className="list-main">
                  <div className="list-title" style={{ wordBreak: "break-word" }} title={i.pad}>{i.pad.split("/").pop()}</div>
                  <div className="list-sub" style={{ wordBreak: "break-word" }}>{i.pad}</div>
                  <div className="list-sub" style={{ whiteSpace: "normal" }}>
                    {i.max_offset_s !== null ? `${t("interleave.offset", { s: num(i.max_offset_s, 1) })} · ` : ""}
                    {i.herstel_fout ?? i.toelichting ?? ""}
                  </div>
                </div>
                <span style={{ display: "inline-flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                  {i.ernst && i.status === "afwijkend" && !i.herstel_status ? <StatusChip tone={i.ernst === "ernstig" ? "danger" : "neutral"}>{t(i.ernst === "ernstig" ? "interleave.sev.severe" : "interleave.sev.light")}</StatusChip> : null}
                  <StatusChip tone={st.tone} pending={i.herstel_status === "bezig"}>{t(st.key)}</StatusChip>
                  {canRepair ? <Button size="sm" pending={pending === `r-${i.id}`} onClick={() => void repairOne(i)}>{t("interleave.repair")}</Button> : null}
                </span>
              </div>
            );
          })}
        </div>
      </Card>
      <DangerDialog open={confirm} onClose={() => setConfirm(false)} icon={Wrench} pending={pending === "all"}
        title={t("interleave.confirmTitle", { n: num(deviating) })}
        description={t("interleave.confirmBody")}
        facts={[{ label: t("dialog.rollback"), value: t("interleave.confirmRollback") }]}
        confirmLabel={t("interleave.repairAll")}
        onConfirm={() => void repairAll()} />
    </section>
  );
}
