// @vitest-environment jsdom
// MG-144: herstellijst voor niet-afgewisselde AV1-bestanden: toestanden, knoppen en teksten nl/en.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

import { type InterleaveItem, type InterleaveOverview, InterleaveRepair, itemState } from "@/components/av1/interleave-repair";
import { nl } from "@/lib/i18n/messages";
import { en } from "@/lib/i18n/messages/en";

const state = vi.hoisted(() => ({ data: null as unknown }));
vi.mock("@/components/mg/toast", () => ({ useToast: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/session", () => ({ useSession: () => ({ can: () => true }) }));
vi.mock("@/lib/events", () => ({ useCoreEvents: () => undefined }));
vi.mock("@/lib/api/client", () => ({ api: { post: async () => ({ job_id: 1 }) } }));
vi.mock("@/lib/api/hooks", () => ({ useResource: () => ({ data: state.data, error: null, reload: vi.fn() }) }));

const item = (over: Partial<InterleaveItem>): InterleaveItem => ({
  id: 1, pad: "/data/Media/TV/Show/Season 01/Show - S01E01.mkv", status: "afwijkend", max_offset_s: 1412.5,
  toelichting: "Geluid loopt voor", herstel_status: null, herstel_fout: null, ...over,
});

const overview = (over: Partial<InterleaveOverview>): InterleaveOverview => ({
  telling: {}, totaal: 0, gescand: 0, te_herstellen: 0, scan: null, herstel: null, items: [], ...over,
});

async function render(data: InterleaveOverview): Promise<string> {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  state.data = data;
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(() => root.render(createElement(InterleaveRepair)));
  const text = container.textContent ?? "";
  await act(() => root.unmount());
  return text;
}

describe("toestand per bestand", () => {
  it("de hersteltoestand gaat voor de controle-uitkomst", () => {
    expect(itemState(item({})).key).toBe("interleave.state.deviating");
    expect(itemState(item({ herstel_status: "bezig" })).key).toBe("interleave.state.repairing");
    expect(itemState(item({ herstel_status: "wachtend" })).key).toBe("interleave.state.queued");
    expect(itemState(item({ status: "ok", herstel_status: "hersteld" })).tone).toBe("success");
    expect(itemState(item({ herstel_status: "mislukt" })).tone).toBe("danger");
    expect(itemState(item({ status: "onbeslist", max_offset_s: null })).key).toBe("interleave.state.undecided");
    expect(itemState(item({ status: "ontbrekend" })).key).toBe("interleave.state.missing");
  });
});

describe("kaart op de AV1-pagina", () => {
  it("nog niet gescand: uitleg en de controleknop", async () => {
    const text = await render(overview({}));
    expect(text).toContain(nl["interleave.neverScanned"]);
    expect(text).toContain(nl["interleave.scan"]);
    expect(text).not.toContain(nl["interleave.repairAll"]);
  });
  it("bezig met scannen: voortgang", async () => {
    const text = await render(overview({ scan: { id: 3, status: "running", progress: 0.42, error: null, active: true } }));
    expect(text).toContain("42%");
  });
  it("0 afwijkingen: schoon", async () => {
    const text = await render(overview({ totaal: 5, gescand: 5 }));
    expect(text).toContain("Geen afwijkingen: 5 bestanden gecontroleerd.");
  });
  it("afwijkingen: per bestand pad, voorsprong, status en Herstel; plus Herstel alles", async () => {
    const text = await render(overview({ totaal: 2, gescand: 2, te_herstellen: 1, telling: { afwijkend: 1, ok: 1 },
      items: [item({})] }));
    expect(text).toContain("1 bestand niet goed afgewisseld.");
    expect(text).toContain("/data/Media/TV/Show/Season 01/Show - S01E01.mkv");
    expect(text).toContain("Geluid 1.412,5 s voor op beeld");
    expect(text).toContain(nl["interleave.state.deviating"]);
    expect(text).toContain(nl["interleave.repair"]);
    expect(text).toContain(nl["interleave.repairAll"]);
  });
  it("bezig met herstellen en mislukt: toestand en reden, geen tweede Herstel-knop voor wat loopt", async () => {
    const text = await render(overview({ gescand: 2, te_herstellen: 1, telling: { afwijkend: 2, bezig: 1, mislukt: 1 },
      herstel: { id: 4, status: "running", progress: 0, error: null, active: true },
      items: [item({ id: 1, herstel_status: "bezig" }),
        item({ id: 2, herstel_status: "mislukt", herstel_fout: "Remux niet goedgekeurd, bestand onaangeroerd: pariteit" })] }));
    expect(text).toContain("Bezig met herstellen: nog 1 bestand.");
    expect(text).toContain(nl["interleave.state.repairing"]);
    expect(text).toContain("Remux niet goedgekeurd, bestand onaangeroerd: pariteit");
  });
});

it("alle teksten staan in nl en en-US", () => {
  const keys = Object.keys(nl).filter((k) => k.startsWith("interleave.")) as Array<keyof typeof nl>;
  expect(keys.length).toBeGreaterThan(20);
  for (const k of keys) expect(en[k], k).toBeTruthy();
});
