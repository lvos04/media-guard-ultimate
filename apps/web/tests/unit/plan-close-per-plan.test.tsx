// @vitest-environment jsdom
// MG-146 (I1): "Plan afsluiten" staat per lopend of gepauzeerd plan in de plannentabel, ook voor een ouder plan.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

import { LibraryOptimize } from "@/components/optimization/library-optimize";

const state = vi.hoisted(() => ({ run: vi.fn() }));
const plans = [
  { id: 9, status: "running", item_count: 1, created_at: "2026-01-02T00:00:00Z", summary: {} },
  { id: 7, status: "paused", item_count: 1, created_at: "2026-01-01T00:00:00Z", summary: {} },
  { id: 5, status: "completed", item_count: 1, created_at: "2025-12-01T00:00:00Z", summary: {} },
];
vi.mock("@/lib/session", () => ({ useSession: () => ({ can: () => true }) }));
vi.mock("@/lib/api/actions", () => ({ useAction: () => ({ run: state.run, pending: null }) }));
vi.mock("@/lib/events", () => ({ useCoreEvents: () => undefined }));
vi.mock("@/lib/api/hooks", () => ({
  useResource: (path: string) => ({
    data: path === "/optimization/plans" ? plans : path === "/optimization/plan" ? { ...plans[0], summary: {}, forecast: {} } : null,
    reload: vi.fn(), loading: false, error: null,
  }),
}));
vi.mock("@/components/mg/states", () => ({
  ResourceView: ({ resource, children }: { resource: { data: unknown }; children: (d: unknown) => unknown }) => createElement("div", null, resource.data ? (children(resource.data) as never) : null),
  StateView: () => null,
}));
vi.mock("@/components/mg/domain", () => ({
  DistributionBar: () => null,
  DangerDialog: ({ open, onConfirm, title }: { open: boolean; onConfirm: () => void; title: string }) =>
    open ? createElement("button", { "data-testid": "bevestig", onClick: onConfirm }, title) : null,
}));

describe("plan afsluiten per plan", () => {
  it("sluit een ouder lopend plan (#7) af, niet het nieuwste", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    state.run.mockResolvedValue({});
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(() => root.render(createElement(LibraryOptimize, { params: new URLSearchParams() })));
    expect(container.querySelector('[data-testid="plan-close-7"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="plan-close-9"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="plan-close-5"]')).toBeNull();
    await act(async () => { (container.querySelector('[data-testid="plan-close-7"]') as HTMLElement).click(); });
    await act(async () => { (container.querySelector('[data-testid="bevestig"]') as HTMLElement).click(); });
    expect(state.run).toHaveBeenCalledWith("close", "post", "/optimization/plans/7/close", {}, expect.anything());
    await act(() => root.unmount());
  });
});
