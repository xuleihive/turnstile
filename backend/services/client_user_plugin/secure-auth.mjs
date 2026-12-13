import { watch } from "node:fs";
import { mkdir, open, readFile, unlink } from "node:fs/promises";
import { createHash, randomUUID } from "node:crypto";
import { join } from "node:path";
import { systemCredentialStore } from "./keychain.mjs";

const referencePrefix = "tslocal2_";
let nativeLocks;
const expired = () => Object.assign(new Error("请重新登录 AIGateway 平台"), { signIn: "expired" });
const equal = (left, right) => JSON.stringify(left) === JSON.stringify(right);
const hostIdentity = auth => {
  if (auth?.type !== "oauth" || typeof auth.access !== "string" || auth.access.length > 2048
      || !auth.access.startsWith(referencePrefix)) return null;
  let metadata;
  try { metadata = JSON.parse(Buffer.from(auth.access.slice(referencePrefix.length), "base64url").toString("utf8")); }
  catch { return null; }
  if (!metadata || typeof metadata.uid !== "string" || typeof metadata.grantId !== "string"
      || typeof metadata.installationId !== "string" || typeof metadata.nonce !== "string"
      || !Number.isSafeInteger(metadata.generation) || metadata.generation < 1) return null;
  return { reference: auth.access, uid: metadata.uid, grantId: metadata.grantId,
    generation: metadata.generation, installationId: metadata.installationId };
};

async function optionalJSON(path) {
  try { return JSON.parse(await readFile(path, "utf8")); }
  catch (error) {
    if (error.code === "ENOENT") return null;
    if (error instanceof SyntaxError) throw new Error("Local authorization state is invalid");
    throw error;
  }
}

export function credentialService(cfg, installation) {
  return "com.turnstile.user.v2." + createHash("sha256")
    .update(JSON.stringify([cfg.platformOrigin, cfg.providerId, cfg.userId, installation])).digest("hex");
}

export async function credentialLock(directory, operation) {
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const path = join(directory, "secure-authorization.lock"), recovery = path + ".recovery";
  if (process.platform === "darwin" && typeof Bun !== "undefined") {
    if (!nativeLocks) {
      const { dlopen, toArrayBuffer } = await import("bun:ffi");
      const library = dlopen("/usr/lib/libSystem.B.dylib", {
        flock: { args: ["i32", "i32"], returns: "i32" },
        __error: { args: [], returns: "ptr" },
      });
      nativeLocks = { library, toArrayBuffer };
    }
    const file = await open(path, "a+", 0o600), deadline = Date.now() + 30_000;
    try {
      while (nativeLocks.library.symbols.flock(file.fd, 6) !== 0) {
        const error = new DataView(nativeLocks.toArrayBuffer(nativeLocks.library.symbols.__error(), 0, 4)).getInt32(0, true);
        if (error !== 35 && error !== 4) throw new Error(`Secure authorization lock is unavailable (${error})`);
        if (Date.now() >= deadline) throw new Error("Secure authorization coordination timed out");
        await new Promise(resolve => setTimeout(resolve, 20));
      }
      return await operation();
    } finally { await file.close(); }
  }
  const owner = { pid: process.pid, token: randomUUID() }, deadline = Date.now() + 30_000;
  let file;
  while (!file) {
    try {
      file = await open(path, "wx", 0o600);
      try { await file.writeFile(JSON.stringify(owner)); }
      catch (error) { await file.close(); await unlink(path); file = undefined; throw error; }
    } catch (error) {
      if (file || error.code !== "EEXIST") throw error;
      let previous;
      try {
        const content = await readFile(path, "utf8");
        previous = content === "" ? null : JSON.parse(content);
      } catch (error) { if (error.code !== "ENOENT") throw error; }
      if (previous && Number.isInteger(previous.pid) && previous.pid > 0 && typeof previous.token === "string") {
        let dead = false;
        try { process.kill(previous.pid, 0); }
        catch (error) { if (error.code === "ESRCH") dead = true; else if (error.code !== "EPERM") throw error; }
        if (dead) {
          let reaper;
          try {
            reaper = await open(recovery, "wx", 0o600);
            if (equal(await optionalJSON(path), previous)) await unlink(path);
          } catch (error) { if (error.code !== "EEXIST" && error.code !== "ENOENT") throw error; }
          finally { if (reaper) { await reaper.close(); await unlink(recovery); } }
        }
      }
      if (Date.now() >= deadline) throw new Error("Secure authorization coordination timed out");
      await new Promise(resolve => setTimeout(resolve, 20));
    }
  }
  try { return await operation(); }
  finally {
    await file.close();
    if (equal(await optionalJSON(path), owner)) await unlink(path);
  }
}

export async function readHostAuthorization(settingsDirectory, cfg) {
  const accounts = await optionalJSON(join(settingsDirectory, "plugin-auth.json"));
  if (!accounts) return null;
  if (typeof accounts !== "object" || Array.isArray(accounts)) throw new Error("Invalid host account document");
  return Object.entries(accounts).find(([id, auth]) =>
    (id === cfg.providerId || id.startsWith(cfg.providerId + "#"))
    && auth?.type === "oauth" && (auth.uid === cfg.userId || hostIdentity(auth)?.uid === cfg.userId))?.[1] ?? null;
}

function validState(state, cfg, installation) {
  if (!state || state.user_id !== cfg.userId || state.installation_id !== installation
      || !state.grant_id || !Number.isInteger(state.generation) || state.generation < 1) throw expired();
  return state;
}

export async function createSecureAuthorization({ cfg, directory, settingsDirectory, installation, call,
  store, imageStore, getHostAuth, monitor = true, onReady }) {
  const service = credentialService(cfg, installation);
  store ??= await systemCredentialStore(service);
  imageStore ??= await systemCredentialStore(service + ".images");
  getHostAuth ??= () => readHostAuthorization(settingsDirectory, cfg);
  const locked = operation => credentialLock(directory, operation);
  const matches = (auth, state) => {
    const host = hostIdentity(auth);
    return host && state?.reference === host.reference && host.uid === cfg.userId
      && host.installationId === installation && host.grantId === state.grant_id
      && host.generation === state.generation;
  };
  const forget = async state => {
    if (state && (await store.read())?.reference === state.reference) await store.remove();
    if (state && (await imageStore.read())?.reference === state.reference) await imageStore.remove();
  };
  const requireCurrent = async state => {
    const current = await store.read(), host = await getHostAuth();
    if (!matches(host, state) || !current || current.reference !== state.reference
        || current.grant_id !== state.grant_id || current.generation !== state.generation) {
      if (state.pending_host && current?.reference === state.reference
          && equal(hostIdentity(host), state.previous_host)) throw expired();
      await forget(state);
      throw expired();
    }
  };
  const handles = state => ({
    access: state.reference, refresh: state.reference, expires: state.expires, uid: cfg.userId,
    accountId: cfg.userName ?? cfg.userId, installationId: installation,
    grantId: state.grant_id, generation: state.generation,
  });
  let readyWork = Promise.resolve();
  const notifyReady = () => {
    if (!onReady) return;
    readyWork = readyWork.catch(() => {}).then(onReady).catch(() =>
      console.warn("AIGateway post-login synchronization could not be completed."));
  };
  const readCurrent = async () => {
    let state = await store.read();
    validState(state, cfg, installation);
    await requireCurrent(state);
    if (!state.access?.startsWith("tsca_") || !state.refresh?.startsWith("tscr_")
        || !Number.isFinite(state.expires)) throw new Error("Invalid secure OAuth authorization");
    if (state.pending_host) {
      state = { ...state, pending_host: false, previous_host: null };
      await store.write(state);
      await requireCurrent(state);
      notifyReady();
    }
    return state;
  };
  let observer, observing = Promise.resolve();
  const observe = () => {
    if (!monitor || observer) return;
    observer = watch(settingsDirectory, { persistent: false }, (_event, name) => {
      if (name && String(name) !== "plugin-auth.json") return;
      observing = observing.catch(() => {}).then(() => locked(async () => {
        const state = await store.read(), auth = await getHostAuth();
        if (!state) return;
        if (matches(auth, state)) {
          if (state.pending_host) {
            const settled = { ...state, pending_host: false, previous_host: null };
            await store.write(settled);
            await requireCurrent(settled);
            notifyReady();
          }
          return;
        }
        if (state.pending_host && equal(hostIdentity(auth), state.previous_host)) return;
        await forget(state);
        if (state.access) {
          try { await call("/api/v1/client-auth/revoke", {}, state.access); }
          catch { console.warn("AIGateway signed out locally; remote revocation could not be confirmed."); }
        }
      })).catch(() => console.warn("AIGateway secure account change could not be processed."));
    });
  };
  return {
    async expectedHost() { return hostIdentity(await getHostAuth()); },
    async adopt(data, expectedHost) {
      const identity = validState(await call("/api/v1/client-auth/session-state", undefined, data.access_token), cfg, installation);
      if (data.credential_version !== 2 || data.grant_id !== identity.grant_id
          || data.installation_id !== installation || !data.access_token?.startsWith("tsca_")
          || !data.refresh_token?.startsWith("tscr_")) throw new Error("Invalid JWT-only login response");
      return locked(async () => {
        if (!equal(hostIdentity(await getHostAuth()), expectedHost)) throw expired();
        const previous = await store.read();
        const reference = referencePrefix + Buffer.from(JSON.stringify({
          uid: cfg.userId, grantId: identity.grant_id, installationId: installation,
          generation: identity.generation, nonce: randomUUID(),
        })).toString("base64url");
        const state = { ...identity, reference,
          access: data.access_token, refresh: data.refresh_token,
          expires: Date.now() + data.expires_in * 1000, pending_host: true, previous_host: expectedHost };
        await store.write(state);
        for (const name of ["gateway-authorization.json", "image-gateway-authorization.json"]) {
          const path = join(directory, name), legacy = await optionalJSON(path);
          if (legacy?.user_id === cfg.userId && legacy.installation_id === installation
              && identity.retired_grant_ids?.includes(legacy.grant_id)) await unlink(path);
        }
        if ((await imageStore.read())?.reference === previous?.reference) await imageStore.remove();
        if (!equal(hostIdentity(await getHostAuth()), expectedHost)) {
          await forget(state);
          throw expired();
        }
        observe();
        return handles(state);
      });
    },
    async current({ refresh = true } = {}) {
      return locked(async () => {
        let state = await readCurrent();
        observe();
        if (state.expires <= Date.now() + 60_000) {
          if (!refresh) throw expired();
          const hex = createHash("sha256").update(state.refresh).digest("hex").slice(0, 32);
          const requestId = `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
          let data;
          try {
            data = await call("/api/v1/client-auth/token", {
              grant_type: "refresh_token", refresh_token: state.refresh, request_id: requestId,
            });
          } catch (error) {
            if (error.signIn === "expired" || error.status === 401 || error.status === 403)
              await forget(state);
            throw error;
          }
          const identity = validState(await call("/api/v1/client-auth/session-state", undefined, data.access_token), cfg, installation);
          await requireCurrent(state);
          if (identity.grant_id !== state.grant_id || identity.generation !== state.generation) {
            await forget(state);
            throw expired();
          }
          if (!data.access_token?.startsWith("tsca_") || !data.refresh_token?.startsWith("tscr_")
              || !Number.isFinite(data.expires_in) || data.expires_in <= 0)
            throw new Error("Invalid secure OAuth refresh response");
          state = { ...state, access: data.access_token, refresh: data.refresh_token,
            expires: Date.now() + data.expires_in * 1000, pending_host: false };
          await store.write(state);
          await requireCurrent(state);
          if ((await imageStore.read())?.reference === state.reference) {
            try {
              const capability = await call("/api/v1/client-runtime/image-capabilities", {}, state.access);
              await requireCurrent(state);
              if (!capability.key?.startsWith("tsci_") || !Number.isFinite(capability.expires_in))
                throw new Error("Invalid image-only capability");
              await imageStore.write({ reference: state.reference, grant_id: state.grant_id,
                generation: state.generation, user_id: cfg.userId, installation_id: installation,
                capability: capability.key, expires: Date.now() + capability.expires_in * 1000 });
              await requireCurrent(state);
            } catch (error) {
              if (error.signIn === "expired") throw error;
              console.warn("AIGateway image capability renewal failed; refresh models to retry.");
            }
          }
        }
        return { ...state, type: "oauth" };
      });
    },
    async hostHandles() { return handles(await this.current()); },
    async assertCurrent(auth) {
      return locked(async () => {
        const state = await readCurrent();
        if (auth.reference !== state.reference || auth.access !== state.access
            || auth.grant_id !== state.grant_id || auth.generation !== state.generation) throw expired();
      });
    },
    async publishImage(auth, capability) {
      return locked(async () => {
        const state = await readCurrent();
        if (state.reference !== auth.reference || state.access !== auth.access) throw expired();
        if (!capability.key?.startsWith("tsci_") || !Number.isFinite(capability.expires_in))
          throw new Error("Invalid image-only capability");
        await imageStore.write({ reference: state.reference, grant_id: state.grant_id,
          generation: state.generation, user_id: cfg.userId, installation_id: installation,
          capability: capability.key, expires: Date.now() + capability.expires_in * 1000 });
        await requireCurrent(state);
      });
    },
    close() { observer?.close(); },
  };
}

export async function readSecureImageAuthorization(state, { imageStore, getHostAuth } = {}) {
  const cfg = { platformOrigin: state.platformOrigin, providerId: state.providerId, userId: state.userId };
  imageStore ??= await systemCredentialStore(credentialService(cfg, state.installationId) + ".images");
  getHostAuth ??= () => readHostAuthorization(state.settingsDirectory, cfg);
  const auth = await imageStore.read(), host = hostIdentity(await getHostAuth());
  if (!auth || !host || auth.reference !== host.reference || auth.reference !== state.accountReference
      || auth.user_id !== state.userId || auth.installation_id !== state.installationId
      || auth.grant_id !== host.grantId || auth.generation !== host.generation
      || auth.expires <= Date.now() + 15_000 || !auth.capability?.startsWith("tsci_")) throw expired();
  return auth;
}
