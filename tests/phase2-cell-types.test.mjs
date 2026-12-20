import assert from "node:assert/strict";
import test from "node:test";
import { phase2CellTypes } from "../frontend/src/app/lib/phase2-cell-types.ts";

const ref = cellType => ({ cellType, refType: "reference" });
const query = cellType => ({ cellType, refType: "query" });
const marker = (original_celltype, celltype) => ({ original_celltype, celltype });

test("partial rename preserves Neurons and QA_C1 across repeated annotation updates", () => {
  const names = ["B-cells", "CD4", "CD8", "Macrophages", "NK", "Neurons", "QA_C1"];
  const { types, reconcile } = phase2CellTypes({
    scatter_data: { celltype: [...names, "Neurons"] },
    marker_table: [marker("Neurons", "QA_C1"), marker("Neurons", "Neurons")],
    freq_table: [{ CellType: "stale" }],
  });
  assert.deepEqual(types, names);
  const initial = reconcile([], []);
  assert.deepEqual(initial.inferDf, names.map(query));
  assert.deepEqual(initial.interestTypes, ["B-cells"]);
  for (const reference of ["B-cells", "QA_C1", "Neurons"]) {
    const expected = names.map(t => t === reference ? ref(t) : query(t));
    let state = reconcile([...expected, expected.at(-1)], ["Neurons", "QA_C1", "QA_C1"]);
    for (let i = 0; i < 3; i++) {
      assert.deepEqual(state.inferDf, expected);
      assert.deepEqual(state.interestTypes, ["Neurons", "QA_C1"]);
      state = reconcile(state.inferDf, state.interestTypes);
    }
  }
});

test("complete rename migrates a reference and collapses merged WGCNA selections", () => {
  const { reconcile } = phase2CellTypes({
    freq_table: ["A", "A", "B"].map(CellType => ({ CellType })),
    marker_table: [marker("X", "A"), marker("Y", "A")],
  });
  assert.deepEqual(reconcile([ref("X"), ref("Y"), query("B")], ["X", "Y"]), {
    inferDf: [ref("A"), query("B")], interestTypes: ["A"],
  });
});

test("ambiguous splits do not silently select another reference or WGCNA target", () => {
  const { reconcile } = phase2CellTypes({
    scatter_data: { celltype: ["A", "B"] },
    marker_table: [marker("X", "A"), marker("X", "B")],
  });
  assert.deepEqual(reconcile([ref("X")], ["X"]), {
    inferDf: [query("A"), query("B")], interestTypes: [],
  });
  assert.deepEqual(reconcile([ref("A")], []).interestTypes, []);
});

test("merging query cells with a reference does not silently make both a reference", () => {
  const { reconcile } = phase2CellTypes({
    scatter_data: { celltype: ["A"] },
    marker_table: [marker("X", "A"), marker("Y", "A")],
  });
  assert.deepEqual(reconcile([ref("X"), query("Y")], []).inferDf, [query("A")]);
});
