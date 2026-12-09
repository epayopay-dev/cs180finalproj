// Self-check for server.py: the relay at /ws, and that the public port (8021 here, 8001 normally) serves the game and nothing else.
// It starts its own server, on 8020 and 8021. Run: node relay_test.mjs
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import net from 'node:net';

const server = spawn('python3', ['server.py', '8020'], { cwd: import.meta.dirname, stdio: ['ignore', 'pipe', 'ignore'] });
await new Promise((ok, fail) => (server.stdout.once('data', ok), server.once('exit', () => fail(new Error('server.py did not start: is port 8020 or 8021 taken?')))));
try {
  const open = port => new Promise((ok, fail) => {
    const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`), inbox = [];
    ws.onmessage = e => inbox.push(JSON.parse(e.data));
    ws.onopen = () => ok({ ws, inbox });
    ws.onerror = fail;
  });
  const next = async (c, type) => {
    for (let i = 0; i < 100; i++, await new Promise(r => setTimeout(r, 20))) {
      const k = c.inbox.findIndex(m => m.type === type);
      if (k >= 0) return c.inbox.splice(k, 1)[0];
    }
    throw new Error(`no ${type} message`);
  };
  // The first one there hosts. Messages reach the others stamped with who really sent them, short or long.
  const a = await open(8020), b = await open(8021);
  const wa = await next(a, 'welcome'), wb = await next(b, 'welcome');
  assert.equal(wa.host, wa.id);
  assert.equal(wb.host, wa.id, 'the first one there hosts');
  for (const n of [10, 200, 70000]) {
    b.ws.send(JSON.stringify({ type: 'me', from: wa.id, text: 'é'.repeat(n) }));
    const got = await next(a, 'me');
    assert.equal(got.from, wb.id, 'no speaking for someone else');
    assert.equal(got.text.length, n);
  }
  assert.equal(b.inbox.length, 0, 'nothing comes back to the sender');
  // When the host goes, everyone is told, and the next oldest hosts.
  a.ws.close();
  const left = await next(b, 'leave');
  assert.equal(left.from, wa.id);
  assert.equal(left.host, wb.id);
  b.ws.close();

  // The public port: the game, its characters and maps, but not scanning, the recordings or anything else.
  const status = async (path, init) => (await fetch(`http://127.0.0.1:8021${path}`, init)).status;
  const raw = (path, port = 8021) => new Promise(ok => { // fetch() would tidy the '..' away first
    let reply = '';
    const s = net.connect(port, '127.0.0.1', () => s.write(`GET ${path} HTTP/1.0\r\n\r\n`));
    s.on('data', d => (reply += d)).on('end', () => ok(+reply.split(' ')[1]));
  });
  const [character] = await (await fetch('http://127.0.0.1:8021/characters')).json();
  for (const path of ['/', '/viewer.html', '/game.mjs', '/anims/walk.fbx', `/${character.obj}`, '/map/exports/dummy/manifest.json', '/map/exports/splats/splat1/room.json']) assert.equal(await status(path), 200, path);
  for (const path of ['/server.py', '/scan', `/${character.obj.split('/').slice(0, 2).join('/')}/input.mov`, '/people_videos/']) assert.equal(await status(path), 404, path);
  assert.equal(await status('/scan?ext=mov&name=x', { method: 'POST', body: 'x' }), 404, 'no scanning');
  assert.equal(await raw('/map/exports/../../avatar/server.py'), 404, 'out of map/ with ..');
  assert.equal(await raw('/anims/%2e%2e/server.py'), 404, 'out of anims/ with an encoded ..');
  // And the local port still maps /map/ to the project's map/ folder, without the same way out.
  assert.equal((await fetch('http://127.0.0.1:8020/map/exports/dummy/manifest.json')).status, 200);
  assert.equal(await raw('/map/../avatar/server.py', 8020), 404, 'local: /map/.. is not a way into the parent folder');
} finally {
  server.kill();
}
console.log('relay_test: PASS');
