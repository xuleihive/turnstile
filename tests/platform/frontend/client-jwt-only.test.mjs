import { test } from "node:test";
import assert from "node:assert/strict";
import { copyFile, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { createSecureAuthorization, credentialLock, readSecureImageAuthorization } from "../../../backend/services/client_user_plugin/secure-auth.mjs";
import { gatewayCredentialCache } from "../../../backend/services/client_user_plugin/helpers.mjs";
import { generatePicture } from "../../../backend/services/client_user_plugin/images.mjs";

const execute = promisify(execFile);
const memoryStore = () => {
  let value;
  return { read: async () => structuredClone(value ?? null),
    write: async next => { value = structuredClone(next); }, remove: async () => { value = undefined; } };
};

async function fixture(context) {
  const directory = await mkdtemp(join(tmpdir(), "ts-jwt-only-"));
  context.after(() => rm(directory, { recursive: true, force: true }));
  const cfg = { version: 6, providerId: "aigateway-user-test", userId: "user", platformOrigin: "https://platform.example" };
  const identity = { user_id: "user", installation_id: "installation", grant_id: "grant", generation: 1 };
  const store = memoryStore(), imageStore = memoryStore();
  let host = null, calls = 0, requestIds = [];
  const login = { credential_version: 2, access_token: "tsca_original", refresh_token: "tscr_original",
    grant_id: identity.grant_id, installation_id: identity.installation_id, expires_in: 900 };
  const state = { directory, cfg, identity, store, imageStore, login, setHost: value => { host = value; },
    calls: () => calls, requestIds };
  state.call = async (path, body) => {
    if (path.endsWith("/session-state")) return { ...identity };
    assert.equal(path, "/api/v1/client-auth/token");
    calls += 1;
    requestIds.push(body.request_id);
    return { access_token: "tsca_rotated", refresh_token: "tscr_rotated", expires_in: 900 };
  };
  state.create = () => createSecureAuthorization({ cfg, directory, installation: "installation",
    settingsDirectory: directory, store, imageStore, monitor: false,
    getHostAuth: async () => host, call: (...args) => state.call(...args) });
  state.auth = await state.create();
  const handles = await state.auth.adopt(login, null);
  host = { ...handles, type: "oauth" };
  state.host = host;
  return state;
}

test("host receives only local references; JWTs never use the legacy credential file", async context => {
  const state = await fixture(context);
  assert.doesNotMatch(JSON.stringify(state.host), /tsca_|tscr_|subscription_key/);
  assert.equal((await state.auth.current()).access, "tsca_original");
  const selection = { application_id: "application", gateway_id: "gateway", gateway_url: "https://gateway.example/api-users" };
  await writeFile(join(state.directory, "gateway-authorization.json"), '{"access_token":"stolen-legacy","subscription_key":"stolen-key"}');
  let issued = 0;
  const credentials = gatewayCredentialCache({ cfg: state.cfg, directory: state.directory,
    installation: "installation", call: async path => {
      assert.equal(path, "/api/v1/client-auth/jwt-credentials");
      issued += 1;
      return { status: "active", credential_version: 2, scope: "model", user_id: "user",
        installation_id: "installation", application_id: "application", gateway_profile_id: "gateway",
        gateway_url: selection.gateway_url, access_token: "short-lived-jwt", expires_at: new Date(Date.now() + 900_000).toISOString() };
    } });
  const credential = await credentials("tsca_original", selection);
  assert.equal(credential.access_token, "short-lived-jwt");
  assert.equal(credential.subscription_key, undefined);
  assert.equal(issued, 1);
  assert.equal((await credentials("tsca_original", selection)).access_token, credential.access_token);
  assert.equal(await readFile(join(state.directory, "gateway-authorization.json"), "utf8"),
    '{"access_token":"stolen-legacy","subscription_key":"stolen-key"}');
  await credentials.invalidate("tsca_original", credential.access_token);
  assert.equal((await credentials("tsca_original", selection)).access_token, "short-lived-jwt");
  assert.equal(issued, 2);
  const handles = await state.auth.hostHandles();
  assert.equal(handles.access, state.host.access);
  assert.doesNotMatch(JSON.stringify(handles), /tsca_|tscr_|short-lived-jwt/);
});

test("two plugin instances coordinate one OAuth rotation and share its secure result", async context => {
  const state = await fixture(context);
  const previous = await state.store.read();
  await state.store.write({ ...previous, expires: Date.now() });
  const other = await state.create();
  const [first, second] = await Promise.all([state.auth.current(), other.current()]);
  assert.equal(state.calls(), 1);
  assert.equal(first.access, "tsca_rotated");
  assert.equal(second.access, first.access);
  assert.equal((await state.auth.hostHandles()).access, state.host.access);
  assert.equal(state.requestIds.length, 1);
});

test("old readers cannot erase a new grant awaiting host writeback; only retired caches are removed", async context => {
  const state = await fixture(context);
  await state.auth.current();
  const expected = await state.auth.expectedHost();
  const cache = join(state.directory, "gateway-authorization.json");
  await writeFile(cache, JSON.stringify({ user_id: "user", installation_id: "installation", grant_id: "grant" }));
  state.identity.grant_id = "next-grant";
  state.identity.generation = 2;
  state.identity.retired_grant_ids = ["grant"];
  const handles = await state.auth.adopt({ ...state.login, grant_id: "next-grant",
    access_token: "tsca_next", refresh_token: "tscr_next" }, expected);
  await assert.rejects(state.auth.current(), error => error.signIn === "expired");
  assert.equal((await state.store.read()).reference, handles.access);
  await assert.rejects(readFile(cache), { code: "ENOENT" });
  state.setHost({ ...handles, type: "oauth" });
  assert.equal((await state.auth.current()).access, "tsca_next");
  assert.equal((await state.store.read()).pending_host, false);
});

for (const change of ["logout", "account", "grant"]) test(`in-flight refresh cannot restore ${change}`, async context => {
  const state = await fixture(context);
  const old = await state.store.read();
  await state.store.write({ ...old, expires: Date.now() });
  let release, began;
  const started = new Promise(resolve => { began = resolve; });
  const network = new Promise(resolve => { release = resolve; });
  const original = state.call;
  state.call = async (...args) => {
    if (args[0].endsWith("/token")) { began(); await network; }
    return original(...args);
  };
  const renewal = state.auth.current();
  await started;
  let next;
  if (change === "logout") state.setHost(null);
  else {
    next = { ...old, reference: "tslocal2_new", grant_id: "new-grant", generation: 2,
      ...(change === "account" ? { user_id: "other-user" } : {}) };
    await state.store.write(next);
    state.setHost({ ...state.host, access: next.reference, refresh: next.reference,
      grantId: next.grant_id, generation: next.generation, uid: next.user_id });
  }
  release();
  await assert.rejects(renewal, error => error.signIn === "expired");
  assert.deepEqual(await state.store.read(), next ?? null);
});

test("network retries retain the refresh request id; failed secure writes have no file fallback", async context => {
  const state = await fixture(context);
  const old = await state.store.read();
  await state.store.write({ ...old, expires: Date.now() });
  const original = state.call;
  let first = true;
  state.call = async (...args) => {
    const result = await original(...args);
    if (args[0].endsWith("/token") && first) { first = false; throw new Error("Response lost"); }
    return result;
  };
  await assert.rejects(state.auth.current(), /Response lost/);
  assert.equal((await state.auth.current()).access, "tsca_rotated");
  assert.equal(state.requestIds[0], state.requestIds[1]);
  await state.store.write({ ...await state.store.read(), expires: Date.now() });
  context.mock.method(state.store, "write", async () => { throw new Error("Keychain locked"); });
  await assert.rejects(state.auth.current(), /Keychain locked/);
  assert.deepEqual(await readdir(state.directory), []);
});

test("image worker reads only its separate secure capability and sends no subscription key", async context => {
  const state = await fixture(context);
  const account = await state.auth.current();
  await state.auth.publishImage(account, { key: "tsci_image-only", expires_in: 86400 });
  const descriptor = { providerId: state.cfg.providerId, platformOrigin: state.cfg.platformOrigin,
    userId: "user", installationId: "installation", accountReference: account.reference, secure: true,
    settingsDirectory: state.directory, directGateway: true };
  const image = await readSecureImageAuthorization(descriptor, {
    imageStore: state.imageStore, getHostAuth: async () => ({ type: "oauth", access: state.host.access }),
  });
  assert.equal(image.capability, "tsci_image-only");
  assert.equal(image.refresh, undefined);
  context.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "https://gateway.example/api-users/images/generations");
    assert.equal(init.headers.Authorization, "Bearer image-jwt");
    assert.equal(init.headers["Ocp-Apim-Subscription-Key"], undefined);
    return Response.json({ data: [] });
  });
  await generatePicture(descriptor, { model: "image" }, undefined, {
    scope: "image", gateway_url: "https://gateway.example/api-users", access_token: "image-jwt",
  });
  await assert.rejects(readSecureImageAuthorization({ ...descriptor, accountReference: "stale" }, {
    imageStore: state.imageStore, getHostAuth: async () => state.host,
  }), error => error.signIn === "expired");
});

test("credential lock recovers a dead process and serializes separate processes", async context => {
  const directory = await mkdtemp(join(tmpdir(), "ts-jwt-lock-"));
  context.after(() => rm(directory, { recursive: true, force: true }));
  const dead = await execute(process.execPath, ["-e", "console.log(process.pid)"]);
  await writeFile(join(directory, "secure-authorization.lock"), JSON.stringify({ pid: Number(dead.stdout.trim()), token: "dead" }));
  await credentialLock(directory, async () => {});
  const module = new URL("../../../backend/services/client_user_plugin/secure-auth.mjs", import.meta.url).href;
  const counter = join(directory, "counter.json");
  await writeFile(counter, "0");
  const program = `
    import {credentialLock} from ${JSON.stringify(module)};
    import {readFile,writeFile} from "node:fs/promises";
    await credentialLock(${JSON.stringify(directory)}, async () => {
      const n = JSON.parse(await readFile(${JSON.stringify(counter)}, "utf8"));
      await new Promise(r => setTimeout(r, 50));
      await writeFile(${JSON.stringify(counter)}, JSON.stringify(n + 1));
    });
  `;
  await Promise.all([execute(process.execPath, ["--input-type=module", "-e", program]),
    execute(process.execPath, ["--input-type=module", "-e", program])]);
  assert.equal(await readFile(counter, "utf8"), "2");
  if (process.platform === "darwin") {
    const bunDirectory = join(directory, "native-lock");
    const nativeProgram = program.replaceAll(JSON.stringify(directory), JSON.stringify(bunDirectory));
    await Promise.all([execute("bun", ["--eval", nativeProgram]),
      execute("bun", ["--eval", nativeProgram])]);
    assert.equal(await readFile(counter, "utf8"), "4");
    const crash = `
      import {credentialLock} from ${JSON.stringify(module)};
      await credentialLock(${JSON.stringify(bunDirectory)}, async () => process.exit(0));
    `;
    await execute("bun", ["--eval", crash]);
    await execute("bun", ["--eval", nativeProgram]);
    assert.equal(await readFile(counter, "utf8"), "5");
  }
});

for (const imageModels of [false, true]) test(`native bootstrap 6 secure login${imageModels ? " and image reauthorization" : ""}`,
  { skip: process.platform !== "darwin" }, async context => {
    const folder = await mkdtemp(join(tmpdir(), "ts-native-jwt-"));
    context.after(() => rm(folder, { recursive: true, force: true }));
    const source = new URL("../../../backend/services/client_user_plugin/", import.meta.url);
    for (const file of ["index.mjs", "helpers.mjs", "images.mjs", "native-images.mjs",
      "quota.mjs", "secure-auth.mjs", "keychain.mjs"])
      await copyFile(new URL(file, source), join(folder, file));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    const factory = new URL("index.mjs", "file://" + folder + "/").href;
    const secure = new URL("secure-auth.mjs", "file://" + folder + "/").href;
    const keychain = new URL("keychain.mjs", "file://" + folder + "/").href;
    const program = `
      import assert from "node:assert/strict";
      import {randomUUID} from "node:crypto";
      import {readFile,writeFile,readdir} from "node:fs/promises";
      import {join} from "node:path";
      import pluginFactory from ${JSON.stringify(factory)};
      import {credentialService} from ${JSON.stringify(secure)};
      import {systemCredentialStore} from ${JSON.stringify(keychain)};
      const folder = ${JSON.stringify(folder)};
      const user = randomUUID(), installation = randomUUID();
      let grant = randomUUID();
      const imageModels = ${JSON.stringify(imageModels)};
      const selection = {application_id: randomUUID(), subscription_id: randomUUID(),
        gateway_id: randomUUID(), gateway_url: "https://gateway.example/api-users"};
      const cfg = {version: 6, providerId: "aigateway-user-native-" + randomUUID(),
        userId: user, userName: "Fixture", installationId: installation,
        platformOrigin: "https://platform.example", selection, binding: "a".repeat(64)};
      const catalog = {user: {id: user, name: "Fixture"}, models: {model: {id: "model"}},
        aliases: {}, images: imageModels ? [{id: "image-model"}] : [], selection};
      const state = {grant_id: grant, installation_id: installation, user_id: user,
        generation: 1, retired_grant_ids: []};
      await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify(cfg));
      await writeFile(join(folder, "plugin-auth.json"), "{}");
      await writeFile(join(folder, "plugins.json"), JSON.stringify({plugins: [{spec: folder}]}));
      let invoked = 0, activated = false, capabilities = 0;
      globalThis.fetch = async (input, init) => {
        const url = String(input);
        if (url.endsWith("/health")) return Response.json({
          providerId: cfg.providerId, pid: process.pid, bridgeVersion: 6});
        if (url === cfg.platformOrigin + "/api/v1/client-auth/device-authorizations") {
          assert.equal(JSON.parse(init.body).credential_version, 2);
          return Response.json({device_code: "approved-fixture", expires_in: 300,
            interval: 5, verification_uri: cfg.platformOrigin + "/verify", user_code: "TEST-CODE"});
        }
        if (url === cfg.platformOrigin + "/api/v1/client-auth/token")
          return Response.json({access_token: "tsca_synthetic", refresh_token: "tscr_synthetic",
            expires_in: 900, credential_version: 2, grant_id: grant, installation_id: installation});
        if (url.endsWith("/refresh-models")) { activated = true; return Response.json(catalog); }
        if (url.endsWith("/session-state")) return Response.json(state);
        if (url.endsWith("/image-capabilities")) {
          const host = JSON.parse(await readFile(join(folder, "plugin-auth.json"), "utf8"))[cfg.providerId];
          assert.ok(host?.access?.startsWith("tslocal2_"), "Capabilities require settled host writeback");
          capabilities++;
          return Response.json({key: "tsci_synthetic_" + capabilities, expires_in: 86400});
        }
        if (url.endsWith("/jwt-credentials")) {
          assert.equal(init.headers.Authorization, "Bearer tsca_synthetic");
          if (!activated) return Response.json({status: "ready", credential_version: 2,
            grant_id: grant, installation_id: installation, gateway_url: selection.gateway_url});
          return Response.json({...state, status: "active", credential_version: 2, scope: "model",
            gateway_url: selection.gateway_url, gateway_profile_id: selection.gateway_id,
            application_id: selection.application_id, access_token: "fake-short-jwt",
            expires_at: new Date(Date.now() + 900000).toISOString()});
        }
        assert.equal(url, selection.gateway_url + "/responses");
        assert.equal(init.headers.get("Authorization"), "Bearer fake-short-jwt");
        assert.equal(init.headers.get("Ocp-Apim-Subscription-Key"), null);
        assert.equal(init.headers.get("x-user-id"), null);
        invoked++;
        return new Response('data: [DONE]\\n\\n', {headers: {"content-type": "text/event-stream"}});
      };
      const service = credentialService(cfg, installation);
      const store = await systemCredentialStore(service);
      const images = await systemCredentialStore(service + ".images");
      try {
        const plugin = await pluginFactory({directory: folder, project: {id: "magpie"}});
        const stateFolder = join(folder, "aigateway-proxy-user", cfg.providerId);
        if (imageModels) await writeFile(join(stateFolder, "images-ready.json"), JSON.stringify({
          pid: process.pid, port: 32543, nonce: "fixture-nonce"}));
        const authorization = await plugin.auth.methods[1].authorize();
        const account = await authorization.callback();
        assert.equal(account.type, "success");
        assert.ok(account.access.startsWith("tslocal2_"));
        assert.equal((await store.read()).refresh, "tscr_synthetic");
        assert.equal(capabilities, 0, "Login must not synchronize images before host writeback");
        let host = {type: "oauth", access: account.access, refresh: account.refresh,
          expires: account.expires, accountId: account.accountId};
        await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({[cfg.providerId]: host}));
        const waitImages = async expected => {
          const deadline = Date.now() + 3000;
          while (Date.now() < deadline) {
            try {
              const runtime = JSON.parse(await readFile(join(stateFolder, "images-runtime.json"), "utf8"));
              const status = JSON.parse(await readFile(join(stateFolder, "image-sync-status.json"), "utf8"));
              if (runtime.accountReference === expected && status.state === "applied") return runtime;
            } catch {}
            await new Promise(resolve => setTimeout(resolve, 20));
          }
          throw new Error("Post-writeback image synchronization did not settle");
        };
        if (imageModels) {
          await waitImages(host.access);
          assert.equal(capabilities, 1, "First login should publish exactly one valid image capability");
          const previous = grant;
          grant = randomUUID(); state.grant_id = grant; state.generation = 2;
          state.retired_grant_ids = [previous]; activated = false;
          const reauthorization = await plugin.auth.methods[1].authorize();
          const next = await reauthorization.callback();
          assert.equal(capabilities, 1, "Reauthorization must defer image issuance too");
          host = {type: "oauth", access: next.access, refresh: next.refresh,
            expires: next.expires, accountId: next.accountId};
          await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({[cfg.providerId]: host}));
          await waitImages(host.access);
          assert.equal(capabilities, 2);
          assert.equal((await images.read()).reference, host.access);
        }
        const loader = await plugin.auth.loader(async () => host);
        const response = await loader.fetch(loader.baseURL + "/responses", {
          method: "POST", body: '{"model":"model","input":"fixture"}',
          headers: {"Ocp-Apim-Subscription-Key": "forged", "x-user-id": "forged"}});
        assert.equal(await response.text(), "data: [DONE]\\n\\n");
        assert.equal(invoked, 1);
        assert.equal((await store.read()).pending_host, false);
        for (const base of [folder, stateFolder]) {
          for (const name of await readdir(base)) if (name.endsWith(".json")) {
            const content = await readFile(join(base, name), "utf8");
            assert.doesNotMatch(content, /tsca_synthetic|tscr_synthetic|fake-short-jwt|subscription_key/);
          }
        }
      } finally { await store.remove(); await images.remove(); }
      console.log("Native secure login, host references and JWT-only dispatch verified.");
      process.exit(0);
    `;
    const result = await execute("bun", ["--eval", program], { timeout: 45_000 });
    assert.match(result.stdout, /Native secure login/);
  });
