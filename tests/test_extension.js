'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function harness(options = {}) {
  const statuses = [];
  let ready = null;
  let stopped = false;
  let text = '';
  const document = {
    eol: 1,
    getText: () => text,
    positionAt: (offset) => ({ character: offset }),
    offsetAt: (position) => position.character,
    save: async () => true
  };
  const editor = {
    selection: { active: { character: 0 } },
    revealRange: () => {}
  };
  const vscode = {
    Uri: { file: (file) => file },
    ViewColumn: { One: 1 },
    EndOfLine: { CRLF: 2 },
    TextEditorRevealType: { InCenterIfOutsideViewport: 0 },
    Range: class {},
    Selection: class {
      constructor(_anchor, active) { this.active = active; }
    },
    workspace: { openTextDocument: async () => document },
    window: { showTextDocument: async () => editor, activeTextEditor: editor },
    commands: {
      executeCommand: async (command, arg) => {
        if (command === 'type') {
          text += arg.text;
          editor.selection.active.character = text.length;
        }
      }
    }
  };
  const fakeFs = {
    mkdirSync: () => {},
    writeFileSync: (_file, payload) => {
      const status = JSON.parse(payload);
      statuses.push(status);
      if (options.onStatus) options.onStatus(status, () => text, (value) => { ready = value; });
    },
    readFileSync: () => {
      if (ready === null) {
        const err = new Error('not ready');
        err.code = 'ENOENT';
        throw err;
      }
      return JSON.stringify(ready);
    },
    existsSync: () => stopped
  };
  const context = {
    require: (name) => name === 'vscode' ? vscode : name === 'fs' ? fakeFs : require(name),
    module: { exports: {} },
    setTimeout: options.setTimeout || setTimeout,
    Date: options.Date || Date,
    Math: options.Math || Math,
    console
  };
  const source = fs.readFileSync(path.join(__dirname, '..', 'extension', 'extension.js'), 'utf8');
  vm.runInNewContext(
    source + '\nmodule.exports.replayOnce = replayOnce; module.exports.runJob = runJob;',
    context
  );
  return {
    replay: context.module.exports.replayOnce,
    runJob: context.module.exports.runJob,
    statuses,
    setReady: (value) => { ready = value; },
    stop: () => { stopped = true; },
    text: () => text
  };
}

test('periodically pauses typing and waits for each mouse movement', async () => {
  let now = 0;
  const requests = [];
  const fakeDate = class extends Date { static now() { return now; } };
  const fakeMath = Object.create(Math);
  fakeMath.random = () => 0;
  const h = harness({
    Date: fakeDate,
    Math: fakeMath,
    setTimeout: (callback, ms) => { now += ms; queueMicrotask(callback); },
    onStatus: (status, text, setReady) => {
      if (status.state === 'mouse') {
        requests.push({ at: now, text: text(), request: status.request });
        setReady({ id: 'job', step: 1, request: status.request });
      }
    }
  });
  h.setReady({ id: 'job', step: 1, request: 0 });
  const ops = [
    { op: 'type', t: 'a', ms: 100 },
    { op: 'wait', ms: 15000 },
    { op: 'type', t: 'b', ms: 100 }
  ];
  assert.equal(await h.replay('output.txt', ops, 0, false, 'ab',
    { id: 'job', step: 1, of: 1, mouseSync: true, mouseDrift: true, mouseMinMs: 7000, mouseMaxMs: 10000 }, false), true);
  assert.equal(h.text(), 'ab');
  assert.deepEqual(requests.map((request) => request.at), [7000, 14000]);
  assert.deepEqual(requests.map((request) => request.text), ['a', 'a']);
  assert.deepEqual(requests.map((request) => request.request), [1, 2]);
});

test('typing waits for the matching completed mouse movement', async () => {
  const h = harness();
  const meta = { id: 'job', step: 1, of: 1, mouseSync: true };
  h.setReady({ id: 'old-job', step: 1, request: 0 });
  const pending = h.replay('output.txt', [{ op: 'type', t: 'a', ms: 0 }], 0, false, 'a', meta, false);
  await new Promise((resolve) => setTimeout(resolve, 120));
  assert.equal(h.text(), '');
  assert.equal(h.statuses.at(-1).state, 'ready');
  h.setReady({ id: 'job', step: 1, request: 0 });
  assert.equal(await pending, true);
  assert.equal(h.text(), 'a');
  assert.equal(h.statuses.at(-1).state, 'typing');
});

test('a stale mouse acknowledgement cannot resume typing', async () => {
  let now = 0;
  let mouseReads = 0;
  let releaseMouse;
  const fakeDate = class extends Date { static now() { return now; } };
  const fakeMath = Object.create(Math);
  fakeMath.random = () => 0;
  const h = harness({
    Date: fakeDate,
    Math: fakeMath,
    setTimeout: (callback, ms) => {
      now += ms;
      if (ms === 50 && releaseMouse && ++mouseReads === 3) releaseMouse();
      queueMicrotask(callback);
    },
    onStatus: (status, text, setReady) => {
      if (status.state === 'mouse') {
        assert.equal(text(), 'a');
        setReady({ id: 'job', step: 1, request: 0 });
        releaseMouse = () => {
          assert.equal(text(), 'a');
          setReady({ id: 'job', step: 1, request: status.request });
        };
      }
    }
  });
  h.setReady({ id: 'job', step: 1, request: 0 });
  const ops = [{ op: 'type', t: 'a', ms: 1 }, { op: 'type', t: 'b', ms: 7000 }];
  assert.equal(await h.replay('output.txt', ops, 0, false, 'ab',
    { id: 'job', step: 1, of: 1, mouseSync: true, mouseDrift: true, mouseMinMs: 7000, mouseMaxMs: 10000 }, false), true);
  assert.equal(mouseReads, 3);
  assert.equal(h.text(), 'ab');
});

test('mouse interval is sampled across the configured 7–10 second range', async () => {
  for (const [random, expected] of [[0, 7000], [0.5, 8500], [0.999, 9997]]) {
    let now = 0;
    let requestedAt;
    const fakeDate = class extends Date { static now() { return now; } };
    const fakeMath = Object.create(Math);
    fakeMath.random = () => random;
    const h = harness({
      Date: fakeDate,
      Math: fakeMath,
      setTimeout: (callback, ms) => { now += ms; queueMicrotask(callback); },
      onStatus: (status, _text, setReady) => {
        if (status.state === 'mouse') {
          requestedAt = now;
          setReady({ id: 'job', step: 1, request: status.request });
        }
      }
    });
    h.setReady({ id: 'job', step: 1, request: 0 });
    assert.equal(await h.replay('output.txt', [{ op: 'type', t: 'a', ms: 10000 }],
      0, false, 'a', { id: 'job', step: 1, of: 1, mouseSync: true,
        mouseDrift: true, mouseMinMs: 7000, mouseMaxMs: 10000 }, false), true);
    assert.equal(requestedAt, expected);
  }
});

test('a mouse startup error stops typing', async () => {
  const h = harness();
  h.setReady({ id: 'job', step: 1, request: 0, error: 'editor window not found' });
  await assert.rejects(
    h.replay('output.txt', [{ op: 'type', t: 'a', ms: 0 }], 0, false, 'a',
      { id: 'job', step: 1, of: 1, mouseSync: true }, false),
    /editor window not found/
  );
  assert.equal(h.text(), '');
});

test('stop during a typing delay prevents the next keystroke', async () => {
  const h = harness();
  const meta = { id: 'job', step: 1, of: 1, mouseSync: false };
  const pending = h.replay('output.txt', [{ op: 'type', t: 'a', ms: 100 }], 0, false, 'a', meta, false);
  await new Promise((resolve) => setTimeout(resolve, 30));
  h.stop();
  assert.equal(await pending, false);
  assert.equal(h.text(), '');
});

test('a stopped job does not start when the editor launches late', async () => {
  const h = harness();
  h.stop();
  await h.runJob({ id: 'job', steps: [] });
  assert.equal(h.statuses.at(-1).state, 'stopped');
});
