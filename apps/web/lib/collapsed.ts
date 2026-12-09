"use client";

import { useEffect, useSyncExternalStore } from "react";

/** Zuivere UI-voorkeur per sectie: welke lijsten zijn ingeklapt. Geen gevoelige data. */
const KEY = "mg_ui_collapsed_v1";
const EVENT = "mg:collapsed";

let cache: Record<string, boolean> | null = null;
const mounted = new Map<string, number>();

function load(): Record<string, boolean> {
  if (cache) return cache;
  try {
    const raw = JSON.parse(window.localStorage.getItem(KEY) ?? "{}");
    cache = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  } catch { cache = {}; }
  return cache!;
}

function save(next: Record<string, boolean>): void {
  cache = next;
  try { window.localStorage.setItem(KEY, JSON.stringify(next)); } catch { /* privévenster: alleen deze sessie */ }
  window.dispatchEvent(new Event(EVENT));
}

/** Alleen voor tests: leeg het geheugen zodat de volgende render opnieuw uit localStorage leest. */
export function resetCollapsedCache(): void { cache = null; }

export function setCollapsed(key: string, on: boolean): void {
  save({ ...load(), [key]: on });
}

/** Klapt alle nu getoonde secties in of uit ("Alles inklappen"). */
export function setAllCollapsed(on: boolean): void {
  const next = { ...load() };
  for (const key of mounted.keys()) next[key] = on;
  save(next);
}

const subscribe = (cb: () => void) => {
  // ander tabblad schreef (of wiste alles: key null): cache legen zodat de snapshot opnieuw uit localStorage leest
  const onStorage = (e: StorageEvent) => { if (e.key === KEY || e.key === null) { cache = null; cb(); } };
  window.addEventListener(EVENT, cb);
  window.addEventListener("storage", onStorage);
  return () => { window.removeEventListener(EVENT, cb); window.removeEventListener("storage", onStorage); };
};

/** [ingeklapt, wijzig]; standaard uitgeklapt. De sectie meldt zich aan voor "Alles inklappen". */
export function useCollapsed(key: string | undefined): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(subscribe, () => (key ? load()[key] === true : false), () => false);
  useEffect(() => {
    if (!key) return;
    mounted.set(key, (mounted.get(key) ?? 0) + 1);
    return () => { const n = (mounted.get(key) ?? 1) - 1; if (n <= 0) mounted.delete(key); else mounted.set(key, n); };
  }, [key]);
  return [on, (v) => { if (key) setCollapsed(key, v); }];
}
