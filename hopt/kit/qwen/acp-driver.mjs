// Drive the real qwen CLI over ACP (stdio JSON-RPC): one session, N prompts, a pause after each turn so the
// background forks (follow-up suggestion, memory extraction) fire as they would between human turns.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
const prompts = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const child = spawn('node', ['/work/packages/cli/dist/index.js', '--acp', '--auth-type', 'anthropic', '--model', process.env.MODEL, '--yolo'],
  { cwd: '/tmp/proj', stdio: ['pipe', 'pipe', 'inherit'] });
let id = 0; const pending = new Map(); let buf = '';
const send = (method, params) => new Promise((res, rej) => { const i = ++id; pending.set(i, { res, rej }); child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: i, method, params }) + '\n'); });
child.stdout.on('data', (d) => { buf += d; let k; while ((k = buf.indexOf('\n')) >= 0) { const line = buf.slice(0, k); buf = buf.slice(k + 1); if (!line.trim()) continue; let m; try { m = JSON.parse(line); } catch { continue; }
  if (m.id !== undefined && pending.has(m.id) && (m.result !== undefined || m.error)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); }
  else if (m.method === 'session/request_permission') { const opt = m.params.options.find((o) => o.kind?.startsWith('allow')) || m.params.options[0]; child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: m.id, result: { outcome: { outcome: 'selected', optionId: opt.optionId } } }) + '\n'); }
  else if (m.method && m.id !== undefined) { child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: m.id, result: null }) + '\n'); }
} });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  await send('initialize', { protocolVersion: 1, clientCapabilities: { fs: { readTextFile: false, writeTextFile: false } } });
  const s = await send('session/new', { cwd: '/tmp/proj', mcpServers: [] });
  for (const p of prompts) {
    const r = await send('session/prompt', { sessionId: s.sessionId, prompt: [{ type: 'text', text: p }] });
    console.error('[driver] turn done:', r.stopReason);
    await sleep(Number(process.env.GAP_MS || 4000));
  }
  child.kill('SIGTERM'); setTimeout(() => process.exit(0), 1500);
})().catch((e) => { console.error('[driver] error', e); child.kill(); process.exit(1); });
