// Run with Node >= 22.18: node --test tests/annotation-frequencies.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { annotationFrequencies } from "../frontend/src/app/lib/annotation-frequencies.ts";

test("split a shared label, reload stale proportions, then combine it again", () => {
  const sample = [];
  const type = [];
  for (const [name, c1, c6, total] of [["A", 211, 63, 969], ["B", 199, 63, 919]]) {
    for (let i = 0; i < total; i++) {
      sample.push(name);
      type.push(i < c1 ? "QA_C1" : i < c1 + c6 ? "Neurons" : "Other");
    }
  }
  const stale = [{ CellType: "QA_C1", Sample: "B", Freq: 262 / 919 }];
  const split = annotationFrequencies(type, sample, stale, 1888);
  assert.deepEqual(split.map(r => [r.Sample, r.CellType, r.Freq]), [
    ["B", "QA_C1", 199 / 919], ["B", "Neurons", 63 / 919], ["B", "Other", 657 / 919],
    ["A", "QA_C1", 211 / 969], ["A", "Neurons", 63 / 969], ["A", "Other", 695 / 969],
  ]);
  const merged = annotationFrequencies(type.map(t => t === "QA_C1" ? "Neurons" : t), sample, split);
  assert.equal(merged.length, 4);
  assert.deepEqual(merged.filter(r => r.CellType === "Neurons").map(r => r.Freq), [262 / 919, 274 / 969]);
});

test("absent types are zero and partial cell data cannot replace saved proportions", () => {
  const rows = annotationFrequencies(["T", "B"], ["A", "B"]);
  assert.deepEqual(rows.map(r => r.Freq), [1, 0, 0, 1]);
  assert.equal(annotationFrequencies(["T"], undefined), undefined);
  assert.equal(annotationFrequencies(["T", "B"], ["A"]), undefined);
  assert.equal(annotationFrequencies(["T"], ["A"], rows, 2), undefined);
});
