const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const { createProxyMiddleware } = require('http-proxy-middleware');
const { closeUpstreamWithClient } = require('./ws-tunnel');

const GRACE_MS = 200;

// code-server stand-in: accepts the upgrade and keeps the connection open until the peer closes it.
async function startUpstream() {
  const server = http.createServer();
  const sockets = new Set();
  server.on('upgrade', (req, socket) => {
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
    socket.on('error', () => {});
    socket.on('data', () => {});
    socket.on('end', () => socket.end());
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n');
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return { server, sockets, url: `ws://127.0.0.1:${server.address().port}` };
}

// The router's upgrade path: proxy.upgrade(req, socket, head) with the same proxy options.
async function startRouter(target, { fix }) {
  const proxy = createProxyMiddleware({
    changeOrigin: true,
    router: () => target,
    logger: { info() {}, warn() {}, error() {} },
    on: fix ? { proxyReqWs: (proxyReq, req, socket) => closeUpstreamWithClient(proxyReq, socket, GRACE_MS) } : {},
  });
  const server = http.createServer();
  const clientSockets = [];
  server.on('upgrade', (req, socket, head) => {
    clientSockets.push(socket);
    socket.on('error', () => {});
    proxy.upgrade(req, socket, head);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return { server, clientSockets, port: server.address().port };
}

async function connectClient(port) {
  const client = net.connect(port, '127.0.0.1');
  client.on('error', () => {});
  await new Promise((resolve) => client.once('connect', resolve));
  const switched = new Promise((resolve) => client.once('data', resolve));
  client.write('GET / HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
    + 'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n');
  await switched;
  return client;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await sleep(20);
  }
  return predicate();
}

async function scenario({ fix }, act) {
  const upstream = await startUpstream();
  const router = await startRouter(upstream.url, { fix });
  const client = await connectClient(router.port);
  await waitFor(() => upstream.sockets.size === 1, 1000);
  assert.equal(upstream.sockets.size, 1);
  act({ client, routerSocket: router.clientSockets[0] });
  const closed = await waitFor(() => upstream.sockets.size === 0, GRACE_MS + 800);
  client.destroy();
  for (const s of upstream.sockets) s.destroy();
  router.server.closeAllConnections();
  upstream.server.closeAllConnections();
  await Promise.all([router.server, upstream.server].map((s) => new Promise((r) => s.close(r))));
  return closed;
}

test('a tunnel the router destroys no longer stays open on the code-server side', async () => {
  const leakedWithout = !await scenario({ fix: false }, ({ routerSocket }) => routerSocket.destroy());
  assert.equal(leakedWithout, true, 'http-proxy alone should leave the upstream socket open');
  assert.equal(await scenario({ fix: true }, ({ routerSocket }) => routerSocket.destroy()), true);
});

test('a browser that closes normally still closes the code-server side', async () => {
  assert.equal(await scenario({ fix: true }, ({ client }) => client.end()), true);
});

test('a browser connection reset closes the code-server side', async () => {
  assert.equal(await scenario({ fix: true }, ({ client }) => client.resetAndDestroy()), true);
});

test('the upstream socket is closed when the browser left before the upgrade finished', async () => {
  const listeners = {};
  const proxyReq = { once: (event, fn) => { listeners[event] = fn; } };
  const clientSocket = { destroyed: true, once() { throw new Error('should not wait for close'); } };
  let ended = false;
  let destroyed = false;
  const upstreamSocket = {
    destroyed: false,
    end() { ended = true; },
    destroy() { destroyed = true; this.destroyed = true; },
    once() {},
  };
  closeUpstreamWithClient(proxyReq, clientSocket, 10);
  listeners.upgrade({}, upstreamSocket);
  assert.equal(ended, true);
  await sleep(30);
  assert.equal(destroyed, true);
});
