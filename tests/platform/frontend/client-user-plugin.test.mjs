import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, writeFile, copyFile, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { adaptModelResponse, gatewayCredentialCache, importBootstrap, syncAccountProfile } from "../../../backend/services/client_user_plugin/helpers.mjs";
import * as entry from "../../../backend/services/client_user_plugin/index.mjs";

async function gatewayCacheFixture(context, { scope = "model", getAuthorization, lifetimeMs = 300_000 } = {}) {
  const directory = await mkdtemp(join(tmpdir(), "ts-user-renew-"));
  context.after(() => rm(directory, { recursive: true, force: true }));
  let now = Date.now();
  context.mock.method(Date, "now", () => now);
  const selection = { gateway_id: "gateway", application_id: "application", subscription_id: "subscription", gateway_url: "https://gateway.example/llm/v1" };
  const fixture = { directory, selection, advance: delta => { now += delta; },
    issue: token => ({ status: "active", user_id: "user", installation_id: "installation", scope,
      gateway_profile_id: selection.gateway_id, application_id: selection.application_id,
      gateway_url: selection.gateway_url, access_token: token, subscription_key: "fixture-key",
      expires_at: new Date(now + lifetimeMs).toISOString() }) };
  fixture.call = async () => fixture.issue("first-token");
  fixture.createCredentials = (call = (...args) => fixture.call(...args)) => gatewayCredentialCache({
    directory, installation: "installation", scope,
    cfg: { userId: "user", platformOrigin: "https://platform.example" }, getAuthorization,
    call });
  fixture.credentials = fixture.createCredentials();
  return fixture;
}

async function waitForCache(condition) {
  const deadline = performance.now() + 2000;
  while (!condition()) {
    assert.ok(performance.now() < deadline, "Gateway cache I/O did not settle");
    await new Promise(setImmediate);
  }
}

test("direct user inference keeps valid gateway credentials working while the server is blocked", async () => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-direct-"));
  const previous = globalThis.fetch;
  try {
    for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "helpers.mjs", "quota.mjs"])
      await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    const providerId = "aigateway-user-direct-fixture";
    const selection = { gateway_id: "gateway", application_id: "application", subscription_id: "subscription", gateway_url: "https://gateway.example/llm/v1" };
    const catalog = { user: { id: "uid", name: "User" }, models: { model: { id: "model" } }, aliases: {}, images: [], selection };
    const state = join(folder, "aigateway-proxy-user", providerId);
    await mkdir(state, { recursive: true });
    await writeFile(join(state, "installation.json"), '{"id":"installation"}');
    await writeFile(join(state, "catalog.json"), JSON.stringify(catalog));
    await writeFile(join(state, "profile.json"), JSON.stringify({ userId: "uid", selection }));
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 5,
      platformOrigin: "https://platform.example", providerId, userId: "uid", userName: "User", selection }));
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
    const plugin = await factory({ directory: folder, project: { id: "magpie" } });
    const auth = { type: "oauth", access: "private-control-access", expires: Date.now() + 900_000 };
    const calls = [];
    let blocked = false, denyGateway = false, rotations = 0, expiredGatewayRequests = 0, releaseQuota, quotaStarted;
    const pendingQuota = new Promise(resolve => { releaseQuota = resolve; });
    const quotaReady = new Promise(resolve => { quotaStarted = resolve; });
    globalThis.fetch = async (input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      calls.push({ url, init });
      if (url.startsWith("https://platform.example")) {
        assert.equal(blocked, false, "A valid credential must not require the server");
        if (url.endsWith("/api/v1/client-runtime/usage")) {
          assert.equal(init.headers.Authorization, "Bearer expired-account");
          quotaStarted();
          await pendingQuota;
          return Response.json({ detail: "Expired account" }, { status: 401 });
        }
        if (url.endsWith("/api/v1/client-auth/token")) {
          rotations += 1;
          return Response.json({ access_token: "rotated-access-" + rotations,
            refresh_token: "rotated-refresh-" + rotations, expires_in: 900 });
        }
        assert.equal(url, "https://platform.example/api/v1/client-auth/gateway-credentials");
        if (init.headers.Authorization === "Bearer expired-account") {
          expiredGatewayRequests += 1;
          return Response.json({ detail: "Expired account" }, { status: 401 });
        }
        assert.equal(init.body, "{}");
        return Response.json({ status: "active", user_id: "uid", installation_id: "installation", scope: "model",
          gateway_profile_id: "gateway", application_id: "application", gateway_url: selection.gateway_url,
          access_token: "signed-gateway-jwt-" + rotations, subscription_key: "independent-user-key", expires_at: new Date(Date.now() + 3_600_000).toISOString() });
      }
      assert.equal(url, selection.gateway_url + "/responses");
      assert.equal(init.headers.get("authorization"), "Bearer signed-gateway-jwt-" + rotations);
      assert.equal(init.headers.get("ocp-apim-subscription-key"), "independent-user-key");
      assert.equal(init.headers.get("x-user-id"), null);
      assert.equal(init.headers.get("x-turnstile-delegation-token"), null);
      if (denyGateway) {
        denyGateway = false;
        return Response.json({ error: "User gateway authorization is unavailable" }, { status: 403 });
      }
      return new Response('data: {"delta":"ok"}\n\ndata: [DONE]\n\n', { headers: { "content-type": "text/event-stream" } });
    };
    const loader = await plugin.auth.loader(async () => auth);
    assert.equal(loader.baseURL, selection.gateway_url);
    const request = { method: "POST", body: '{"model":"model","input":"private prompt"}',
      headers: { "x-user-id": "forged", "x-turnstile-delegation-token": "server-mi-must-not-pass" } };
    assert.match(await (await loader.fetch(loader.baseURL + "/responses", request)).text(), /\[DONE\]/);
    assert.equal(calls.filter(call => call.url.endsWith("/usage")).length, 0);
    const staleUsage = plugin.auth.usage(async () => ({ type: "oauth", access: "expired-account" })).catch(error => error);
    await quotaReady;
    assert.match(await (await loader.fetch(loader.baseURL + "/responses", request)).text(), /\[DONE\]/);
    releaseQuota();
    assert.equal((await staleUsage).signIn, "expired");
    assert.equal(expiredGatewayRequests, 0, "A failed quota read must not request or invalidate gateway credentials");
    Object.assign(auth, await plugin.auth.refresh({ ...auth, refresh: "fixture-refresh" }));
    assert.equal(auth.access, "rotated-access-1");
    await waitForCache(() => calls.filter(call => call.url.endsWith("/gateway-credentials")).length === 2);
    blocked = true;
    assert.match(await (await loader.fetch(loader.baseURL + "/responses", request)).text(), /\[DONE\]/);
    assert.equal(calls.filter(call => call.url.endsWith("/gateway-credentials")).length, 2);
    assert.equal(calls.filter(call => call.url.endsWith("/usage")).length, 1);
    assert.equal((await stat(join(state, "gateway-authorization.json"))).mode & 0o777, 0o600);
    await assert.rejects(loader.fetch("https://platform.example/api/v1/client-runtime/responses", request), /outside/);
    await assert.rejects(loader.fetch("https://attacker.example/responses", request), /outside/);
    blocked = false;
    Object.assign(auth, await plugin.auth.refresh({ ...auth, refresh: "rotated-refresh-1" }));
    assert.equal(auth.access, "rotated-access-2");
    await waitForCache(() => calls.filter(call => call.url.endsWith("/gateway-credentials")).length === 3);
    assert.match(await (await loader.fetch(loader.baseURL + "/responses", request)).text(), /\[DONE\]/);
    const beforeDenial = calls.filter(call => call.url === loader.baseURL + "/responses").length;
    denyGateway = true;
    assert.equal((await loader.fetch(loader.baseURL + "/responses", request)).status, 403);
    assert.equal(calls.filter(call => call.url === loader.baseURL + "/responses").length, beforeDenial + 1,
      "A denied inference must not be replayed automatically");
    assert.match(await (await loader.fetch(loader.baseURL + "/responses", request)).text(), /\[DONE\]/);
    assert.equal(calls.filter(call => call.url.endsWith("/gateway-credentials")).length, 4,
      "The next inference must replace the rejected gateway JWT immediately");
    await rm(state, { recursive: true, force: true });
    globalThis.fetch = async () => new Response(null, { status: 503 });
    assert.equal((await loader.fetch(loader.baseURL + "/responses", request)).status, 503);
  } finally { globalThis.fetch = previous; await rm(folder, { recursive: true, force: true }); }
});

for (const scope of ["model", "image"]) test(`${scope} gateway rejection invalidates only its matching account and JWT`, async context => {
  const fixture = await gatewayCacheFixture(context, { scope });
  let issued = 0;
  fixture.call = async () => fixture.issue("token-" + ++issued);
  const first = await fixture.credentials("account", fixture.selection);
  await fixture.credentials.invalidate("another-account", first.access_token);
  assert.equal((await fixture.credentials("account", fixture.selection)).access_token, first.access_token);
  await fixture.credentials.invalidate("account", "already-replaced-token");
  assert.equal((await fixture.credentials("account", fixture.selection)).access_token, first.access_token);
  await fixture.credentials.invalidate("account", first.access_token);
  assert.equal((await fixture.credentials("account", fixture.selection)).access_token, "token-2");
  assert.equal(issued, 2);
});

async function catalogLifecycleFixture(context, version = 5) {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-catalog-lifecycle-"));
  context.after(() => rm(folder, { recursive: true, force: true }));
  for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "quota.mjs"])
    await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
  const helpers = new URL("../../../backend/services/client_user_plugin/helpers.mjs", import.meta.url).href;
  await writeFile(join(folder, "helpers.mjs"), `
    export { adaptModelResponse, importBootstrap, privateJSON, syncAccountProfile }
      from ${JSON.stringify(helpers)};
    export function gatewayCredentialCache() {
      return Object.assign(async () => ({}), { rotateAuthorization: async () => {} });
    }
  `);
  await writeFile(join(folder, "pricing.mjs"), `
    export const syncPricing = async () => ({ state: "external", resolved: [] });
    export const costForHost = () => null;
  `);
  const providerId = "aigateway-user-catalog-lifecycle";
  const selection = {
    application_id: "application", subscription_id: "subscription", gateway_id: "gateway",
    ...(version === 5 ? { gateway_url: "https://gateway.example/llm" } : {}),
  };
  const auth = {
    type: "oauth", uid: "uid", accountId: "User", access: "fixture-access",
    refresh: "fixture-refresh", expires: Date.now() + 900_000,
  };
  const catalog = {
    user: { id: "uid", name: "User" },
    models: { mini: { id: "mini" }, luna: { id: "luna" } },
    aliases: {}, images: [], selection,
  };
  const state = join(folder, "aigateway-proxy-user", providerId);
  await mkdir(state, { recursive: true });
  await writeFile(join(state, "installation.json"), '{"id":"installation"}');
  await writeFile(join(state, "catalog.json"), JSON.stringify(catalog));
  await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: auth }));
  await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({
    version, platformOrigin: "https://platform.example", providerId, userId: "uid",
    userName: "User", name: "User", ...(version >= 4 ? { selection } : {}),
  }));
  await writeFile(join(state, "profile.json"), JSON.stringify({ userId: "uid", selection }));
  let serverCatalog = catalog;
  const calls = [];
  context.mock.method(globalThis, "fetch", async address => {
    const endpoint = new URL(String(address)).pathname;
    calls.push(endpoint);
    if (endpoint.endsWith("/catalog") || endpoint.endsWith("/refresh-models"))
      return Response.json(serverCatalog);
    assert.equal(endpoint, "/api/v1/client-auth/token");
    return Response.json({
      access_token: "fixture-renewed-access", refresh_token: "fixture-renewed-refresh",
      expires_in: 900,
    });
  });
  const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
  const input = {
    directory: folder, project: { id: "magpie" },
    client: { auth: { set: async () => assert.fail("Unexpected account mutation") } },
  };
  return {
    auth, catalog, providerId, calls, folder, state, load: () => factory(input),
    setServerCatalog: next => { serverCatalog = next; },
    writeCache: next => writeFile(join(state, "catalog.json"), JSON.stringify(next)),
    removeCache: () => rm(join(state, "catalog.json")),
  };
}

for (const version of [2, 3, 4, 5]) {
  test(`catalog lifecycle: shared refresh plus OAuth renewal v${version}`, async context => {
    const f = await catalogLifecycleFixture(context, version);
    const older = await f.load(), refresher = await f.load(), config = {};
    await older.config(config);
    const heldModels = config.provider[f.providerId].models;
    f.setServerCatalog({
      ...f.catalog, models: { ...f.catalog.models, router: { id: "router" } },
    });
    await (await refresher.auth.methods[0].authorize()).callback();
    const renewed = { ...f.auth, ...await older.auth.refresh(f.auth) };
    const models = await older.provider.models({}, { auth: renewed });
    assert.deepEqual(Object.keys(models), ["mini", "luna", "router"]);
    assert.deepEqual(Object.keys(heldModels), ["mini", "luna", "router"]);
    assert.equal(config.provider[f.providerId].models, heldModels);
    assert.deepEqual(f.calls, [
      "/api/v1/client-runtime/refresh-models", "/api/v1/client-auth/token",
    ]);
  });
}

test("catalog lifecycle: stable config maps preserve overrides and model removal", async context => {
  const f = await catalogLifecycleFixture(context);
  const plugin = await f.load();
  const unrelated = { models: { unrelated: {} } };
  const config = { provider: { unrelated } };
  await plugin.config(config);
  const provider = config.provider[f.providerId], heldModels = provider.models;
  provider.api = "https://manual-override.example";
  provider.headers = { "x-manual": "keep" };
  await f.writeCache({
    ...f.catalog, models: { ...f.catalog.models, router: { id: "router" } },
  });
  await plugin.config(config);
  assert.equal(provider.models, heldModels);
  assert.deepEqual(Object.keys(heldModels), ["mini", "luna", "router"]);
  assert.equal(provider.api, "https://manual-override.example");
  assert.deepEqual(provider.headers, { "x-manual": "keep" });
  assert.equal(config.provider.unrelated, unrelated);
  const override = { models: { manual: {} }, npm: "manual-sdk" };
  const overriddenConfig = { provider: { [f.providerId]: override } };
  await plugin.config(overriddenConfig);
  assert.equal(overriddenConfig.provider[f.providerId], override);
  assert.deepEqual(Object.keys(override.models), ["manual"]);
  await f.writeCache({ ...f.catalog, models: {} });
  await plugin.config(config);
  assert.equal(provider.models, heldModels);
  assert.deepEqual(Object.keys(heldModels), []);
  assert.deepEqual(f.calls, []);
});

test("catalog lifecycle: invalid shared cache is explicit and cannot clobber valid state", async context => {
  const f = await catalogLifecycleFixture(context);
  const plugin = await f.load(), config = {};
  const good = {
    ...f.catalog, models: { ...f.catalog.models, router: { id: "router" } },
  };
  await f.writeCache(good);
  await plugin.config(config);
  const heldModels = config.provider[f.providerId].models;
  const mutations = [
    next => { next.user.id = "foreign-user"; },
    next => { delete next.user; },
    next => { next.selection.application_id = "foreign-application"; },
    next => { next.selection.subscription_id = "foreign-subscription"; },
    next => { next.selection.gateway_id = "foreign-gateway"; },
    next => { next.selection.gateway_url = "https://foreign.example/llm"; },
    next => { next.models = []; },
  ];
  for (const mutate of mutations) {
    const invalid = structuredClone(good);
    mutate(invalid);
    await f.writeCache(invalid);
    await assert.rejects(plugin.config(config), /catalog/i);
    await assert.rejects(plugin.provider.models({}, { auth: f.auth }), /catalog/i);
    assert.equal(config.provider[f.providerId].models, heldModels);
    assert.deepEqual(Object.keys(heldModels), ["mini", "luna", "router"]);
    await f.writeCache(good);
    assert.deepEqual(Object.keys(await plugin.provider.models({}, { auth: f.auth })),
      ["mini", "luna", "router"]);
  }
  assert.deepEqual(f.calls, []);
});

test("catalog lifecycle: a missing cache retains offline models without a server call", async context => {
  const f = await catalogLifecycleFixture(context);
  const plugin = await f.load(), config = {};
  await plugin.config(config);
  await f.removeCache();
  const models = await plugin.provider.models({}, { auth: f.auth });
  assert.deepEqual(Object.keys(models), ["mini", "luna"]);
  assert.deepEqual(f.calls, []);
});

test("catalog lifecycle: a new instance rejects a cache with a foreign binding", async context => {
  const f = await catalogLifecycleFixture(context);
  await f.writeCache({
    ...f.catalog, selection: { ...f.catalog.selection, application_id: "foreign-application" },
  });
  await assert.rejects(f.load(), /catalog/i);
  assert.deepEqual(f.calls, []);
});

test("catalog lifecycle: authenticated bootstrap without a catalog replaces a stale profile", async context => {
  const f = await catalogLifecycleFixture(context);
  const cfgPath = join(f.folder, "aigateway-user.config.json");
  const cfg = JSON.parse(await readFile(cfgPath, "utf8"));
  await writeFile(join(f.folder, "plugin-auth.json"), "{}");
  await writeFile(join(f.state, "profile.json"), JSON.stringify({
    userId: "uid", selection: { ...f.catalog.selection, application_id: "stale-application" },
  }));
  await writeFile(cfgPath, JSON.stringify({
    ...cfg, installationId: "installation", authorization: {
      ...f.auth, access: "tsca_fixture", refresh: "tscr_fixture", installationId: "installation",
    },
  }));
  const plugin = await f.load();
  assert.deepEqual(Object.keys(await plugin.provider.models({}, { auth: f.auth })), ["mini", "luna"]);
  const reloaded = await f.load();
  assert.deepEqual(Object.keys(await reloaded.provider.models({}, { auth: f.auth })), ["mini", "luna"]);
  assert.deepEqual(f.calls, ["/api/v1/client-runtime/catalog"]);
});

test("a loader that loses the first import keeps the downloaded installation", async context => {
  const f = await catalogLifecycleFixture(context);
  const cfgPath = join(f.folder, "aigateway-user.config.json");
  const cfg = JSON.parse(await readFile(cfgPath, "utf8"));
  // Another process has marked the import but not yet written installation.json.
  await rm(join(f.state, "installation.json"));
  await writeFile(join(f.state, "bootstrap-imported.json"), "{}");
  await writeFile(cfgPath, JSON.stringify({
    ...cfg, installationId: "downloaded", authorization: {
      ...f.auth, access: "tsca_fixture", refresh: "tscr_fixture", installationId: "downloaded",
    },
  }));
  await f.load();
  assert.equal(JSON.parse(await readFile(join(f.state, "installation.json"), "utf8")).id, "downloaded");
});

for (const invalidField of ["user", "binding"]) {
  test(`catalog lifecycle: invalid ${invalidField} bootstrap cannot promote state`, async context => {
    const f = await catalogLifecycleFixture(context);
    const cfgPath = join(f.folder, "aigateway-user.config.json");
    const cfg = JSON.parse(await readFile(cfgPath, "utf8"));
    const invalid = structuredClone(f.catalog);
    if (invalidField === "user") invalid.user.id = "foreign-user";
    else invalid.selection.application_id = "foreign-application";
    await writeFile(join(f.folder, "plugin-auth.json"), "{}");
    await writeFile(cfgPath, JSON.stringify({
      ...cfg, installationId: "installation", authorization: {
        ...f.auth, access: "tsca_fixture", refresh: "tscr_fixture", installationId: "installation",
      }, catalog: invalid,
    }));
    await assert.rejects(f.load(), /catalog|profile/i);
    assert.deepEqual(JSON.parse(await readFile(join(f.state, "catalog.json"), "utf8")), f.catalog);
    assert.deepEqual(JSON.parse(await readFile(join(f.state, "profile.json"), "utf8")), {
      userId: "uid", selection: f.catalog.selection,
    });
    assert.deepEqual(JSON.parse(await readFile(join(f.folder, "plugin-auth.json"), "utf8")), {});
    assert.deepEqual(f.calls, []);
  });
}

test("native model registration prefetches and renews gateway credentials before inference", async context => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-register-"));
  const previous = globalThis.fetch, nativeTimeout = globalThis.setTimeout, timers = [];
  let release, releaseOAuth, now = Date.now(), calls = 0, oauthCalls = 0, authWrites = 0;
  const ready = new Promise(resolve => { release = resolve; });
  const oauthReady = new Promise(resolve => { releaseOAuth = resolve; });
  context.mock.method(Date, "now", () => now);
  context.mock.method(globalThis, "setTimeout", (callback, delay, ...args) => {
    const timer = nativeTimeout(callback, delay, ...args);
    if (delay > 100_000) timers.push({ callback, timer });
    return timer;
  });
  try {
    for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "helpers.mjs", "quota.mjs"])
      await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
    await writeFile(join(folder, "pricing.mjs"), "export const syncPricing = async () => ({ state: 'external' }); export const costForHost = () => ({});");
    const providerId = "aigateway-user-registration-fixture";
    const selection = { gateway_id: "gateway", application_id: "application", subscription_id: "subscription", gateway_url: "https://gateway.example/llm/v1" };
    const catalog = { user: { id: "uid", name: "uid" }, models: { model: { id: "model" } }, aliases: {}, images: [], selection };
    const state = join(folder, "aigateway-proxy-user", providerId);
    const auth = { type: "oauth", uid: "uid", accountId: "uid", access: "control-access", refresh: "control-refresh", expires: now + 900_000 };
    await mkdir(state, { recursive: true });
    await writeFile(join(state, "installation.json"), '{"id":"installation"}');
    await writeFile(join(state, "catalog.json"), JSON.stringify(catalog));
    await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: auth }));
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 5,
      platformOrigin: "https://platform.example", providerId, userId: "uid", selection }));
    globalThis.fetch = async (input, init) => {
      if (String(input).endsWith("/api/v1/client-auth/token")) {
        oauthCalls += 1;
        await oauthReady;
        return Response.json({ access_token: "rotated-access", refresh_token: "rotated-refresh", expires_in: 900 });
      }
      assert.equal(String(input), "https://platform.example/api/v1/client-auth/gateway-credentials");
      assert.equal(init.headers.Authorization, "Bearer control-access");
      const token = "gateway-token-" + ++calls;
      await ready;
      return Response.json({ status: "active", user_id: "uid", installation_id: "installation", scope: "model",
        gateway_profile_id: "gateway", application_id: "application", gateway_url: selection.gateway_url,
        access_token: token, subscription_key: "fixture-key", expires_at: new Date(now + 300_000).toISOString() });
    };
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
    const plugin = await factory({ directory: folder, project: { id: "magpie" } });
    const models = await plugin.provider.models({}, { auth });
    assert.deepEqual(Object.keys(models), ["model"], "Model registration must not wait for credential publication");
    for (let attempt = 0; calls === 0 && attempt < 100; attempt++) await new Promise(resolve => nativeTimeout(resolve, 5));
    assert.equal(calls, 1, "Registration must start prefetch before the inference loader is called");
    release();
    const waitForCache = async token => {
      for (let attempt = 0; attempt < 100; attempt++) {
        const cached = await readFile(join(state, "gateway-authorization.json"), "utf8").then(JSON.parse).catch(() => null);
        if (cached?.access_token === token) return;
        await new Promise(resolve => nativeTimeout(resolve, 5));
      }
      assert.fail("Background gateway credentials were not persisted");
    };
    await waitForCache("gateway-token-1");
    await new Promise(setImmediate);
    assert.equal(timers.length, 1);
    now += 240_000;
    await timers[0].callback();
    await waitForCache("gateway-token-2");
    await new Promise(setImmediate);
    assert.equal(calls, 2, "Registration must arm renewal without ever loading inference");
    await writeFile(join(folder, "plugin-auth.json"), "{}");
    now += 240_000;
    await timers[1].callback();
    assert.equal(calls, 2, "Signing out must stop registration-owned renewal");
    const expiring = { ...auth, expires: now + 30_000 };
    await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: expiring }));
    const reloaded = await factory({ directory: folder, project: { id: "magpie" },
      client: { auth: { set: async ({ body }) => {
        authWrites += 1;
        await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: body }));
      } } } });
    await reloaded.provider.models({}, { auth: expiring });
    for (let attempt = 0; oauthCalls === 0 && attempt < 100; attempt++) await new Promise(resolve => nativeTimeout(resolve, 5));
    await writeFile(join(folder, "plugin-auth.json"), "{}");
    releaseOAuth();
    await new Promise(resolve => nativeTimeout(resolve, 50));
    assert.equal(oauthCalls, 0, "Registration must leave OAuth renewal to the host");
    assert.equal(authWrites, 0, "A late background refresh must not restore a signed-out account");
    assert.deepEqual(JSON.parse(await readFile(join(folder, "plugin-auth.json"), "utf8")), {});
  } finally {
    release();
    releaseOAuth();
    for (const { timer } of timers) clearTimeout(timer);
    globalThis.fetch = previous;
    await rm(folder, { recursive: true, force: true });
  }
});

for (const phase of ["OAuth renewal", "catalog refresh"])
test(`manual model refresh cannot restore an account signed out during ${phase}`, async context => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-logout-renew-"));
  const previous = globalThis.fetch;
  const nativeTimeout = globalThis.setTimeout, renewalTimers = [];
  let releaseOAuth, signalOAuth, signalPrefetch, authWrites = 0, catalogReads = 0;
  const pendingOAuth = new Promise(resolve => { releaseOAuth = resolve; });
  const oauthStarted = new Promise(resolve => { signalOAuth = resolve; });
  const prefetchFinished = new Promise(resolve => { signalPrefetch = resolve; });
  context.mock.method(globalThis, "setTimeout", (callback, delay, ...args) => {
    const timer = nativeTimeout(callback, delay, ...args);
    if (delay > 100_000) { renewalTimers.push(timer); signalPrefetch(); }
    return timer;
  });
  const providerId = "aigateway-user-logout-renew-fixture";
  const selection = { gateway_id: "gateway", application_id: "application", subscription_id: "subscription", gateway_url: "https://gateway.example/llm/v1" };
  const auth = { type: "oauth", uid: "uid", access: "old-access", refresh: "old-refresh",
    expires: Date.now() + (phase === "OAuth renewal" ? 30_000 : 900_000) };
  const catalog = { user: { id: "uid", name: "User" }, models: {}, aliases: {}, images: [], selection };
  try {
    for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "helpers.mjs", "quota.mjs"])
      await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
    await writeFile(join(folder, "pricing.mjs"), "export const syncPricing = async () => ({ state: 'external' }); export const costForHost = () => ({});");
    const state = join(folder, "aigateway-proxy-user", providerId);
    await mkdir(state, { recursive: true });
    await writeFile(join(state, "installation.json"), '{"id":"installation"}');
    await writeFile(join(state, "catalog.json"), JSON.stringify(catalog));
    await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: auth }));
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 5,
      platformOrigin: "https://platform.example", providerId, userId: "uid", selection }));
    globalThis.fetch = async input => {
      const address = String(input);
      if (address.endsWith("/api/v1/client-auth/token")) {
        if (phase === "OAuth renewal") { signalOAuth(); await pendingOAuth; }
        return Response.json({ access_token: "new-access", refresh_token: "new-refresh", expires_in: 900 });
      }
      if (address.endsWith("/api/v1/client-auth/gateway-credentials")) return Response.json({
        status: "active", user_id: "uid", installation_id: "installation", scope: "model",
        gateway_profile_id: "gateway", application_id: "application", gateway_url: selection.gateway_url,
        access_token: "gateway-token", subscription_key: "fixture-key", expires_at: new Date(Date.now() + 300_000).toISOString(),
      });
      assert.ok(address.endsWith("/api/v1/client-runtime/refresh-models"));
      catalogReads += 1;
      if (phase === "catalog refresh") { signalOAuth(); await pendingOAuth; }
      return Response.json(catalog);
    };
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
    const plugin = await factory({ directory: folder, project: { id: "magpie" },
      client: { auth: { set: async ({ body }) => {
        authWrites += 1;
        await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ [providerId]: body }));
      } } } });
    const method = await plugin.auth.methods.find(method => method.label === "刷新模型").authorize();
    const refreshing = method.callback().then(result => ({ result }), error => ({ error }));
    await oauthStarted;
    await writeFile(join(folder, "plugin-auth.json"), "{}");
    releaseOAuth();
    const outcome = await refreshing;
    assert.equal(outcome.error?.signIn, "expired");
    assert.equal(authWrites, 0);
    assert.equal(catalogReads, phase === "catalog refresh" ? 1 : 0);
    assert.deepEqual(JSON.parse(await readFile(join(folder, "plugin-auth.json"), "utf8")), {});
    if (phase === "OAuth renewal") await prefetchFinished;
  } finally {
    releaseOAuth();
    for (const timer of renewalTimers) clearTimeout(timer);
    globalThis.fetch = previous;
    await rm(folder, { recursive: true, force: true });
  }
});

test("direct gateway credentials renew without blocking a still-valid request", async (context) => {
  const fixture = await gatewayCacheFixture(context);
  const { credentials, selection } = fixture;
  let calls = 0, releaseRefresh, request;
  const refresh = new Promise(resolve => { releaseRefresh = resolve; });
  fixture.call = async () => {
    calls += 1;
    const token = calls === 1 ? "first-token" : "renewed-token";
    if (calls > 1) await refresh;
    return fixture.issue(token);
  };
  try {
    assert.equal((await credentials("control-access", selection)).access_token, "first-token");
    fixture.advance(250_000);
    let completed = false;
    request = credentials("control-access", selection).then(value => { completed = true; return value; });
    await waitForCache(() => completed && calls === 2);
    assert.equal(completed, true, "A slow renewal must not hold a still-valid gateway credential");
    assert.equal((await request).access_token, "first-token");
    assert.equal(calls, 2);
    fixture.advance(50_000);
    const expired = credentials("control-access", selection);
    releaseRefresh();
    assert.equal((await expired).access_token, "renewed-token");
    assert.equal(calls, 2, "Concurrent refreshes must share one credential request");
  } finally {
    releaseRefresh();
    if (request) await request;
  }
});

for (const remaining of [61_000, 60_000, 15_001, 15_000, 0])
test(`gateway cache respects nonblocking renewal and expiry boundary at ${remaining}ms`, async context => {
  const fixture = await gatewayCacheFixture(context);
  let calls = 0, releaseRenewal;
  const renewal = new Promise(resolve => { releaseRenewal = resolve; });
  fixture.call = async () => {
    calls += 1;
    if (calls > 1) await renewal;
    return fixture.issue(calls === 1 ? "initial-token" : "renewed-token");
  };
  const { credentials, selection } = fixture;
  let request;
  try {
    await credentials("control-access", selection);
    fixture.advance(300_000 - remaining);
    let completed = false;
    request = credentials("control-access", selection).then(value => {
      completed = true;
      return value;
    });
    await waitForCache(() => calls === (remaining > 60_000 ? 1 : 2) && completed === (remaining > 15_000));
    assert.equal(completed, remaining > 15_000);
    assert.equal(calls, remaining > 60_000 ? 1 : 2);
    releaseRenewal();
    assert.equal((await request).access_token, remaining > 15_000 ? "initial-token" : "renewed-token");
    if (calls > 1 && remaining > 15_000) {
      fixture.advance(remaining + 1);
      assert.equal((await credentials("control-access", selection)).access_token, "renewed-token");
    }
  } finally {
    releaseRenewal();
    if (request) await request;
  }
});

test("one-hour gateway credentials refresh before expiry and stop after logout", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let authorization, calls = 0;
  const fixture = await gatewayCacheFixture(context, {
    lifetimeMs: 3_600_000, getAuthorization: async () => authorization,
  });
  authorization = { access: "control-access", selection: fixture.selection };
  fixture.call = async () => fixture.issue("token-" + ++calls);
  await fixture.credentials(authorization.access, fixture.selection);
  fixture.advance(3_540_000);
  context.mock.timers.tick(3_540_000);
  await waitForCache(() => calls === 2);
  assert.equal(calls, 2, "Refresh must start without waiting for another inference request");
  fixture.advance(60_000);
  assert.equal((await fixture.credentials(authorization.access, fixture.selection)).access_token, "token-2");
  authorization = null;
  fixture.advance(3_540_000);
  context.mock.timers.tick(3_540_000);
  await new Promise(setImmediate);
  assert.equal(calls, 2, "Logging out must stop scheduled credential requests");
});

test("shared gateway cache reuses another instance's refreshed authorization without contacting the server", async context => {
  const fixture = await gatewayCacheFixture(context, { lifetimeMs: 3_600_000 });
  let issues = 0;
  fixture.call = async () => fixture.issue("token-" + ++issues);
  const unexpected = context.mock.fn(async () => { throw new Error("The control plane is blocked"); });
  const reader = fixture.createCredentials(unexpected);
  const issued = await fixture.credentials("previous-access", fixture.selection);
  await reader("previous-access", fixture.selection);
  await fixture.credentials.rotateAuthorization("previous-access", "current-access", fixture.selection);
  const renewed = await fixture.credentials("current-access", fixture.selection);
  assert.notEqual(renewed.access_token, issued.access_token);
  assert.equal((await reader("current-access", fixture.selection)).access_token, renewed.access_token);
  assert.equal(unexpected.mock.callCount(), 0);
});

test("shared gateway cache observes a credential renewed while its reader was idle", async context => {
  const fixture = await gatewayCacheFixture(context, { lifetimeMs: 3_600_000 });
  let issued = 0;
  fixture.call = async () => fixture.issue("token-" + ++issued);
  const unexpected = context.mock.fn(async () => { throw new Error("The control plane is blocked"); });
  const reader = fixture.createCredentials(unexpected);
  await fixture.credentials("control-access", fixture.selection);
  await reader("control-access", fixture.selection);
  fixture.advance(3_600_001);
  const renewed = await fixture.credentials("control-access", fixture.selection);
  assert.equal((await reader("control-access", fixture.selection)).access_token, renewed.access_token);
  assert.equal(unexpected.mock.callCount(), 0);
});

test("a lagging OAuth rotation preserves another instance's newly authorized credential", async context => {
  const fixture = await gatewayCacheFixture(context, { lifetimeMs: 3_600_000 });
  let issued = 0;
  fixture.call = async () => fixture.issue("token-" + ++issued);
  const reader = fixture.createCredentials();
  await fixture.credentials("previous-access", fixture.selection);
  await reader("previous-access", fixture.selection);
  await fixture.credentials.rotateAuthorization("previous-access", "current-access", fixture.selection);
  const renewed = await fixture.credentials("current-access", fixture.selection);
  await reader.rotateAuthorization("previous-access", "current-access", fixture.selection);
  const unexpected = context.mock.fn(async () => { throw new Error("The control plane is blocked"); });
  assert.equal((await fixture.createCredentials(unexpected)("current-access", fixture.selection)).access_token,
    renewed.access_token);
  assert.equal(unexpected.mock.callCount(), 0);
});

for (const failure of ["authorization", "credential"])
test(`background gateway renewal recovers after a transient ${failure} failure`, async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const warnings = [];
  context.mock.method(console, "warn", message => warnings.push(message));
  let authorization, calls = 0, fail = true;
  const fixture = await gatewayCacheFixture(context, { getAuthorization: async () => {
    if (failure === "authorization" && fail) {
      fail = false;
      throw new Error("Temporary local authorization read failure");
    }
    return authorization;
  } });
  authorization = { access: "control-access", selection: fixture.selection };
  fixture.call = async () => {
    calls += 1;
    if (failure === "credential" && calls === 2)
      throw Object.assign(new Error("Service temporarily unavailable"), { status: 503 });
    return fixture.issue("token-" + calls);
  };
  await fixture.credentials(authorization.access, fixture.selection);
  fixture.advance(240_000);
  context.mock.timers.tick(240_000);
  await waitForCache(() => warnings.length === 1);
  assert.equal(warnings.length, 1, "Background failure must be visible");
  fixture.advance(10_000);
  context.mock.timers.tick(10_000);
  const expectedCalls = failure === "credential" ? 3 : 2;
  await waitForCache(() => calls === expectedCalls);
  assert.equal(calls, expectedCalls, "Renewal must recover without another inference request");
  fixture.advance(60_000);
  assert.equal((await fixture.credentials(authorization.access, fixture.selection)).access_token,
    "token-" + expectedCalls);
  assert.equal(calls, expectedCalls, "The recovered credential must already be cached");
});

test("signing out during a gateway renewal backoff stops the retry", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  context.mock.method(console, "warn", () => {});
  let authorization, calls = 0;
  const fixture = await gatewayCacheFixture(context, { getAuthorization: async () => authorization });
  authorization = { access: "control-access", selection: fixture.selection };
  fixture.call = async () => {
    calls += 1;
    if (calls > 1) throw Object.assign(new Error("Service unavailable"), { status: 503 });
    return fixture.issue("first-token");
  };
  await fixture.credentials(authorization.access, fixture.selection);
  fixture.advance(240_000);
  context.mock.timers.tick(240_000);
  await waitForCache(() => calls === 2);
  assert.equal(calls, 2);
  authorization = null;
  fixture.advance(60_000);
  context.mock.timers.tick(60_000);
  await new Promise(setImmediate);
  assert.equal(calls, 2, "Backoff must re-check the live account instead of restoring old authorization");
});

for (const denial of [{ status: 401 }, { status: 403 }, { signIn: "expired" }])
test(`background gateway renewal stops after authorization denial ${JSON.stringify(denial)}`, async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  context.mock.method(console, "warn", () => {});
  let calls = 0;
  const fixture = await gatewayCacheFixture(context, { getAuthorization: async () => {
    throw Object.assign(new Error("Authorization denied"), denial);
  } });
  fixture.call = async () => fixture.issue("token-" + ++calls);
  await fixture.credentials("control-access", fixture.selection);
  fixture.advance(240_000);
  context.mock.timers.tick(240_000);
  await new Promise(setImmediate);
  fixture.advance(60_000);
  context.mock.timers.tick(60_000);
  await new Promise(setImmediate);
  assert.equal(calls, 1, "Denied authorization must not issue another gateway credential");
});

for (const scope of ["model", "image"])
test(`${scope} gateway credentials never fall back to expired authorization after a renewal failure`, async context => {
  const fixture = await gatewayCacheFixture(context, { scope });
  await fixture.credentials("control-access", fixture.selection);
  fixture.call = async () => { throw Object.assign(new Error("server unavailable"), { status: 503 }); };
  fixture.advance(250_000);
  assert.equal((await fixture.credentials("control-access", fixture.selection)).access_token, "first-token");
  await new Promise(setImmediate);
  fixture.advance(50_000);
  await assert.rejects(fixture.credentials("control-access", fixture.selection), /server unavailable/);
});

for (const denial of [{ status: 401 }, { status: 403 }, { signIn: "expired" }])
test(`gateway credentials stop using cached authorization after ${JSON.stringify(denial)}`, async context => {
  const fixture = await gatewayCacheFixture(context);
  await fixture.credentials("control-access", fixture.selection);
  fixture.call = async () => { throw Object.assign(new Error("authorization denied"), denial); };
  fixture.advance(250_000);
  await fixture.credentials("control-access", fixture.selection);
  await new Promise(setImmediate);
  await assert.rejects(fixture.credentials("control-access", fixture.selection), /authorization denied/);
});

test("gateway credential cache can recover after its initial file read fails", async context => {
  const fixture = await gatewayCacheFixture(context);
  const cache = join(fixture.directory, "gateway-authorization.json");
  await mkdir(cache);
  await assert.rejects(fixture.credentials("access", fixture.selection), /cannot be read/);
  await rm(cache, { recursive: true });
  assert.equal((await fixture.credentials("access", fixture.selection)).access_token, "first-token");
});

for (const replacement of ["refresh", "reauth"])
for (const outcome of ["success", "denied"])
test(`gateway credential ${replacement} preserves binding checks after an older ${outcome} response`, async context => {
  const fixture = await gatewayCacheFixture(context);
  const { credentials, selection } = fixture;
  await credentials("first-access", selection);
  await credentials.rotateAuthorization("first-access", "rotated-access", selection);
  assert.equal((await credentials("rotated-access", selection)).access_token, "first-token");
  await assert.rejects(credentials("rotated-access", { ...selection, application_id: "foreign-app" }), /another/);
  fixture.advance(250_000);
  let releaseOld;
  const old = new Promise(resolve => { releaseOld = resolve; });
  fixture.call = async (path, body, access) => {
    if (access === "rotated-access") {
      await old;
      if (outcome === "denied") throw Object.assign(new Error("Old authorization denied"), { status: 401 });
      return fixture.issue("old-response");
    }
    return fixture.issue("new-response");
  };
  await credentials("rotated-access", selection);
  fixture.advance(50_000);
  const oldCompletion = credentials("rotated-access", selection).catch(error => error);
  if (replacement === "refresh")
    await credentials.rotateAuthorization("rotated-access", "latest-access", selection);
  await credentials("latest-access", selection);
  assert.equal((await credentials("latest-access", selection)).access_token, "new-response");
  releaseOld();
  await oldCompletion;
  fixture.call = async () => { throw new Error("Server blocked"); };
  assert.equal((await credentials("latest-access", selection)).access_token, "new-response");
  assert.equal(JSON.parse(await readFile(join(fixture.directory, "gateway-authorization.json"), "utf8")).access_token, "new-response");
});

test("user namespaces accept readable names and preserve stable authorization identity", async () => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-namespace-"));
  const nativeFetch = globalThis.fetch;
  try {
    for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "helpers.mjs", "quota.mjs"])
      await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
    for (const providerId of ["aigateway-user-edwin-012345abcdef", "aigateway-user-研发-012345abcdef", "aigateway-user-platform-user"]) {
      await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 4,
        platformOrigin: "https://platform.example", providerId, userId: "stable-user", userName: "Edwin", name: "User", icon: "data:image/svg+xml;base64,PHN2Zy8+" }));
      const hooks = await factory({ directory: folder, project: { id: "opencode" } });
      assert.equal(hooks.auth.provider, providerId);
      assert.equal(hooks.auth.icon, "data:image/svg+xml;base64,PHN2Zy8+");
      assert.equal(hooks.provider.id, providerId);
      const cfg = {};
      await hooks.config(cfg);
      assert.deepEqual(Object.keys(cfg.provider), [providerId]);
      if (providerId.includes("研发")) {
        let target, sent, sentBody;
        globalThis.fetch = async (input, init) => { target = input instanceof Request ? input.url : String(input); sent = init;
          sentBody = input instanceof Request ? await input.text() : undefined;
          return Response.json({ model: "fixture" }); };
        const loader = await hooks.auth.loader(async () => ({ type: "oauth", access: "fixture-token" }));
        const broken = loader.baseURL + "plugin://" + encodeURIComponent(providerId) + "/v1/chat/completions";
        const body = '{"model":"fixture"}';
        await loader.fetch(new Request(broken, { method: "POST", body }));
        assert.equal(target, loader.baseURL + "/chat/completions");
        assert.equal(sentBody, body);
        assert.equal(sent.headers.get("authorization"), "Bearer fixture-token");
        await assert.rejects(loader.fetch(broken.replace("/v1/chat/completions", "/v1/admin")), /outside/);
        await assert.rejects(loader.fetch(broken.replace(encodeURIComponent(providerId), "another-provider")), /outside/);
      }
    }
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 4,
      platformOrigin: "https://platform.example", providerId: "aigateway-user-../../other" }));
    await assert.rejects(factory({ directory: folder }), /Invalid user plugin bootstrap/);
  } finally { globalThis.fetch = nativeFetch; await rm(folder, { recursive: true, force: true }); }
});

test("entry exports only the plugin factory, not helpers the host would execute as plugins", () => {
  assert.deepEqual(Object.keys(entry), ["default"]);
});

for (const workerFlag of ["AIGATEWAY_PRICING_WORKER", "AIGATEWAY_NATIVE_IMAGE_WORKER"])
test(`${workerFlag} workers do not bootstrap, rename accounts or start image companions`, async () => {
  const root = await mkdtemp(join(tmpdir(), "ts-pricing-worker-")), folder = join(root, "magpie");
  const previousFlag = process.env[workerFlag], previousFetch = globalThis.fetch;
  try {
    await mkdir(folder);
    for (const file of ["index.mjs", "images.mjs", "native-images.mjs", "helpers.mjs", "quota.mjs"])
      await copyFile(new URL("../../../backend/services/client_user_plugin/" + file, import.meta.url), join(folder, file));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    const providerId = "aigateway-user-worker-fixture", state = join(folder, "aigateway-proxy-user", providerId);
    const selection = { application_id: "application", subscription_id: "subscription", gateway_id: "gateway" };
    await mkdir(state, { recursive: true });
    await writeFile(join(state, "installation.json"), '{"id":"keep-installation"}');
    await writeFile(join(state, "catalog.json"), JSON.stringify({ user: { id: "uid", name: "Edwin" },
      models: { m: { cost: { input: 2, output: 10, cache_read: .2, cache_write: 2.5 } } },
      images: [{ id: "image-fixture", protocol: "openai_images" }], selection }));
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 4,
      platformOrigin: "https://platform.example", providerId, userId: "uid", userName: "Edwin", name: "User", selection }));
    const auth = '{"aigateway-user-worker-fixture":{"type":"oauth","uid":"uid","accountId":"Keep manual label","access":"fixture-access"}}';
    await writeFile(join(folder, "plugin-auth.json"), auth);
    process.env[workerFlag] = "1";
    globalThis.fetch = async () => { throw new Error("Pricing worker must not call the platform here"); };
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")))).default;
    const plugin = await factory({ project: { id: "magpie" }, directory: folder });
    const models = await plugin.provider.models({}, { auth: { type: "oauth", access: "fixture-access" } });
    assert.equal(models.m.cost.cache.read, .2);
    const tokens = { access: "unchanged-access", refresh: "unchanged-refresh", expires: 1 };
    assert.deepEqual(await plugin.auth.refresh(tokens), tokens);
    await assert.rejects(plugin.auth.usage(async () => tokens), /maintenance worker/);
    assert.equal(await readFile(join(folder, "plugin-auth.json"), "utf8"), auth);
    assert.equal(await readFile(join(state, "installation.json"), "utf8"), '{"id":"keep-installation"}');
    await assert.rejects(readFile(join(state, "bootstrap-imported.json")), { code: "ENOENT" });
    await assert.rejects(readFile(join(state, "images-ready.json")), { code: "ENOENT" });
  } finally {
    if (previousFlag === undefined) delete process.env[workerFlag];
    else process.env[workerFlag] = previousFlag;
    globalThis.fetch = previousFetch;
    await rm(root, { recursive: true, force: true });
  }
});

test("SSE aliases preserve split UTF-8, tools, usage and real model differences", async () => {
  const original = 'event: response.created\ndata: {"response":{"model":"gpt-6-astra","id":"r","text":"中文"}}\n\nevent: message_start\ndata: {"message":{"model":"gpt-6-astra","id":"msg"}}\n\ndata: {"model":"other","call_id":"c","usage":{"output_tokens":2}}\n\ndata: [DONE]\n\n';
  const bytes = new TextEncoder().encode(original);
  const body = new ReadableStream({ start(controller) { for (const b of bytes) controller.enqueue(new Uint8Array([b])); controller.close(); } });
  const response = adaptModelResponse(new Response(body, { headers: { "content-type": "text/event-stream" } }), "astra-platform", "gpt-6-astra");
  const text = await response.text();
  assert.ok(text.includes('"model":"astra-platform"'));
  assert.ok(text.includes('"message":{"model":"astra-platform","id":"msg"}'));
  assert.ok(text.includes('"text":"中文"'));
  assert.ok(text.includes('"model":"other"'));
  assert.ok(text.includes('"call_id":"c"'));
  assert.ok(text.includes('"output_tokens":2'));
  assert.ok(text.includes("data: [DONE]"));
});

test("user plugin has OAuth only, dynamically replaces models and isolates credentials", async () => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-plugin-"));
  const previous = globalThis.fetch;
  try {
    await copyFile(new URL("../../../backend/services/client_user_plugin/index.mjs", import.meta.url), join(folder, "index.mjs"));
    await copyFile(new URL("../../../backend/services/client_user_plugin/images.mjs", import.meta.url), join(folder, "images.mjs"));
    await copyFile(new URL("../../../backend/services/client_user_plugin/native-images.mjs", import.meta.url), join(folder, "native-images.mjs"));
    await copyFile(new URL("../../../backend/services/client_user_plugin/helpers.mjs", import.meta.url), join(folder, "helpers.mjs"));
    await copyFile(new URL("../../../backend/services/client_user_plugin/quota.mjs", import.meta.url), join(folder, "quota.mjs"));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 2, platformOrigin: "https://platform.example", providerId: "aigateway-user-platform-user", userId: "uid", binding: "b", name: "User" }));
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")).href)).default;
    const plugin = await factory({ directory: folder, project: { id: "magpie" } });
    assert.deepEqual(plugin.auth.methods.map((x) => x.label), ["刷新模型", "重新登录", "查看额度趋势", "额度控制"]);
    assert.ok(plugin.auth.methods.every((x) => x.type === "oauth"));
    let current = { new: { id: "new", provider: { npm: "@ai-sdk/openai", api: "https://platform.example/api/v1/client-runtime" }, tool_call: true, reasoning: true, modalities: { input: ["text", "image"] } } };
    const selection = { application_id: "application", subscription_id: "subscription", gateway_id: "gateway" };
    let last;
    globalThis.fetch = async (url, init) => {
      last = { url: String(url), init };
      if (String(url).endsWith("/catalog") || String(url).endsWith("/refresh-models")) return Response.json({ user: { id: "uid", name: "Edwin" }, models: current, aliases: { new: "upstream" }, images: [], selection });
      if (String(url).endsWith("/usage")) return Response.json({ user: "Edwin", as_of: "2026-10-13T00:00:00Z",
        windows: [{ name: "个人月度 Token", amount: 100, limit: 100, used: 100, aside: true,
          resetsAt: "2026-11-01T00:00:00Z", span: 31 * 86400 }] });
      return Response.json({ model: "upstream", id: "response" });
    };
    const auth = { type: "oauth", access: "private-user-token", refresh: "refresh", expires: Date.now() + 900_000, uid: "uid" };
    await writeFile(join(folder, "plugin-auth.json"), JSON.stringify({ "aigateway-user-platform-user": auth }));
    const discovered = await plugin.provider.models({ models: { old: {} } }, { auth });
    assert.deepEqual(Object.keys(discovered), ["new"]);
    assert.equal(discovered.new.api.npm, "@ai-sdk/openai");
    assert.equal(discovered.new.api.url, "https://platform.example/api/v1/client-runtime");
    assert.equal(discovered.new.api.id, "new");
    assert.equal(discovered.new.capabilities.toolcall, true);
    assert.equal(discovered.new.capabilities.reasoning, true);
    assert.equal(discovered.new.capabilities.input.image, true);
    current = {};
    assert.deepEqual(Object.keys(await plugin.provider.models({}, { auth })), ["new"]);
    const refresh = await plugin.auth.methods[0].authorize();
    assert.equal(refresh.url, "");
    const refreshed = await refresh.callback();
    assert.equal(refreshed.access, auth.access);
    assert.equal(refreshed.accountId, "Edwin");
    assert.equal(refreshed.uid, "uid");
    assert.ok(last.url.endsWith("/refresh-models"));
    assert.equal(last.init.headers.Authorization, "Bearer private-user-token");
    await writeFile(join(folder, "aigateway-proxy-user/aigateway-user-platform-user/images-owned.json"), JSON.stringify({ providerId: "aigateway-user-platform-user-images" }));
    const catalogFetch = globalThis.fetch;
    globalThis.fetch = async (url, init) => {
      if (String(url).endsWith("/api/provider/remove")) throw new Error("Desktop mutation API unavailable");
      return catalogFetch(url, init);
    };
    assert.deepEqual(await plugin.provider.models({ models: { old: {} } }, { auth }), {});
    const data = await plugin.auth.usage(async () => auth);
    assert.equal(data.windows[0].aside, true);
    const savedBeforeView = await readFile(join(folder, "plugin-auth.json"), "utf8");
    const view = await plugin.auth.methods[2].authorize();
    assert.ok(view.url.startsWith("file:"));
    assert.ok((await readFile(new URL(view.url), "utf8")).includes("仅记录，不阻断"));
    assert.equal((await view.callback()).access, auth.access);
    assert.equal(await readFile(join(folder, "plugin-auth.json"), "utf8"), savedBeforeView);
    const workingFetch = globalThis.fetch;
    globalThis.fetch = async () => Response.json({ error: "invalid_grant" }, { status: 400 });
    await assert.rejects(plugin.auth.refresh({ refresh: "expired-refresh" }), (error) => error.signIn === "expired");
    globalThis.fetch = workingFetch;
    const loader = await plugin.auth.loader(async () => auth);
    await assert.rejects(loader.fetch("https://attacker.example/responses"), /outside/);
    await loader.fetch(loader.baseURL + "/responses", { body: '{"model":"new"}', headers: { "x-user-id": "forged", "Ocp-Apim-Subscription-Key": "wrong", Authorization: "agent-key" } });
    assert.equal(last.init.headers.get("authorization"), "Bearer private-user-token");
    assert.equal(last.init.headers.get("x-user-id"), null);
    assert.equal(last.init.headers.get("ocp-apim-subscription-key"), null);
    assert.equal(last.init.redirect, "manual");
    const cached = await readFile(join(folder, "aigateway-proxy-user/aigateway-user-platform-user/catalog.json"), "utf8");
    assert.ok(!cached.includes("private-user-token"));
    assert.deepEqual(await plugin.provider.models({}, {}), {});
  } finally { globalThis.fetch = previous; await rm(folder, { recursive: true, force: true }); }
});

test("profile metadata migrates existing slots by stable uid without touching other users or providers", async () => {
  const directory = await mkdtemp(join(tmpdir(), "ts-user-profile-"));
  try {
    const cfg = { providerId: "aigateway-user-platform-user", userId: "uuid-user" };
    const input = { project: { id: "magpie" }, directory };
    const path = join(directory, "plugin-auth.json");
    const legacy = { type: "oauth", access: "private-access", refresh: "private-refresh", uid: cfg.userId, accountId: cfg.userId };
    const other = { type: "oauth", access: "other-access", uid: "another-user", accountId: cfg.userId };
    await writeFile(path, JSON.stringify({ [cfg.providerId + "#old"]: legacy,
      [cfg.providerId + "#other"]: other, "aigateway-subscription": { type: "api", key: "legacy-key" } }));
    await syncAccountProfile(input, cfg, { id: cfg.userId, name: "Edwin" });
    let saved = JSON.parse(await readFile(path, "utf8"));
    assert.deepEqual(saved[cfg.providerId + "#old"], { ...legacy, accountId: "Edwin" });
    assert.deepEqual(saved[cfg.providerId + "#other"], other);
    assert.deepEqual(saved["aigateway-subscription"], { type: "api", key: "legacy-key" });
    await syncAccountProfile(input, cfg, { id: cfg.userId, name: "Renamed Edwin" });
    saved = JSON.parse(await readFile(path, "utf8"));
    assert.equal(saved[cfg.providerId + "#old"].accountId, "Renamed Edwin");
    assert.equal(Object.keys(saved).filter(id => id.startsWith(cfg.providerId)).length, 2);
    await assert.rejects(syncAccountProfile(input, cfg, { id: "attacker", name: "Edwin" }), /does not match/);
    assert.deepEqual(JSON.parse(await readFile(path, "utf8")), saved);
    await writeFile(path, JSON.stringify({ unrelated: { type: "api", key: "keep" } }));
    await syncAccountProfile(input, cfg, { id: cfg.userId, name: "Edwin" });
    assert.deepEqual(JSON.parse(await readFile(path, "utf8")), { unrelated: { type: "api", key: "keep" } });
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("downloaded OAuth imports once, preserves other accounts and cannot resurrect logout", async () => {
  const directory = await mkdtemp(join(tmpdir(), "ts-user-bootstrap-"));
  try {
    const cfg = { version: 4, providerId: "aigateway-user-platform-user", userId: "user", userName: "Edwin", installationId: "install",
      authorization: { type: "oauth", access: "tsca_test", refresh: "tscr_test", expires: Date.now() + 900_000,
        uid: "user", accountId: "Edwin", installationId: "install" } };
    const input = { project: { id: "magpie" }, directory };
    const other = { unrelated: { type: "api", key: "other" }, "aigateway-old": { type: "api", key: "legacy" } };
    const path = join(directory, "plugin-auth.json");
    await writeFile(path, JSON.stringify(other));
    assert.equal(await importBootstrap({ directory }, cfg), false);
    assert.equal(await importBootstrap(input, cfg), true);
    assert.deepEqual(JSON.parse(await readFile(path, "utf8")), { ...other, [cfg.providerId]: cfg.authorization });
    await writeFile(path, JSON.stringify(other));
    assert.equal(await importBootstrap(input, cfg), false);
    assert.deepEqual(JSON.parse(await readFile(path, "utf8")), other);
    assert.deepEqual(JSON.parse(await readFile(path + ".bak", "utf8")), other);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("first authorized import replaces stale unauthenticated installation and catalog state", async () => {
  const folder = await mkdtemp(join(tmpdir(), "ts-user-stale-bootstrap-"));
  try {
    const providerId = "aigateway-user-platform-user";
    for (const name of ["index.mjs", "helpers.mjs", "images.mjs", "native-images.mjs", "quota.mjs"]) await copyFile(new URL(`../../../backend/services/client_user_plugin/${name}`, import.meta.url), join(folder, name));
    await copyFile(new URL("../../../backend/services/client_plugin/pricing.mjs", import.meta.url), join(folder, "pricing.mjs"));
    const state = join(folder, "aigateway-proxy-user", providerId);
    await mkdir(state, { recursive: true });
    await writeFile(join(state, "installation.json"), JSON.stringify({ id: "old-install" }));
    await writeFile(join(state, "catalog.json"), JSON.stringify({ models: { stale: {} }, images: [] }));
    const authorization = { type: "oauth", access: "tsca_new", refresh: "tscr_new", expires: Date.now() + 900_000, uid: "user", accountId: "user", installationId: "new-install" };
    await writeFile(join(folder, "aigateway-user.config.json"), JSON.stringify({ version: 3, platformOrigin: "https://platform.example", providerId, userId: "user", name: "User", installationId: "new-install", authorization, catalog: { user: { id: "user", name: "user" }, models: { bundled: { id: "bundled" } }, images: [], aliases: {}, selection: { application_id: "application", subscription_id: "subscription", gateway_id: "gateway" } } }));
    const factory = (await import(pathToFileURL(join(folder, "index.mjs")).href)).default;
    const plugin = await factory({ project: { id: "magpie" }, directory: folder });
    assert.equal(JSON.parse(await readFile(join(state, "installation.json"), "utf8")).id, "new-install");
    assert.deepEqual(Object.keys(await plugin.provider.models({}, { auth: authorization })), ["bundled"]);
  } finally { await rm(folder, { recursive: true, force: true }); }
});
