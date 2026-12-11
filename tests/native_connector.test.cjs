// Synthetic renderer/native-bridge contract tests. No IMA runtime or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

(async () => {
  const messages = [], requests = [], actions = [];
  class Socket {
    static OPEN = 1;
    constructor() { this.readyState = 1; Socket.instance = this; }
    send(value) { messages.push(JSON.parse(value)); }
    close() { this.readyState = 3; }
  }
  const responseData = {code: 0, results: []};
  const context = {
    location: {origin: 'chrome-extension://fixture', href: 'chrome-extension://fixture/index.html'},
    chrome: {runtime: {getManifest: () => ({version: 'fixture'})}, imaFrame: {
      invokeWithCallback({action, params}, callback) {
        actions.push(action);
        assert.doesNotThrow(() => JSON.parse(params));
        if (action === 'encryptData') callback({code: 0, data: JSON.stringify({x_ima_cm: 2, x_ima_ctk: 'fake-crypto', data: 'encrypted-body'})});
        else if (action === 'decryptData') callback({code: 0, data: JSON.stringify({code: 0, action: 1, jump_url: 'https://file.ima.qq.com/test.pdf'})});
        else callback({code: 0});
      }
    }},
    URL, Headers, Request, Response, AbortController, WebSocket: Socket,
    setTimeout, clearTimeout, setInterval: () => 1, clearInterval: () => {},
    fetch: async (url, init) => {
      requests.push({url: typeof url === 'string' ? url : url.url, init});
      if (String(url).endsWith('/get_media')) return new Response('encrypted-response', {headers: {'x-ima-ctk': 'refreshed-fake', 'x-ima-ctk-expire': '900'}});
      return new Response(JSON.stringify(responseData));
    }
  };
  context.window = context;
  const source = fs.readFileSync(path.join(__dirname, '..', 'native_connector.js'), 'utf8')
    .replace('__IMA_PYTHON_SETTINGS__', JSON.stringify({origin: context.location.origin, endpoint: 'ws://127.0.0.1:1', token: 'fake-pairing'}));
  vm.runInNewContext(source, context);
  Socket.instance.onopen();
  assert.equal(messages[0].token, 'fake-pairing');
  await context.fetch(new Request('https://ima.qq.com/cgi-bin/normal-ui', {headers: {'x-ima-cookie': 'fake-session', 'x-ima-bkn': 'fake-bkn'}}));
  assert.equal(messages.at(-1).session, true);
  async function command(id, api) {
    await Socket.instance.onmessage({data: JSON.stringify({type: 'request', id, path: api, payload: {}, generation: 1})});
    return messages.find(m => m.id === id);
  }
  assert.equal((await command('catalog', '/cgi-bin/knowledge_tab_reader/get_home_page_data')).ok, true);
  assert.equal(requests.at(-1).init.headers['x-ima-cookie'], 'fake-session');
  const count = requests.length;
  assert.equal((await command('forbidden', '/cgi-bin/delete')).code, 'OPERATION_NOT_ALLOWED');
  assert.equal(requests.length, count);
  assert.equal((await command('media', '/cgi-bin/s/file_manager/get_media')).ok, true);
  assert.deepEqual(actions, ['encryptData', 'setCryptoToken', 'decryptData']);
  const visible = JSON.stringify(messages);
  for (const secret of ['fake-session', 'fake-bkn', 'fake-crypto', 'refreshed-fake']) assert(!visible.includes(secret));
  await Socket.instance.onmessage({data: JSON.stringify({type: 'stop'})});
  assert.equal(Socket.instance.readyState, 3);
  console.log('Native connector fixture passed: session observation, read allowlist, crypto delegation, and no credential exposure.');
})().catch(error => { console.error(error); process.exitCode = 1; });
