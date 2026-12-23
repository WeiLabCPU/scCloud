// node --test frontend/tests/upload-info.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const ts = require('typescript');
const source = readFileSync(resolve(__dirname, '../src/app/lib/upload-info.ts'), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
const loaded = { exports: {} };
new Function('module', 'exports', compiled)(loaded, loaded.exports);
const { buildUploadSamplePlan: plan, remapUploadSampleGroups: remap } = loaded.exports;
const file = (name, samples = [{ name: 'sample1', cell_count: 4 }], path = '/uploaded/' + name) =>
  ({ name, path, samples, n_cells: 4, n_genes: 3, file_size_mb: 1 });
test('separate single-sample files and preserve native names for one file', () => {
  const a = file('donorA.rds'), b = file('donorB.h5ad');
  assert.deepEqual(plan([a]).sampleRows.map(s => s.sampleName), ['sample1']);
  const result = plan([a, b]);
  assert.deepEqual(result.sampleRows.map(s => s.sampleName), ['donorA', 'donorB']);
  assert.deepEqual(result.singleSampleNames, { [a.path]: 'donorA', [b.path]: 'donorB' });
  assert.equal(result.sampleRows.reduce((s, r) => s + r.cellCount, 0), 8);
});
test('multi-sample names are reserved, same basenames remain separate', () => {
  const multi = file('multi.rds', [{ name: 'donor', cell_count: 2 }, { name: 'S2', cell_count: 2 }]);
  const result = plan([file('donor.rds'), multi, file('donor.h5ad')]);
  assert.deepEqual(result.sampleRows.map(s => s.sampleName), ['donor (2)', 'donor', 'S2', 'donor (3)']);
  assert.equal(result.singleSampleNames[multi.path], undefined);
});
test('adding and deleting files retains the existing file group without copying it to a new file', () => {
  const a = file('donorA.rds'), b = file('donorB.rds');
  const before = plan([a]).sampleRows, after = plan([a, b]).sampleRows;
  assert.deepEqual(remap(before, after, { sample1: 'Control' }), { donorA: 'Control' });
  assert.deepEqual(remap(after, plan([b]).sampleRows, { donorA: 'Control', donorB: 'Case' }), { sample1: 'Case' });
});
test('missing metadata stays unknown while all six filename extensions are recognized', () => {
  const result = plan(['rds','rdata','h5Seurat','h5ad','h5','loom'].map(ext => file('sample.' + ext, [])));
  assert.deepEqual(result.sampleRows.map(s => s.sampleName), ['sample','sample (2)','sample (3)','sample (4)','sample (5)','sample (6)']);
  assert.equal(plan([{ name: 'unknown.rds', path: '/x' }]).sampleRows[0].cellCount, undefined);
});
