// @vitest-environment jsdom
// MG-146: knop "Volledige synchronisatie" per instantie roept het sync-endpoint met full=true en de instantie aan.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

import { FullSyncButton } from "@/components/mg/full-sync-button";
import { nl } from "@/lib/i18n/messages";
import { en } from "@/lib/i18n/messages/en";

const state = vi.hoisted(() => ({ run: vi.fn(), can: true }));
vi.mock("@/lib/session", () => ({ useSession: () => ({ can: () => state.can }) }));
vi.mock("@/lib/api/actions", () => ({ useAction: () => ({ run: state.run, pending: null }) }));

async function mount(id: string) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(() => root.render(createElement(FullSyncButton, { instanceId: id })));
  return { container, root };
}

describe("FullSyncButton", () => {
  it("toont de knop, roept het endpoint met instance_id en full=true aan en toont de status", async () => {
    state.run.mockResolvedValue({ queued: { "sonarr-1": 7 } });
    state.can = true;
    const { container, root } = await mount("sonarr-1");
    const knop = container.querySelector("button")!;
    expect(knop.textContent).toContain(nl["instancesPage.fullSync"]);
    await act(async () => { knop.click(); });
    expect(state.run).toHaveBeenCalledWith("fullsync-sonarr-1", "post", "/library/sync?instance_id=sonarr-1&full=true", {}, nl["instancesPage.fullSyncQueued"]);
    expect(container.querySelector("button")!.textContent).toContain(nl["instancesPage.fullSyncQueued"]);
    expect(container.querySelector("button")!.disabled).toBe(true);
    await act(() => root.unmount());
  });
  it("bij een fout blijft de knop beschikbaar", async () => {
    state.run.mockResolvedValue(undefined);
    const { container, root } = await mount("radarr-1");
    await act(async () => { container.querySelector("button")!.click(); });
    expect(container.querySelector("button")!.disabled).toBe(false);
    await act(() => root.unmount());
  });
  it("is uitgeschakeld zonder operatorrecht", async () => {
    state.can = false;
    const { container, root } = await mount("radarr-1");
    expect(container.querySelector("button")!.disabled).toBe(true);
    await act(() => root.unmount());
  });
  it("heeft Nederlandse en Engelse teksten", () => {
    expect(nl["instancesPage.fullSync"]).toBe("Volledige synchronisatie");
    expect(en["instancesPage.fullSync"]).toBe("Full sync");
  });
});
