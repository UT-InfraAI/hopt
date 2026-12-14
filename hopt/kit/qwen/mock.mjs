// Scripted Anthropic Messages mock: records each request body + headers in order and answers deterministically,
// so the bug and fixed builds run the same conversation and differ only where the patch changes the request.
// Main-loop replies come from SCRIPT: {"<turn tag>": [step, ...]}; the tag is found in the latest user text,
// the step index is the number of assistant messages after it. A step is {"text"?, "tools"?: [{name, input}]}.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const OUT = process.env.OUT;
const script = JSON.parse(fs.readFileSync(process.env.SCRIPT, 'utf8'));
fs.mkdirSync(OUT, { recursive: true });
let n = 0;

const textOf = (content) =>
  typeof content === 'string' ? content : (content || []).filter((b) => b.type === 'text').map((b) => b.text).join('\n');

function kindAndStep(body) {
  const msgs = body.messages || [];
  const sys = typeof body.system === 'string' ? body.system : (body.system || []).map((b) => b.text).join('');
  const lastText = textOf(msgs.at(-1)?.content);
  if (lastText.includes('[SUGGESTION MODE')) return ['suggestion', { text: '{"suggestion":"run the tests"}' }];
  if (lastText.includes('produce the <state_snapshot> XML'))
    return ['compaction', { text: '<analysis>ok</analysis>\n<state_snapshot>\n<overall_goal>Review the project files.</overall_goal>\n<key_knowledge>Files were read.</key_knowledge>\n</state_snapshot>' }];
  if (sys.includes('memory extraction') || (body.tools || []).length <= 3) return ['side', { text: 'No durable memories to save.' }];
  let u = msgs.length - 1;
  while (u >= 0 && !(msgs[u].role === 'user' && textOf(msgs[u].content).match(/\[T\d+\]/))) u--;
  const tag = u >= 0 ? textOf(msgs[u].content).match(/\[(T\d+)\]/)[1] : null;
  const steps = script[tag] || [];
  const i = msgs.slice(u + 1).filter((m) => m.role === 'assistant').length;
  return [`main-${tag}-${i}`, steps[i] || { text: 'Done.' }];
}

http
  .createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => (raw += c));
    req.on('end', () => {
      if (!req.url.includes('/messages')) { res.writeHead(404); return res.end('{}'); }
      const body = JSON.parse(raw || '{}');
      const size = Math.ceil(JSON.stringify({ s: body.system, t: body.tools, m: body.messages }).length / 3.6);
      if (req.url.includes('count_tokens')) {
        res.writeHead(200, { 'content-type': 'application/json' });
        return res.end(JSON.stringify({ input_tokens: size }));
      }
      n++;
      const [kind, step] = kindAndStep(body);
      const id = String(n).padStart(3, '0');
      fs.writeFileSync(path.join(OUT, `req-${id}.json`), JSON.stringify(body));
      fs.writeFileSync(path.join(OUT, `req-${id}.headers.json`), JSON.stringify(req.headers, null, 1));
      fs.appendFileSync(path.join(OUT, 'kinds.tsv'), `${id}\t${kind}\t${body.thinking ? JSON.stringify(body.thinking) : '-'}\t${(body.messages || []).length}\n`);
      const content = [];
      if (body.thinking && body.thinking.type !== 'disabled') content.push({ type: 'thinking', thinking: 'Considering the request.', signature: `sig${id}` });
      if (step.text) content.push({ type: 'text', text: step.text });
      (step.tools || []).forEach((t, k) =>
        content.push({ type: 'tool_use', id: `toolu_${id}_${k}`, name: t.name, input: t.input }));
      const stop = step.tools ? 'tool_use' : 'end_turn';
      const usage = { input_tokens: size, output_tokens: 20, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 };
      const msg = { id: `msg_${id}`, type: 'message', role: 'assistant', model: body.model, content: [], stop_reason: null, usage: { ...usage, output_tokens: 1 } };
      if (!body.stream) {
        res.writeHead(200, { 'content-type': 'application/json' });
        return res.end(JSON.stringify({ ...msg, content, stop_reason: stop, usage }));
      }
      const ev = [['message_start', { type: 'message_start', message: msg }]];
      content.forEach((c, i) => {
        if (c.type === 'thinking') {
          ev.push(['content_block_start', { type: 'content_block_start', index: i, content_block: { type: 'thinking', thinking: '', signature: '' } }]);
          ev.push(['content_block_delta', { type: 'content_block_delta', index: i, delta: { type: 'thinking_delta', thinking: c.thinking } }]);
          ev.push(['content_block_delta', { type: 'content_block_delta', index: i, delta: { type: 'signature_delta', signature: c.signature } }]);
        } else if (c.type === 'text') {
          ev.push(['content_block_start', { type: 'content_block_start', index: i, content_block: { type: 'text', text: '' } }]);
          ev.push(['content_block_delta', { type: 'content_block_delta', index: i, delta: { type: 'text_delta', text: c.text } }]);
        } else {
          ev.push(['content_block_start', { type: 'content_block_start', index: i, content_block: { type: 'tool_use', id: c.id, name: c.name, input: {} } }]);
          ev.push(['content_block_delta', { type: 'content_block_delta', index: i, delta: { type: 'input_json_delta', partial_json: JSON.stringify(c.input) } }]);
        }
        ev.push(['content_block_stop', { type: 'content_block_stop', index: i }]);
      });
      ev.push(['message_delta', { type: 'message_delta', delta: { stop_reason: stop, stop_sequence: null }, usage }]);
      ev.push(['message_stop', { type: 'message_stop' }]);
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      for (const [e, d] of ev) res.write(`event: ${e}\ndata: ${JSON.stringify(d)}\n\n`);
      res.end();
    });
  })
  .listen(Number(process.env.PORT || 8787), () => console.log('mock listening'));
