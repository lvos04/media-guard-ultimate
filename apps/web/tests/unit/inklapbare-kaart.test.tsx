// @vitest-environment jsdom
// Inklapbare lijsten: knop, aria-expanded, telling in de kop, onthouden in localStorage, fouttolerant,
// voettekst en acties verdwijnen mee, en een ander tabblad wordt gevolgd via het storage-event.
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Card, CollapseAllButtons } from "@/components/mg/primitives";
import { resetCollapsedCache } from "@/lib/collapsed";
import { nl } from "@/lib/i18n/messages";

vi.mock("@/lib/i18n", () => ({ useI18n: () => ({ t: (k: string) => (nl as Record<string, string>)[k] ?? k, num: (v: number) => v.toLocaleString("nl-NL") }) }));

const KEY = "mg_ui_collapsed_v1";

async function mount(el: React.ReactElement) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(() => root.render(el));
  return { container, root };
}
const lijst = (k = "test.lijst") => createElement(Card, { title: "Lijst", collapsible: k, count: 1420, flush: true }, createElement("ul", { "data-testid": "items" }, createElement("li", null, "a")));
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
    expect(container.textContent).toContain("(1.420)");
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

  it("ingeklapt verdwijnen voettekst en acties; uitgeklapt staan ze er weer", async () => {
    const { container, root } = await mount(createElement(Card, {
      title: "Lijst", collapsible: "test.extra", footer: createElement("span", { "data-testid": "voet" }, "voet"),
      actions: createElement("button", { "data-testid": "actie" }, "Verwijderen"),
    }, "x"));
    const aanwezig = () => [!!container.querySelector("[data-testid=voet]"), !!container.querySelector("[data-testid=actie]")];
    expect(aanwezig()).toEqual([true, true]);
    await act(async () => knop(container).click());
    expect(aanwezig()).toEqual([false, false]);
    await act(async () => knop(container).click());
    expect(aanwezig()).toEqual([true, true]);
    await act(() => root.unmount());
  });

  it("volgt een ander tabblad via het storage-event", async () => {
    const { container, root } = await mount(lijst());
    const anderTabblad = async (waarde: string | null, key: string | null = KEY) => {
      // zo schrijft een ander tabblad: rechtstreeks in localStorage, buiten onze module-cache om
      if (waarde === null) window.localStorage.clear(); else window.localStorage.setItem(KEY, waarde);
      await act(async () => { window.dispatchEvent(new StorageEvent("storage", { key })); });
    };
    await anderTabblad(JSON.stringify({ "test.lijst": true }));
    expect(knop(container).getAttribute("aria-expanded")).toBe("false");
    // een event voor een andere sleutel leegt de cache niet: de stand blijft
    await anderTabblad("{}", "andere_sleutel");
    expect(knop(container).getAttribute("aria-expanded")).toBe("false");
    await anderTabblad(null, null);
    expect(knop(container).getAttribute("aria-expanded")).toBe("true");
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
