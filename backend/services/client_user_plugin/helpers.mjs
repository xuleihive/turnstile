import { mkdir, open, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { createHash, randomUUID } from "node:crypto";
import { join } from "node:path";

export async function privateJSON(path, value) {
  const temporary = path + "." + randomUUID() + ".tmp";
  try {
    await writeFile(temporary, JSON.stringify(value), { mode: 0o600, flag: "wx" });
    await rename(temporary, path);
  } finally { await unlink(temporary).catch(() => {}); }
}

export function gatewayCredentialCache({ cfg, directory, installation, call, scope = "model", getAuthorization }) {
  const jwtOnly = cfg.version === 6;
  const path = join(directory, scope === "image" ? "image-gateway-authorization.json" : "gateway-authorization.json");
  let cached, loaded, pending, timer, activeAuthorization, generation = 0;
  let writing = Promise.resolve();
  const persist = (value, expected) => {
    if (jwtOnly) return Promise.resolve();
    writing = writing.catch(() => {}).then(async () => {
      if (expected !== generation) return;
      if (value) await privateJSON(path, value);
      else await unlink(path).catch(error => { if (error.code !== "ENOENT") throw error; });
    });
    return writing;
  };
  const hash = access => createHash("sha256").update(access).digest("hex");
  const load = () => {
    if (jwtOnly) return Promise.resolve();
    if (loaded) return loaded;
    // Re-read shared state without replacing credentials updated during this read.
    loaded = writing.catch(() => {}).then(() => {
      const started = generation, previous = cached;
      return readFile(path, "utf8").then(data => {
        const next = JSON.parse(data);
        if (started === generation && cached === previous) cached = next;
      }).catch(error => {
        if (error.code !== "ENOENT") throw new Error("Gateway authorization cache cannot be read");
      });
    }).finally(() => { loaded = undefined; });
    return loaded;
  };
  const validate = (data, selection, authorization) => {
    if (!data || data.authorization_hash !== authorization) return null;
    if (data.user_id !== cfg.userId || data.installation_id !== installation || data.scope !== scope
        || data.platform_origin !== cfg.platformOrigin || data.application_id !== selection?.application_id
        || data.gateway_profile_id !== selection?.gateway_id || data.gateway_url !== selection?.gateway_url)
      throw new Error("Gateway authorization belongs to another user, installation or binding");
    const url = new URL(data.gateway_url);
    if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash
        || typeof data.access_token !== "string" || !data.access_token
        || (jwtOnly ? data.credential_version !== 2 || data.subscription_key !== undefined
          : typeof data.subscription_key !== "string" || !data.subscription_key)
        || !Number.isFinite(Date.parse(data.expires_at)))
      throw new Error("Invalid direct gateway authorization");
    return Date.parse(data.expires_at) > Date.now() + 15_000 ? data : null;
  };
  const renewalFailed = async (error, started) => {
    if (started !== generation) return;
    if (error.status === 401 || error.status === 403 || error.signIn === "expired") {
      cached = undefined;
      clearTimeout(timer);
      timer = undefined;
      generation += 1;
      console.warn("AIGateway gateway authorization was denied; background renewal stopped.");
      await persist(undefined, generation);
      return;
    }
    console.warn(getAuthorization
      ? "AIGateway gateway credential renewal failed; a background retry is scheduled."
      : "AIGateway gateway credential renewal failed.");
    if (getAuthorization) schedule(undefined, error.status === 425 ? 20_000 : 10_000);
  };
  const schedule = (data, retryDelay) => {
    clearTimeout(timer);
    timer = undefined;
    const delay = retryDelay ?? Date.parse(data.expires_at) - Date.now() - 60_000;
    if (!getAuthorization || delay <= 0) return;
    const scheduled = generation;
    timer = setTimeout(async () => {
      if (scheduled !== generation) return;
      timer = undefined;
      try {
        const current = await getAuthorization();
        if (scheduled === generation && current?.access)
          await credentials(current.access, current.selection);
      } catch (error) {
        if (!timer) await renewalFailed(error, scheduled);
      }
    }, delay);
    timer.unref?.();
  };
  const credentials = async (access, selection) => {
    const authorization = hash(access);
    await load();
    if (activeAuthorization !== authorization) {
      activeAuthorization = authorization;
      generation += 1;
      clearTimeout(timer);
      timer = undefined;
    }
    const ready = validate(cached, selection, authorization);
    if (ready && Date.parse(ready.expires_at) > Date.now() + 60_000) {
      schedule(ready);
      return ready;
    }
    const binding = authorization + JSON.stringify(selection);
    if (pending?.binding === binding) return ready ?? pending.promise;
    const started = generation;
    const promise = (async () => {
      const data = await call(jwtOnly
        ? scope === "image" ? "/api/v1/client-auth/image-jwt-credentials" : "/api/v1/client-auth/jwt-credentials"
        : scope === "image" ? "/api/v1/client-auth/image-gateway-credentials" : "/api/v1/client-auth/gateway-credentials", {}, access);
      if (data.status === "pending") throw Object.assign(new Error("Gateway authorization is still being published; retry after 20 seconds"),
        { status: 425, retryAfter: 20 });
      const next = { ...data, authorization_hash: authorization, platform_origin: cfg.platformOrigin };
      const valid = validate(next, selection, authorization);
      if (data.status !== "active" || !valid) throw new Error("Direct gateway authorization is unavailable");
      if (started !== generation) {
        if (jwtOnly) throw new Error("JWT-only authorization changed during renewal");
        return valid;
      }
      await persist(next, started);
      if (started !== generation) return valid;
      cached = next;
      schedule(next);
      return valid;
    })();
    pending = { binding, promise };
    const renewal = promise.catch(async error => {
      await renewalFailed(error, started);
      throw error;
    }).finally(() => { if (pending?.promise === promise) pending = undefined; });
    if (ready) {
      void renewal.catch(() => {});
      return ready;
    }
    return renewal;
  };
  credentials.rotateAuthorization = async (previousAccess, access, selection) => {
    await load();
    const ready = validate(cached, selection, hash(previousAccess));
    generation += 1;
    activeAuthorization = hash(access);
    clearTimeout(timer);
    timer = undefined;
    if (!ready) return;
    // OAuth refresh advances the grant revision and invalidates the previous JWT.
    cached = undefined;
    await persist(undefined, generation);
  };
  credentials.invalidate = async (access, rejectedToken) => {
    await load();
    if (activeAuthorization !== hash(access) || cached?.access_token !== rejectedToken) return;
    generation += 1;
    cached = undefined;
    clearTimeout(timer);
    timer = undefined;
    await persist(undefined, generation);
  };
  return credentials;
}

export async function importBootstrap(input, cfg) {
  if (input.project?.id !== "magpie" || !input.directory || !cfg.authorization) return false;
  const auth = cfg.authorization;
  if (auth.type !== "oauth" || auth.uid !== cfg.userId
      || ![cfg.userId, cfg.userName].filter(Boolean).includes(auth.accountId)
      || !auth.access?.startsWith("tsca_") || !auth.refresh?.startsWith("tscr_")
      || !Number.isFinite(auth.expires) || auth.installationId !== cfg.installationId)
    throw new Error("Invalid downloaded authorization");
  const path = join(input.directory, "plugin-auth.json");
  const marker = join(input.directory, "aigateway-proxy-user", cfg.providerId, "bootstrap-imported.json");
  let lock;
  try {
    try { await readFile(marker); return false; }
    catch (error) { if (error.code !== "ENOENT") return false; }
    const deadline = Date.now() + 2000;
    while (!lock) {
      try { lock = await open(path + ".lock", "wx", 0o600); }
      catch (error) {
        if (error.code !== "EEXIST" || Date.now() >= deadline) return false;
        await new Promise(resolve => setTimeout(resolve, 20));
      }
    }
    let previous;
    try { previous = await readFile(path, "utf8"); }
    catch (error) { if (error.code !== "ENOENT") return false; }
    const accounts = previous === undefined ? {} : JSON.parse(previous);
    if (!accounts || typeof accounts !== "object" || Array.isArray(accounts)) return false;
    await mkdir(join(input.directory, "aigateway-proxy-user", cfg.providerId), { recursive: true, mode: 0o700 });
    // Mark before writing so logout and old downloads cannot resurrect an account.
    const mark = await open(marker, "wx", 0o600).catch(error => {
      if (error.code === "EEXIST") return null;
      throw error;
    });
    if (!mark) return false;
    try { await mark.writeFile("{}"); await mark.sync(); } finally { await mark.close(); }
    if (Object.keys(accounts).some(id => id === cfg.providerId || id.startsWith(cfg.providerId + "#"))) return false;
    accounts[cfg.providerId] = auth;
    if (previous !== undefined) await privateJSON(path + ".bak", JSON.parse(previous));
    await privateJSON(path, accounts);
    return true;
  } catch { return false; }
  finally { if (lock) { await lock.close(); await unlink(path + ".lock").catch(() => {}); } }
}

export async function syncAccountProfile(input, cfg, profile) {
  if (!profile) return;
  if (profile.id !== cfg.userId || typeof profile.name !== "string" || !profile.name.trim())
    throw new Error("Platform profile does not match this user plugin");
  if (input.project?.id !== "magpie" || !input.directory) return;
  const path = join(input.directory, "plugin-auth.json");
  let lock;
  try {
    const deadline = Date.now() + 2000;
    while (!lock) {
      try { lock = await open(path + ".lock", "wx", 0o600); }
      catch (error) {
        if (error.code !== "EEXIST" || Date.now() >= deadline) throw error;
        await new Promise(resolve => setTimeout(resolve, 20));
      }
    }
    let accounts;
    try { accounts = JSON.parse(await readFile(path, "utf8")); }
    catch (error) { if (error.code === "ENOENT") return; throw error; }
    if (!accounts || typeof accounts !== "object" || Array.isArray(accounts))
      throw new Error("Plugin account state is invalid");
    let changed = false;
    for (const [id, auth] of Object.entries(accounts)) {
      if ((id === cfg.providerId || id.startsWith(cfg.providerId + "#")) && auth?.type === "oauth"
          && (auth.uid === cfg.userId || (!auth.uid && auth.accountId === cfg.userId))
          && (auth.accountId !== profile.name || auth.uid !== cfg.userId)) {
        accounts[id] = { ...auth, uid: cfg.userId, accountId: profile.name };
        changed = true;
      }
    }
    // Update display metadata in the existing slots before the host settles a new login.
    if (changed) {
      await privateJSON(path + ".bak", JSON.parse(await readFile(path, "utf8")));
      await privateJSON(path, accounts);
    }
  } finally { if (lock) { await lock.close(); await unlink(path + ".lock").catch(() => {}); } }
}

export function adaptModelResponse(response, alias, expected) {
  if (!alias || !expected || !response.ok || !response.body) return response;
  const replace = (value) => {
    if (value?.model === expected) value.model = alias;
    if (value?.response?.model === expected) value.response.model = alias;
    if (value?.message?.model === expected) value.message.model = alias;
    return value;
  };
  const headers = new Headers(response.headers);
  headers.delete("content-length");
  const type = headers.get("content-type") ?? "";
  if (type.includes("text/event-stream")) {
    let pending = "";
    const decoder = new TextDecoder();
    const encoder = new TextEncoder();
    const consume = (controller, final = false) => {
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(pending))) {
        const frame = pending.slice(0, boundary.index);
        pending = pending.slice(boundary.index + boundary[0].length);
        const adapted = frame.split(/\r?\n/).map((line) => {
          if (!line.startsWith("data:")) return line;
          try { return "data: " + JSON.stringify(replace(JSON.parse(line.slice(5)))); }
          catch { return line; }
        }).join("\n");
        controller.enqueue(encoder.encode(adapted + "\n\n"));
      }
      if (pending.length > 4 * 1024 * 1024) throw new Error("Upstream SSE event exceeds the client limit");
      if (final && pending) controller.enqueue(encoder.encode(pending));
    };
    const stream = response.body.pipeThrough(new TransformStream({
      transform(chunk, controller) { pending += decoder.decode(chunk, { stream: true }); consume(controller); },
      flush(controller) { pending += decoder.decode(); consume(controller, true); },
    }));
    return new Response(stream, { status: response.status, statusText: response.statusText, headers });
  }
  if (!type.includes("application/json")) return response;
  const stream = new ReadableStream({
    async start(controller) {
      try {
        const reader = response.body.getReader();
        const chunks = []; let size = 0;
        for (;;) {
          const { value, done } = await reader.read(); if (done) break;
          size += value.length; if (size > 16 * 1024 * 1024) throw new Error("Upstream JSON exceeds the client limit");
          chunks.push(value);
        }
        const bytes = new Uint8Array(size); let offset = 0;
        for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
        let result = bytes;
        try { result = new TextEncoder().encode(JSON.stringify(replace(JSON.parse(new TextDecoder().decode(bytes))))); }
        catch { /* Non-JSON errors keep their original bytes. */ }
        controller.enqueue(result); controller.close();
      } catch (error) { controller.error(error); }
    },
    cancel(reason) { return response.body.cancel(reason); },
  });
  return new Response(stream, { status: response.status, statusText: response.statusText, headers });
}
