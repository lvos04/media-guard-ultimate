// @vitest-environment jsdom
// MediaGuard 1.4.11: kaart "Wacht op de autopilot" in de AV1-wachtrij (backoff, afgekeurd, opnieuw aanbieden).
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

import { AutopilotBackoffCard } from "@/components/av1/autopilot-backoff";
import type { AutopilotBackoff, AutopilotBackoffItem } from "@/lib/api/contracts";
import { nl } from "@/lib/i18n/messages";

const state = vi.hoisted(() => ({
  data: null as unknown, error: null as unknown, posts: [] as Array<{ path: string; body: unknown }>,
  hold: null as null | Promise<unknown>,
}));
vi.mock("@/components/mg/toast", () => ({ useToast: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/session", () => ({ useSession: () => ({ can: () => true }) }));
vi.mock("@/lib/api/client", () => ({
  api: { post: async (path: string, body: unknown) => {
    state.posts.push({ path, body });
    if (state.hold) await state.hold;
    return { requeued: 2, items: [], skipped: [] };
  } },
}));
vi.mock("@/lib/api/hooks", () => ({ useResource: () => ({ data: state.data, error: state.error, reload: vi.fn() }) }));

const item = (over: Partial<AutopilotBackoffItem>): AutopilotBackoffItem => ({
  path: "/media/films/Film (2020)/Film.mkv", title: "Film.mkv", code: "ENCODE_FAILED",
  reason_nl: "Encode of controle mislukt", attempts: 2, retry_after: "2026-12-14T10:00:00+00:00",
  permanent: false, disposition: "backoff", source: "encode", job_id: 7, ...over,
});

async function render(data: AutopilotBackoff | null, error: unknown = null) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  state.data = data;
  state.error = error;
  state.posts = [];
  state.hold = null;
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(() => root.render(createElement(AutopilotBackoffCard)));
  return { container, unmount: () => act(() => root.unmount()) };
}

const data = (items: AutopilotBackoffItem[]): AutopilotBackoff => ({
  waiting: items.filter((i) => !i.permanent).length, permanent: items.filter((i) => i.permanent).length,
  unreadable: items.filter((i) => i.disposition === "onleesbaar").length,
  earliest_retry_after: "2026-12-14T10:00:00+00:00", total: items.length, items, truncated: false,
});

describe("Wacht op de autopilot", () => {
  it("niets in backoff: geen kaart", async () => {
    const { container, unmount } = await render(data([]));
    expect(container.textContent).toBe("");
    await unmount();
  });

  it("per bestand reden, pogingen en backoff of definitief; knop per rij", async () => {
    const { container, unmount } = await render(data([
      item({}),
      item({ path: "/media/films/B/B.mkv", title: "B.mkv", code: "QUALITY", reason_nl: "Kwaliteit te laag", permanent: true, disposition: "afgekeurd", retry_after: null }),
    ]));
    const text = container.textContent ?? "";
    expect(text).toContain(nl["av1.backoff.title"]);
    expect(text).toContain("1 wachten op backoff tot");
    expect(text).toContain("1 definitief afgekeurd");
    expect(text).toContain("Film.mkv");
    expect(text).toContain("Encode of controle mislukt");
    expect(text).toContain(nl["av1.backoff.permanent"]);
    expect(text).toContain(nl["av1.backoff.never"]);
    expect(container.querySelectorAll("tbody button")).toHaveLength(2);
    await unmount();
  });

  it("selectie geeft de bulkknop en stuurt alle gekozen paden", async () => {
    const { container, unmount } = await render(data([item({}), item({ path: "/media/films/C/C.mkv", title: "C.mkv" })]));
    const all = container.querySelector<HTMLInputElement>("thead input[type=checkbox]")!;
    await act(async () => { all.click(); });
    const bulk = [...container.querySelectorAll("button")].find((b) => b.textContent === "Opnieuw aanbieden (2)");
    expect(bulk).toBeTruthy();
    await act(async () => { bulk!.click(); });
    expect(state.posts).toEqual([{ path: "/encoding/autopilot/requeue",
      body: { paths: ["/media/films/Film (2020)/Film.mkv", "/media/films/C/C.mkv"], run_now: true } }]);
    await unmount();
  });

  it("zolang een actie loopt zijn alle knoppen en keuzes vergrendeld", async () => {
    const { container, unmount } = await render(data([item({}), item({ path: "/media/films/C/C.mkv", title: "C.mkv" })]));
    let release = () => {};
    state.hold = new Promise((r) => { release = () => r(undefined); });
    const rowButtons = () => [...container.querySelectorAll<HTMLButtonElement>("tbody button")];
    await act(async () => { rowButtons()[0].click(); });
    expect(rowButtons().every((b) => b.disabled)).toBe(true);
    expect([...container.querySelectorAll<HTMLInputElement>("input[type=checkbox]")].every((c) => c.disabled)).toBe(true);
    await act(async () => { rowButtons()[1].click(); });
    expect(state.posts).toHaveLength(1);
    await act(async () => { release(); await state.hold; });
    expect(rowButtons().some((b) => b.disabled)).toBe(false);
    await unmount();
  });

  it("ophalen mislukt: nette foutmelding in plaats van een verdwenen kaart", async () => {
    const { container, unmount } = await render(null, new Error("netwerk weg"));
    const text = container.textContent ?? "";
    expect(text).toContain(nl["av1.backoff.title"]);
    expect(text).toContain("Lijst niet beschikbaar: netwerk weg");
    await unmount();
  });
});
