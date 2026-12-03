import { expect, test, type Page, type Route } from "@playwright/test";
import { ADMIN } from "./fixtures/admin";

/** Gebruikersrapport 1.3.5, bug 2 en 3: "Naar GPU" stuurt het veld dat de engine kent, een niet-wachtende job krijgt een
 *  duidelijke melding, en alle afgekeurde jobs kunnen in één keer opnieuw gepland worden (ook naar de GPU). */

test.beforeAll(async ({ request }) => {
  const status = await (await request.get("/api/v1/auth/setup-status")).json() as { needs_setup: boolean };
  if (status.needs_setup) expect((await request.post("/api/v1/auth/setup", { data: ADMIN })).ok()).toBeTruthy();
});

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("Gebruikersnaam").fill(ADMIN.username);
  await page.getByLabel("Wachtwoord").fill(ADMIN.password);
  await page.getByRole("button", { name: "Inloggen" }).click();
  await expect(page.getByRole("heading", { name: "Overzicht", level: 1 })).toBeVisible();
}

const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
const job = (id: number, status: string, extra: Record<string, unknown> = {}) => ({
  id, bestand_id: id, status, baan: "cpu", prioriteit: 0, percent: 0, fps: null, speed: null, eta_seconden: null,
  fout: status === "mislukt" ? "Kwaliteit te laag: VMAF 81,2" : null, foutsoort: null, commando: null,
  pad: `/data/media/anime/Reeks/Season 01/E${id}.mkv`, bron_grootte: 1.2e9, library_id: 1, actie: "hercoderen", encoder: "libsvtav1",
  reden: "1080p naar AV1 via CPU", gestart_op: null, klaar_op: null, resultaat_grootte: null, verificatie_geslaagd: null,
  verificatie_toelichting: null, kwaliteitsadvies: null, kwaliteitsadvies_status: null, ...extra,
});

async function mockEngine(page: Page, calls: Array<{ method: string; path: string; body: unknown }>) {
  await page.routeWebSocket("**/api/v1/encoder/ws", () => { /* geen live-kanaal nodig */ });
  await page.route("**/api/v1/encoder/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname.replace("/api/v1/encoder", "");
    if (req.method() !== "GET") {
      calls.push({ method: req.method(), path: p, body: req.postData() ? JSON.parse(req.postData() ?? "null") : null });
      const ids = (JSON.parse(req.postData() ?? "null") as { ids?: number[] } | null)?.ids;
      if (p === "/jobs/opnieuw-plannen" && ids) return json(route, { totaal: ids.length, gepland: ids.map((id) => ({ id })), overgeslagen: [] });
      if (p === "/jobs/opnieuw-plannen") return json(route, { totaal: 690, gepland: Array.from({ length: 689 }, (_, i) => ({ id: i })), overgeslagen: [{ id: 7, reden: "kan niet naar de GPU: DV-route" }] });
      return json(route, { id: 1, status: "wacht", baan: "gpu", encoder: "av1_qsv" });
    }
    if (p === "/jobs") {
      const st = url.searchParams.get("status");
      const items = [job(11, "wacht"), job(12, "mislukt"), job(13, "bezig")];
      const rows = st ? items.filter((j) => j.status === st) : items;
      return json(route, { items: rows, totaal: rows.length, pagina: 1, per_pagina: 50 });
    }
    if (p === "/fouten") return json(route, { groepen: [] });
    return json(route, {});
  });
  await page.route("**/api/v1/encoding/engine-states", (route) => json(route, { items: [] }));
}

test("Naar GPU/CPU: wachtend via PATCH, mislukt via opnieuw plannen, lopend met melding (bug 2)", async ({ page }) => {
  const calls: Array<{ method: string; path: string; body: unknown }> = [];
  await login(page);
  await mockEngine(page, calls);
  await page.goto("/av1/wachtrij");
  await page.getByLabel("Job 11 selecteren").check();
  await page.getByLabel("Job 12 selecteren").check();
  await page.getByLabel("Job 13 selecteren").check();
  await page.getByRole("button", { name: "Naar GPU" }).click();
  await expect(page.getByText("2 gepland naar GPU, 1 overgeslagen")).toBeVisible();
  await expect(page.getByTestId("skipped-report").getByText("Job 13: een lopende of klare job kan niet van baan wisselen")).toBeVisible();
  expect(calls).toEqual([
    { method: "PATCH", path: "/jobs/11", body: { baan: "gpu" } },
    { method: "POST", path: "/jobs/opnieuw-plannen", body: { ids: [12], baan: "gpu" } },
  ]);
  calls.length = 0;
  await page.getByLabel("Job 12 selecteren").check();
  await page.getByRole("button", { name: "Naar CPU" }).click();
  await expect(page.getByText("1 gepland naar CPU, 0 overgeslagen")).toBeVisible();
  expect(calls).toEqual([{ method: "POST", path: "/jobs/opnieuw-plannen", body: { ids: [12], baan: "cpu" } }]);
});

test("alle afgekeurde jobs in één keer opnieuw plannen naar de GPU (bug 3)", async ({ page }) => {
  const calls: Array<{ method: string; path: string; body: unknown }> = [];
  await login(page);
  await mockEngine(page, calls);
  await page.goto("/av1/wachtrij?status=mislukt");
  await page.getByRole("button", { name: "Alle afgekeurde naar GPU" }).click();
  await expect(page.getByText("689 gepland, 1 overgeslagen")).toBeVisible();
  await expect(page.getByTestId("skipped-report").getByText("Job 7: kan niet naar de GPU: DV-route")).toBeVisible();
  expect(calls).toEqual([{ method: "POST", path: "/jobs/opnieuw-plannen", body: { alle_afgekeurd: true, baan: "gpu" } }]);
  await page.getByLabel("Job 12 selecteren").check();
  await page.getByRole("button", { name: "Opnieuw plannen", exact: true }).click();
  await expect.poll(() => calls.length).toBe(2);
  expect(calls[1]).toEqual({ method: "POST", path: "/jobs/opnieuw-plannen", body: { ids: [12] } });
});
