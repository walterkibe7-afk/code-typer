'use strict';

const vscode = require('vscode');
const fs = require('fs');
const os = require('os');
const path = require('path');

const JOB_DIR = path.join(os.tmpdir(), 'code-typer');
const JOB_FILE = path.join(JOB_DIR, 'job.json');
const STATUS_FILE = path.join(JOB_DIR, 'status.json');
const STOP_FILE = path.join(JOB_DIR, 'stop.flag');
const MOUSE_READY_FILE = path.join(JOB_DIR, 'mouse-ready.json');
const HEARTBEAT_FILE = path.join(JOB_DIR, 'heartbeat.json');

let lastJobId = null;
let busy = false;
let cancelled = false;
let watcher = null;
let debounce = null;
let heartbeatTimer = null;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Sleep that notices a stop request or a new job; false means interrupted. */
async function interruptibleSleep(ms) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (cancelled || stopRequested()) return false;
    await sleep(Math.min(250, end - Date.now()));
  }
  return true;
}

async function waitForMouse(meta, request) {
  const deadline = Date.now() + 45000;
  while (Date.now() < deadline) {
    if (cancelled || stopRequested()) return false;
    try {
      const ready = JSON.parse(fs.readFileSync(MOUSE_READY_FILE, 'utf8'));
      if (ready.id === meta.id && ready.step === meta.step && ready.request === request) {
        if (ready.error) throw new Error(`mouse control failed: ${ready.error}`);
        return true;
      }
    } catch (err) {
      if (err.code !== 'ENOENT' && !(err instanceof SyntaxError)) throw err;
    }
    await sleep(50);
  }
  throw new Error('mouse did not finish; typing stopped');
}

function writeStatus(payload) {
  try {
    fs.mkdirSync(JOB_DIR, { recursive: true });
    fs.writeFileSync(STATUS_FILE, JSON.stringify(Object.assign({ ts: Date.now() }, payload)));
  } catch (_) {
    /* status is best effort */
  }
}

function writeHeartbeat() {
  try {
    fs.mkdirSync(JOB_DIR, { recursive: true });
    fs.writeFileSync(HEARTBEAT_FILE, JSON.stringify({ ts: Date.now() }));
  } catch (_) {
    /* heartbeat is best effort */
  }
}

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
  try {
    fs.unlinkSync(HEARTBEAT_FILE);
  } catch (_) {
    /* already gone */
  }
}

function readJob() {
  try {
    return JSON.parse(fs.readFileSync(JOB_FILE, 'utf8'));
  } catch (_) {
    return null;
  }
}

function stopRequested() {
  try {
    return fs.existsSync(STOP_FILE);
  } catch (_) {
    return false;
  }
}

function samePath(a, b) {
  try {
    return path.resolve(a).toLowerCase() === path.resolve(b).toLowerCase();
  } catch (_) {
    return false;
  }
}

function divergenceError(actual, want) {
  let at = 0;
  const max = Math.min(actual.length, want.length);
  while (at < max && actual[at] === want[at]) at++;
  return new Error(
    `typed text diverged from source at char ${at} ` +
    `(got ${JSON.stringify(actual.slice(at, at + 12))}, wanted ${JSON.stringify(want.slice(at, at + 12))})`
  );
}

/**
 * Replay a keystroke plan produced by typer.py.
 *
 * The plan is a flat list of ops:
 *   { op: 'type', t: 'a', ms: 91 }   wait ms, then type the character
 *   { op: 'backspace', ms: 80 }      wait ms, then delete left
 *   { op: 'wait', ms: 240 }          pause only
 *
 * All the timing and typo decisions live in Python so a run can be verified without
 * an editor. This side just presses the keys.
 */
function trace(enabled, entry) {
  if (!enabled) return;
  try {
    fs.appendFileSync(path.join(JOB_DIR, 'trace.log'), JSON.stringify(entry) + '\n');
  } catch (_) {}
}

async function replayPlan(filePath, ops, countdownMs, traceOn, expect, meta) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      return await replayOnce(filePath, ops, countdownMs, traceOn, expect, meta, attempt > 0);
    } catch (err) {
      const message = String((err && err.message) || err);
      // A closed editor mid-file would otherwise abort the whole job. Clear the file and
      // retype it from the start; the plan is deterministic, so the result is identical.
      if (attempt === 0 && /closed editors/i.test(message)) {
        trace(true, { event: 'retype', file: path.basename(filePath), reason: message });
        continue;
      }
      throw err;
    }
  }
  return false;
}

async function replayOnce(filePath, ops, countdownMs, traceOn, expect, meta, retry) {
  const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(filePath));
  const editor = await vscode.window.showTextDocument(doc, {
    preview: false,
    viewColumn: vscode.ViewColumn.One
  });
  await vscode.commands.executeCommand('workbench.action.focusActiveEditorGroup');

  const existing = doc.getText();
  if (existing.length > 0) {
    const applied = await editor.edit((b) =>
      b.delete(new vscode.Range(doc.positionAt(0), doc.positionAt(existing.length)))
    );
    if (!applied) throw new Error('could not clear the file');
    const home = new vscode.Position(0, 0);
    editor.selection = new vscode.Selection(home, home);
  }

  // The file is open and empty; the mouse choreographer uses this window to click the
  // editor and bring the window to the front before the first keystroke.
  meta.mouseSequence = (meta.mouseSequence ?? -1) + 1;
  writeStatus({
    id: meta.id,
    state: 'ready',
    step: meta.step,
    of: meta.of,
    file: path.basename(filePath),
    request: meta.mouseSequence
  });
  await sleep(retry ? Math.min(countdownMs, 600) : countdownMs);
  if (meta.mouseSync && !(await waitForMouse(meta, meta.mouseSequence))) return false;

  writeStatus({
    id: meta.id,
    state: 'typing',
    step: meta.step,
    of: meta.of,
    file: path.basename(filePath),
    done: 0,
    total: ops.length
  });

  let offset = 0;
  let lastReport = 0;
  // Source chars that should be in the buffer once any typo in progress is repaired.
  // Ops flagged `wrong` are deliberate typos and do not advance it.
  let cleanLen = 0;
  const interval = () => meta.mouseMinMs + Math.random() * (meta.mouseMaxMs - meta.mouseMinMs);
  let nextMove = meta.mouseSync && meta.mouseDrift ? Date.now() + interval() : Infinity;

  async function waitBeforeOp(ms, done) {
    let remaining = ms;
    while (true) {
      if (cancelled || stopRequested()) return false;
      if (Date.now() >= nextMove) {
        const request = ++meta.mouseSequence;
        writeStatus({
          id: meta.id, state: 'mouse', step: meta.step, of: meta.of,
          file: path.basename(filePath), done, total: ops.length, request
        });
        if (!(await waitForMouse(meta, request))) return false;
        writeStatus({
          id: meta.id, state: 'typing', step: meta.step, of: meta.of,
          file: path.basename(filePath), done, total: ops.length
        });
        nextMove = Date.now() + interval();
      }
      if (remaining <= 0) return true;
      const duration = Math.min(remaining, nextMove - Date.now());
      const start = Date.now();
      if (!(await interruptibleSleep(duration))) return false;
      remaining -= Math.min(remaining, Date.now() - start);
    }
  }

  for (let i = 0; i < ops.length; i++) {
    if (cancelled) return false;
    if (stopRequested()) {
      cancelled = true;
      return false;
    }

    const op = ops[i];

    if (!(await waitBeforeOp(op.ms || 0, i))) {
      cancelled = true;
      return false;
    }
    if (op.op === 'wait') continue;

    if (traceOn) {
      trace(true, {
        i,
        op: op.op,
        t: op.t || '',
        before: doc.getText(),
        offset,
        sel: doc.offsetAt(editor.selection.active)
      });
    }

    if (op.op === 'backspace') {
      const pos = doc.positionAt(offset);
      if (pos.character > 0) {
        await vscode.commands.executeCommand('deleteLeft');
        if (doc.offsetAt(editor.selection.active) === offset) {
          // deleteLeft went nowhere (focus or a widget swallowed it). Delete directly.
          const from = doc.positionAt(offset - 1);
          const applied = await editor.edit((b) => b.delete(new vscode.Range(from, pos)));
          if (!applied) throw new Error('editor rejected a backspace edit');
          editor.selection = new vscode.Selection(from, from);
        }
      }
    } else if (op.op === 'type') {
      if (op.t === '\n') {
        const pos = doc.positionAt(offset);
        const applied = await editor.edit((b) => b.insert(pos, '\n'));
        if (!applied) throw new Error('editor rejected a newline edit');
        const eolLen = doc.eol === vscode.EndOfLine.CRLF ? 2 : 1;
        const np = doc.positionAt(offset + eolLen);
        editor.selection = new vscode.Selection(np, np);
      } else {
        if (vscode.window.activeTextEditor !== editor) {
          await vscode.window.showTextDocument(doc, { preview: false });
          await vscode.commands.executeCommand('workbench.action.focusActiveEditorGroup');
          await sleep(120);
        }
        await vscode.commands.executeCommand('type', { text: op.t });
        if (doc.offsetAt(editor.selection.active) === offset) {
          // `type` was swallowed — almost always an open suggest widget. Close it and
          // insert the character directly so a run can never stall silently.
          try {
            await vscode.commands.executeCommand('hideSuggestWidget');
          } catch (_) {
            /* older builds name it differently */
          }
          const at = doc.positionAt(offset);
          const applied = await editor.edit((b) => b.insert(at, op.t));
          if (!applied) throw new Error(`editor rejected inserting ${JSON.stringify(op.t)}`);
          const np = doc.positionAt(offset + op.t.length);
          editor.selection = new vscode.Selection(np, np);
        }
      }
    }

    // Never trust arithmetic on offsets: the document owns the cursor, so read it back.
    offset = doc.offsetAt(editor.selection.active);
    if (op.op === 'type' && op.wrong !== true) cleanLen += 1;

    // Catch a stalled run in seconds instead of minutes. A typo in progress makes the
    // buffer legitimately differ from the source, so only compare once it has caught up
    // again (offset === cleanLen: wrong chars backspaced and retyped correctly).
    if (typeof expect === 'string' && offset === cleanLen && i % 32 === 0) {
      const actual = doc.getText().replace(/\r\n/g, '\n');
      const want = expect.slice(0, cleanLen);
      if (actual !== want) throw divergenceError(actual, want);
    }

    if (traceOn) {
      trace(true, {
        i: 'after',
        text: doc.getText(),
        offset,
        sel: doc.offsetAt(editor.selection.active)
      });
    }

    const here = doc.positionAt(offset);
    editor.revealRange(
      new vscode.Range(here, here),
      vscode.TextEditorRevealType.InCenterIfOutsideViewport
    );

    if (Date.now() - lastReport > 250) {
      lastReport = Date.now();
      writeStatus({
        id: meta.id,
        state: 'typing',
        step: meta.step,
        of: meta.of,
        file: path.basename(filePath),
        done: i,
        total: ops.length
      });
    }
  }

  if (typeof expect === 'string') {
    const actual = doc.getText().replace(/\r\n/g, '\n');
    const want = expect.replace(/\r\n/g, '\n');
    if (actual !== want) throw divergenceError(actual, want);
  }

  await doc.save();

  writeStatus({
    id: meta.id,
    state: 'typing',
    step: meta.step,
    of: meta.of,
    file: path.basename(filePath),
    done: ops.length,
    total: ops.length
  });
  return true;
}

async function runCommand(command, waitMs) {
  const term = vscode.window.createTerminal({ name: 'Code Typer' });
  term.show();
  await sleep(500);
  term.sendText(command, true);
  await sleep(waitMs);
}

async function runJob(job) {
  if (busy) return;

  if (stopRequested()) {
    writeStatus({ id: job.id, state: 'stopped' });
    return;
  }

  if (!vscode.workspace.isTrusted) {
    writeStatus({
      id: job.id,
      state: 'untrusted',
      message: 'workspace opened in Restricted Mode'
    });
    return;
  }

  busy = true;
  cancelled = false;

  const total = job.steps.length;
  writeStatus({ id: job.id, state: 'running', step: 0, of: total });

  try {
    for (let i = 0; i < job.steps.length; i++) {
      const step = job.steps[i];
      if (cancelled) break;

      writeStatus({ id: job.id, state: 'running', step: i + 1, of: total, file: step.file });

      const ok = await replayPlan(
        path.join(job.workspace, step.file),
        step.ops,
        job.countdownMs || 0,
        job.trace === true,
        step.expect,
        {
          id: job.id, step: i + 1, of: total, mouseSync: job.mouseSync === true,
          mouseDrift: job.mouseDrift === true, mouseMinMs: job.mouseMinMs,
          mouseMaxMs: job.mouseMaxMs
        }
      );
      if (!ok) {
        writeStatus({ id: job.id, state: 'stopped', step: i + 1, of: total });
        return;
      }

      if (step.run) {
        writeStatus({
          id: job.id,
          state: 'running',
          step: i + 1,
          of: total,
          file: step.file,
          running: true
        });
        await runCommand(step.run, step.run_wait_ms);
      }
    }
    writeStatus({ id: job.id, state: 'done', step: total, of: total });
  } catch (err) {
    writeStatus({ id: job.id, state: 'error', message: String((err && err.message) || err) });
  } finally {
    busy = false;
  }
}

function handleJob() {
  const job = readJob();
  if (!job || !job.id || !Array.isArray(job.steps)) return;

  const folders = vscode.workspace.workspaceFolders;
  if (!folders || folders.length === 0) return;
  if (!samePath(folders[0].uri.fsPath, job.workspace)) return;

  if (job.id === lastJobId) return;
  lastJobId = job.id;
  runJob(job);
}

function schedule() {
  if (debounce) clearTimeout(debounce);
  debounce = setTimeout(() => {
    debounce = null;
    handleJob();
  }, 300);
}

function activate(context) {
  context.subscriptions.push(
    vscode.commands.registerCommand('code-typer.stop', () => {
      cancelled = true;
      writeStatus({ state: 'stopped' });
    }),
    vscode.commands.registerCommand('code-typer.run', () => {
      lastJobId = null;
      handleJob();
    })
  );

  try {
    fs.mkdirSync(JOB_DIR, { recursive: true });
    watcher = fs.watch(JOB_DIR, (_event, filename) => {
      if (!filename || filename === 'job.json') schedule();
    });
    context.subscriptions.push({ dispose: () => watcher && watcher.close() });
  } catch (_) {
    /* fall back to the startup check below */
  }

  writeHeartbeat();
  heartbeatTimer = setInterval(writeHeartbeat, 1000);
  if (heartbeatTimer && typeof heartbeatTimer.unref === 'function') heartbeatTimer.unref();
  context.subscriptions.push({ dispose: stopHeartbeat });

  handleJob();
}

function deactivate() {
  cancelled = true;
  stopHeartbeat();
  if (watcher) watcher.close();
}

module.exports = { activate, deactivate };
