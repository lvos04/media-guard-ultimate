import { describe, expect, it } from "vitest";

import { resetToDefault, shownValue, type TuningKnob } from "@/components/av1/tuning";

const knob: TuningKnob = {
  sleutel: "gpu_lookahead_aenc", soort: "bool", waarde: true, standaard: false,
  minimum: null, maximum: null, label_nl: "Vooruitkijken op de GPU (lookahead)", uitleg_nl: "",
};

describe("Herstel standaard (MG-137)", () => {
  it("wist de opgeslagen waarde in plaats van de standaard weg te schrijven", () => {
    const draft = resetToDefault({ vmaf_doel: 95 }, knob.sleutel);
    // de PUT /afstelling-body: null wist de rij, de standaard zelf wordt nooit opgeslagen
    expect(draft).toEqual({ vmaf_doel: 95, gpu_lookahead_aenc: null });
    expect(JSON.stringify(draft)).not.toContain("true");
    expect(shownValue(knob, draft)).toBe(false);
  });

  it("toont zonder concept de geldende waarde en anders het concept", () => {
    expect(shownValue(knob, {})).toBe(true);
    expect(shownValue(knob, { gpu_lookahead_aenc: false })).toBe(false);
  });
});
