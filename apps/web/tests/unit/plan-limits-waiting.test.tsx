// @vitest-environment jsdom
// Plankaart: actieve downloadgrens, AV1-encoderbanen los van downloads, en per baan waarom die wacht.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LibraryOptimize } from "@/components/optimization/library-optimize";

const state = vi.hoisted(() => ({ plan: null as unknown }));
vi.mock("@/lib/session", () => ({ useSession: () => ({ can: () => true }) }));
vi.mock("@/lib/api/actions", () => ({ useAction: () => ({ run: vi.fn(), pending: null }) }));
vi.mock("@/lib/events", () => ({ useCoreEvents: () => undefined }));
vi.mock("@/lib/api/hooks", () => ({
  useResource: (path: string, query?: unknown) => ({
    data: path === "/optimization/plans" ? [] : path === "/optimization/plan" && !query ? state.plan : null,
    reload: vi.fn(), loading: false, error: null,
  }),
}));
vi.mock("@/components/mg/states", () => ({
  ResourceView: ({ resource, children }: { resource: { data: unknown }; children: (d: unknown) => unknown }) => createElement("div", null, resource.data ? (children(resource.data) as never) : null),
  StateView: () => null,
}));
vi.mock("@/components/mg/domain", () => ({ DistributionBar: () => null, DangerDialog: () => null }));

const base = { searches_last_hour: 0, bytes_today: 0, active_encodes: 4, active_downloads: 6, staging_free_bytes: 0 };
const lanes = { max_active_downloads: 50, stuck_imports: 4, encodes_gpu_busy: 3, encodes_gpu_cap: 5, encodes_cpu_busy: 1, encodes_cpu_cap: 2 };

async function render(status: string, limits: Record<string, unknown>) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  state.plan = { id: 3, status, created_at: "2026-01-01T00:00:00Z", summary: {}, forecast: {}, progress: {}, limits: { ...base, ...limits } };
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(() => root.render(createElement(LibraryOptimize, { params: new URLSearchParams() })));
  const text = (id: string) => container.querySelector(`[data-testid="${id}"]`)?.textContent ?? null;
  return { container, text, root };
}

describe("plan: grenzen en wachtredenen per baan", () => {
  afterEach(() => { document.body.innerHTML = ""; });

  it("toont downloadgrens, vastgelopen imports en AV1-banen; geen wachtblok zonder reden", async () => {
    const { text, root } = await render("running", { ...lanes, waiting_downloads: null, waiting_av1: null, waiting_reason: null });
    expect(text("plan-lanes-downloads")).toContain("6 / 50");
    expect(text("plan-lanes-downloads")).toContain("4 vast op import");
    expect(text("plan-lanes-av1")).toContain("GPU 3 / 5 · CPU 1 / 2");
    expect(text("plan-lanes-wait")).toBeNull();
    await act(() => root.unmount());
  });

  it("toont de wachtreden van Downloads en AV1 apart gelabeld", async () => {
    const { text, root } = await render("running", { ...lanes, waiting_downloads: "Limiet van 50 bereikt", waiting_av1: "Alle GPU-banen bezet" });
    expect(text("plan-wait-downloads")).toContain("Downloads wachten:");
    expect(text("plan-wait-downloads")).toContain("Limiet van 50 bereikt");
    expect(text("plan-wait-av1")).toContain("AV1 wacht:");
    expect(text("plan-wait-av1")).toContain("Alle GPU-banen bezet");
    expect(text("plan-av1-continues")).toBeNull();
    await act(() => root.unmount());
  });

  it("maakt duidelijk dat AV1 doorloopt als alleen Downloads wacht", async () => {
    const { text, root } = await render("running", { ...lanes, waiting_downloads: "Limiet van 50 bereikt", waiting_av1: null });
    expect(text("plan-wait-downloads")).toContain("Limiet van 50 bereikt");
    expect(text("plan-wait-av1")).toBeNull();
    expect(text("plan-av1-continues")).toContain("AV1 loopt door");
    await act(() => root.unmount());
  });

  it("toont bij een gepauzeerd plan geen oude wachtredenen en geen 'AV1 loopt door'", async () => {
    const { text, root } = await render("paused", { ...lanes, waiting_downloads: "Limiet van 50 bereikt", waiting_av1: null, waiting_reason: "oud" });
    expect(text("plan-lanes-downloads")).toContain("6 / 50");
    expect(text("plan-lanes-wait")).toBeNull();
    expect(text("plan-av1-continues")).toBeNull();
    expect(text("plan-wait-downloads")).toBeNull();
    await act(() => root.unmount());
  });

  it("verbergt het blok bij een proefplan zonder wachtreden, en werkt zonder de nieuwe velden", async () => {
    const dry = await render("dry_run", lanes);
    expect(dry.text("plan-lanes")).toBeNull();
    await act(() => dry.root.unmount());
    const old = await render("running", {});
    expect(old.text("plan-lanes-downloads")).toBe("Downloads: 6 actief");
    expect(old.text("plan-lanes-av1")).toBeNull();
    await act(() => old.root.unmount());
  });
});
