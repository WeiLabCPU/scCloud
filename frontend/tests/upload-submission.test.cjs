// npm run test:upload — real form state transitions, without a browser or server.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const ts = require('typescript');
const source = readFileSync(resolve(__dirname, '../src/app/lib/upload-submission.ts'), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
const loaded = { exports: {} };
new Function('module', 'exports', compiled)(loaded, loaded.exports);
const { initialUploadSubmission: initial, uploadSubmissionReducer: reduce } = loaded.exports;

test('removing rejected input clears its error and makes the next submission ready', () => {
  const pending = reduce(initial, { type: 'start', requestId: 1 });
  const errored = reduce(pending, { type: 'error', requestId: 1, error: '数据过大' });
  assert.equal(errored.loading, true);
  const rejected = reduce(errored, { type: 'finish', requestId: 1 });
  assert.deepEqual(rejected, { requestId: 1, loading: false, error: '数据过大' });
  const removed = reduce(rejected, { type: 'reset', requestId: 2 });
  assert.deepEqual(removed, { requestId: 2, loading: false, error: null });
  const replaced = reduce(removed, { type: 'start', requestId: 3 });
  assert.deepEqual(replaced, { requestId: 3, loading: true, error: null });
});

test('switching input or project invalidates pending responses without needing another submit', () => {
  const pending = reduce(initial, { type: 'start', requestId: 1 });
  const reset = reduce(pending, { type: 'reset', requestId: 2 });
  assert.deepEqual(reset, { requestId: 2, loading: false, error: null });
  assert.strictEqual(reduce(reset, { type: 'error', requestId: 1, error: '旧项目错误' }), reset);
  assert.strictEqual(reduce(reset, { type: 'finish', requestId: 1 }), reset);
});

test('an older rejection and finally cannot clear the new request loading state', () => {
  let current = reduce(initial, { type: 'start', requestId: 1 });
  current = reduce(current, { type: 'reset', requestId: 2 });
  current = reduce(current, { type: 'start', requestId: 3 });
  assert.strictEqual(reduce(current, { type: 'error', requestId: 1, error: '数据过大' }), current);
  assert.strictEqual(reduce(current, { type: 'finish', requestId: 1 }), current);
  assert.equal(current.loading, true);
});

test('late responses preserve the latest rejection after both requests have settled', () => {
  let current = reduce(initial, { type: 'start', requestId: 1 });
  current = reduce(current, { type: 'start', requestId: 2 });
  current = reduce(current, { type: 'error', requestId: 2, error: '新文件错误' });
  current = reduce(current, { type: 'finish', requestId: 2 });
  assert.strictEqual(reduce(current, { type: 'error', requestId: 1, error: '旧文件错误' }), current);
  assert.strictEqual(reduce(current, { type: 'finish', requestId: 1 }), current);
  assert.deepEqual(current, { requestId: 2, loading: false, error: '新文件错误' });
});

test('retry clears the previous rejection and completing the active request stops loading', () => {
  let current = reduce(initial, { type: 'error', requestId: 0, error: '请先上传数据文件' });
  current = reduce(current, { type: 'start', requestId: 1 });
  assert.deepEqual(current, { requestId: 1, loading: true, error: null });
  assert.deepEqual(reduce(current, { type: 'finish', requestId: 1 }),
    { requestId: 1, loading: false, error: null });
});
