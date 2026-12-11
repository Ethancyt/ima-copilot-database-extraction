/* Independent IMA Python test connector. Session material stays in this page. */
(() => {
  "use strict";
  const settings = __IMA_PYTHON_SETTINGS__;
  if (location.origin !== settings.origin || globalThis.__imaPythonInstalled) return;
  globalThis.__imaPythonInstalled = true;
  const allowed = new Set([
    "/cgi-bin/knowledge_tab_reader/get_home_page_data",
    "/cgi-bin/knowledge_tab_reader/get_knowledge_base_list",
    "/cgi-bin/knowledge_tab_reader/get_knowledge_list",
    "/cgi-bin/file_manager/check_media_access_perm",
    "/cgi-bin/s/file_manager/get_media"
  ]);
  const originalFetch = window.fetch.bind(window);
  let credentials = null, generation = 0, socket = null, stopped = false;
  let busy = false;
  const nativeReady = () => typeof globalThis.chrome?.imaFrame?.invokeWithCallback === "function";
  const state = () => ({type: "state", native: nativeReady(), session: !!credentials, generation,
    version: globalThis.chrome?.runtime?.getManifest?.().version || "unknown"});
  const send = value => { if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(value)); };
  // Observe only the app's existing authenticated requests; never return their headers.
  const observedFetch = function(input, init) {
    try {
      const url = new URL(typeof input === "string" ? input : input.url, location.href);
      if (url.origin === "https://ima.qq.com" && url.pathname.startsWith("/cgi-bin/")) {
        const headers = new Headers(input instanceof Request ? input.headers : undefined);
        if (init?.headers) new Headers(init.headers).forEach((value, key) => headers.set(key, value));
        const cookie = headers.get("x-ima-cookie"), bkn = headers.get("x-ima-bkn") || "";
        if (cookie && (!credentials || cookie !== credentials.cookie || bkn !== credentials.bkn)) {
          credentials = {cookie, bkn}; generation++; send(state());
        }
      }
    } catch { /* Never interfere with IMA's own requests. */ }
    return originalFetch(input, init);
  };
  window.fetch = observedFetch;
  function error(code) { const e = new Error(code); e.safeCode = code; return e; }
  async function invoke(action, params) {
    if (!nativeReady()) throw error("NATIVE_UNAVAILABLE");
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(error("NATIVE_TIMEOUT")), 15000);
      try {
        chrome.imaFrame.invokeWithCallback({action, params: JSON.stringify(params)}, result => {
          clearTimeout(timer);
          if (!result || result.code !== 0) reject(error("NATIVE_OPERATION_FAILED"));
          else resolve(result.data);
        });
      } catch { clearTimeout(timer); reject(error("NATIVE_OPERATION_FAILED")); }
    });
  }
  async function perform(command) {
    if (!allowed.has(command.path)) throw error("OPERATION_NOT_ALLOWED");
    if (!credentials) throw error("LOGIN_REQUIRED");
    if (command.generation !== generation) throw error("SESSION_CHANGED");
    const epoch = generation, auth = credentials;
    const headers = {"Content-Type": "application/json", "Accept": "application/json",
      "from_browser_ima": "1", "extension_version": state().version,
      "x-ima-cookie": auth.cookie, "x-ima-bkn": auth.bkn};
    let body = JSON.stringify(command.payload || {});
    const secure = command.path === "/cgi-bin/s/file_manager/get_media";
    if (secure) {
      let envelope;
      try { envelope = JSON.parse(await invoke("encryptData", {data: body})); }
      catch (e) { throw e.safeCode ? e : error("CRYPTO_ENVELOPE_INVALID"); }
      const mode = Number(envelope.x_ima_cm);
      if (typeof envelope.data !== "string" || ![1, 2].includes(mode)) throw error("CRYPTO_ENVELOPE_INVALID");
      headers["x-ima-cm"] = String(mode);
      const value = mode === 1 ? envelope.x_ima_ckey : envelope.x_ima_ctk;
      if (typeof value !== "string" || !value) throw error("CRYPTO_ENVELOPE_INVALID");
      headers[mode === 1 ? "x-ima-ckey" : "x-ima-ctk"] = value;
      body = envelope.data;
    }
    if (epoch !== generation) throw error("SESSION_CHANGED");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 30000);
    let response, text;
    try {
      response = await originalFetch("https://ima.qq.com" + command.path,
        {method: "POST", credentials: "include", headers, body, signal: controller.signal, redirect: "error"});
      text = await response.text();
    } catch { throw error("NETWORK_FAILED"); }
    finally { clearTimeout(timer); }
    if (epoch !== generation) throw error("SESSION_CHANGED");
    if (response.status === 401) { credentials = null; generation++; send(state()); throw error("LOGIN_REQUIRED"); }
    if (response.status === 403) throw error("PERMISSION_DENIED");
    if (response.status === 429) throw error("RATE_LIMITED");
    if (!response.ok) throw error("HTTP_" + response.status);
    if (text.length > 6000000) throw error("RESPONSE_TOO_LARGE");
    if (secure) {
      const token = response.headers.get("x-ima-ctk"), expiry = response.headers.get("x-ima-ctk-expire");
      if (!!token !== !!expiry) throw error("CRYPTO_TOKEN_INVALID");
      if (token) {
        if (!Number.isFinite(Number(expiry)) || Number(expiry) <= 0) throw error("CRYPTO_TOKEN_INVALID");
        await invoke("setCryptoToken", {token, expire: Number(expiry)});
      }
      text = await invoke("decryptData", {data: text});
    }
    let data;
    try { data = JSON.parse(text); } catch { throw error("RESPONSE_NOT_JSON"); }
    for (const name of ["code", "retcode", "ret"]) {
      if (data?.[name] !== undefined && Number(data[name]) !== 0) {
        if (Number(data[name]) === 600001) { credentials = null; generation++; send(state()); throw error("LOGIN_REQUIRED"); }
        throw error("BUSINESS_" + String(data[name]).replace(/[^0-9-]/g, "").slice(0, 12));
      }
    }
    if (epoch !== generation) throw error("SESSION_CHANGED");
    return data;
  }
  function connect() {
    if (stopped) return;
    const connection = new WebSocket(settings.endpoint);
    socket = connection;
    connection.onopen = () => { send({type: "hello", token: settings.token}); send(state()); };
    connection.onmessage = async event => {
      let command;
      try { command = JSON.parse(event.data); } catch { return; }
      if (command.type === "stop") {
        stopped = true; credentials = null; clearInterval(heartbeat);
        if (window.fetch === observedFetch) window.fetch = originalFetch;
        connection.close(); return;
      }
      if (command.type !== "request" || typeof command.id !== "string") return;
      if (busy) { send({type: "result", id: command.id, ok: false, code: "BUSY"}); return; }
      busy = true;
      try { const data = await perform(command); send({type: "result", id: command.id, ok: true, data}); }
      catch (e) { send({type: "result", id: command.id, ok: false, code: e.safeCode || "OPERATION_FAILED"}); }
      finally { busy = false; }
    };
    connection.onclose = () => { if (!stopped) setTimeout(connect, 2000); };
    connection.onerror = () => { /* Do not emit URLs, headers, or response bodies. */ };
  }
  const heartbeat = setInterval(() => send(state()), 2000);
  connect();
})();
