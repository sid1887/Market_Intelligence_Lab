import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { sanitizeCopilotOutput, looksLikePrivateReasoning } from "../src/lib/copilotSanitizer.ts";

describe("sanitizeCopilotOutput", () => {
  it("strips closed and unclosed reasoning XML tags while preserving final answers", () => {
    assert.equal(
      sanitizeCopilotOutput("<think>PRIVATE_PLANNING_SENTINEL</think>**Final grounded answer.**"),
      "**Final grounded answer.**"
    );
    assert.equal(
      sanitizeCopilotOutput("**Final grounded answer.**<thought>PRIVATE_PLANNING_SENTINEL"),
      "**Final grounded answer.**"
    );
  });

  it("rejects raw scratchpad planning blobs like the FINEORG leaked transcript", () => {
    const leaked =
      "We need to produce a direct alpha brief for FINEORG. Follow rules: direct answer first. " +
      "Let's craft answer. Breakeven = 6406 + 23.60 = 6429.60? PRIVATE_PLANNING_SENTINEL Let's produce final.";
    assert.equal(looksLikePrivateReasoning(leaked), true);
    assert.equal(sanitizeCopilotOutput(leaked), "");
  });
});
