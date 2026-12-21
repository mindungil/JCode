'use strict';

const UPSTREAM_CLOSE_GRACE_MS = 1000;

// http-proxy pipes the browser socket and the code-server socket into each other. A FIN or an
// error on the browser side reaches code-server through that pipe, but socket.destroy() emits only
// 'close', which nothing forwards. The policy and expiry timers in server.js close IDE tunnels with
// socket.destroy(), so the code-server side stayed open after every forced close.
// Close the upstream socket whenever the browser socket closes.
function closeUpstreamWithClient(proxyReq, clientSocket, graceMs = UPSTREAM_CLOSE_GRACE_MS) {
  proxyReq.once('upgrade', (_proxyRes, upstreamSocket) => {
    const closeUpstream = () => {
      if (upstreamSocket.destroyed) return;
      // end() still delivers what the browser already sent, such as its close frame.
      upstreamSocket.end();
      setTimeout(() => upstreamSocket.destroy(), graceMs).unref();
    };
    if (clientSocket.destroyed) {
      closeUpstream();
      return;
    }
    clientSocket.once('close', closeUpstream);
    upstreamSocket.once('close', () => clientSocket.removeListener('close', closeUpstream));
  });
}

module.exports = { closeUpstreamWithClient, UPSTREAM_CLOSE_GRACE_MS };
