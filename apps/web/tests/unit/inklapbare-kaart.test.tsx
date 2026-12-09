// @vitest-environment jsdom
// Inklapbare lijsten: knop, aria-expanded, telling in de kop, onthouden in localStorage, fouttolerant.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Card, CollapseAllButtons } from "@/components/mg/primitives";
import { resetCollapsedCache } from "@/lib/collapsed";
import { nl } from "@/lib/i18n/messages";

vi.mock("@/lib/i18n", () => ({ useI18n: () => ({ t: (k: string) => (nl as Record<string, string>)[k] ?? k }) }));

const KEY = "mg_ui_collapsed_v1";

async function mount(el: React.ReactElement) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(() => root.render(el));
  return { container, root };
}
const lijst = (k = "test.lijst") => createElement(Card, { title: "Lijst", collapsible: k, count: 142, flush: true }, createElement("ul", { "data-testid": "items" }, createElement("li", null, "a")));
const knop = (c: HTMLElement) => c.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
const paneel = (c: HTMLElement) => c.querySelector<HTMLElement>(`#${knop(c).getAttribute("aria-controls")}`)!;

describe("Card collapsible", () => {
  beforeEach(() => { window.localStorage.clear(); resetCollapsedCache(); });
  afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = ""; });

  it("klapt in en uit; telling blijft zichtbaar", async () => {
    const { container, root } = await mount(lijst());
    expect(knop(container).getAttribute("aria-expanded")).toBe("true");
    expect(knop(container).textContent).toContain("Inklappen");
    await act(async () => knop(container).click());
    expect(knop(container).getAttribute("aria-expanded")).toBe("false");
    expect(knop(container).textContent).toContain("Uitklappen");
    expect(paneel(container).hidden).toBe(true);
    expect(container.textContent).toContain("(142)");
    await act(async () => knop(container).click());
    expect(paneel(container).hidden).toBe(false);
    await act(() => root.unmount());
  });

  it("onthoudt de stand bij opnieuw renderen", async () => {
    const a = await mount(lijst());
    await act(async () => knop(a.container).click());
    await act(() => a.root.unmount());
    expect(JSON.parse(window.localStorage.getItem(KEY)!)).toEqual({ "test.lijst": true });
    resetCollapsedCache();
    const b = await mount(lijst());
    expect(knop(b.container).getAttribute("aria-expanded")).toBe("false");
    await act(() => b.root.unmount());
  });

  it("werkt ook als localStorage een fout gooit", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("nee"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("nee"); });
    const { container, root } = await mount(lijst());
    expect(knop(container).getAttribute("aria-expanded")).toBe("true");
    await act(async () => knop(container).click());
    expect(knop(container).getAttribute("aria-expanded")).toBe("false");
    await act(() => root.unmount());
  });

  it("zonder collapsible geen knop; Alles inklappen/uitklappen", async () => {
    const { container, root } = await mount(createElement("div", null, createElement(Card, { title: "Vast" }, "x"), lijst("a"), lijst("b"), createElement(CollapseAllButtons)));
    expect(container.querySelectorAll("button[aria-expanded]").length).toBe(2);
    const alle = (tekst: string) => [...container.querySelectorAll("button")].find((b) => b.textContent === tekst)!;
    await act(async () => alle("Alles inklappen").click());
    expect([...container.querySelectorAll("button[aria-expanded]")].map((b) => b.getAttribute("aria-expanded"))).toEqual(["false", "false"]);
    await act(async () => alle("Alles uitklappen").click());
    expect([...container.querySelectorAll("button[aria-expanded]")].map((b) => b.getAttribute("aria-expanded"))).toEqual(["true", "true"]);
    await act(() => root.unmount());
  });
});
