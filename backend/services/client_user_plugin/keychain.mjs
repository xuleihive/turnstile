let native;

export async function systemCredentialStore(service) {
  if (process.platform !== "darwin" || typeof Bun === "undefined")
    throw new Error("JWT-only user plugins require macOS Keychain and the native Bun host");
  if (!native) {
    const { dlopen, ptr, toArrayBuffer } = await import("bun:ffi");
    const security = dlopen("/System/Library/Frameworks/Security.framework/Security", {
      SecKeychainFindGenericPassword: { args: ["ptr", "u32", "ptr", "u32", "ptr", "ptr", "ptr", "ptr"], returns: "i32" },
      SecKeychainAddGenericPassword: { args: ["ptr", "u32", "ptr", "u32", "ptr", "u32", "ptr", "ptr"], returns: "i32" },
      SecKeychainItemModifyAttributesAndData: { args: ["ptr", "ptr", "u32", "ptr"], returns: "i32" },
      SecKeychainItemDelete: { args: ["ptr"], returns: "i32" },
      SecKeychainItemFreeContent: { args: ["ptr", "ptr"], returns: "i32" },
    });
    const core = dlopen("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation", {
      CFRelease: { args: ["ptr"], returns: "void" },
    });
    native = { securityLibrary: security, coreLibrary: core,
      security: security.symbols, core: core.symbols, ptr, toArrayBuffer };
  }
  const { security, core, ptr, toArrayBuffer } = native;
  const serviceBytes = new TextEncoder().encode(service), account = new TextEncoder().encode("authorization");
  const pointer = bytes => Number(new DataView(bytes.buffer).getBigUint64(0, true));
  const checked = status => {
    if (status !== 0) throw new Error(`Keychain credential operation failed (${status})`);
  };
  const find = () => {
    const size = new Uint8Array(4), data = new Uint8Array(8), item = new Uint8Array(8);
    const status = security.SecKeychainFindGenericPassword(null, serviceBytes.length, ptr(serviceBytes),
      account.length, ptr(account), ptr(size), ptr(data), ptr(item));
    if (status === -25300) return null;
    checked(status);
    return { size: new DataView(size.buffer).getUint32(0, true), data: pointer(data), item: pointer(item) };
  };
  const release = found => {
    try { if (found.data) checked(security.SecKeychainItemFreeContent(null, found.data)); }
    finally { if (found.item) core.CFRelease(found.item); }
  };
  return {
    async read() {
      const found = find();
      if (!found) return null;
      try {
        const bytes = new Uint8Array(toArrayBuffer(found.data, 0, found.size)).slice();
        try { return JSON.parse(new TextDecoder().decode(bytes)); }
        catch { throw new Error("Keychain authorization record is invalid"); }
      } finally { release(found); }
    },
    async write(value) {
      const bytes = new TextEncoder().encode(JSON.stringify(value));
      const found = find();
      if (found) {
        try { checked(security.SecKeychainItemModifyAttributesAndData(found.item, null, bytes.length, ptr(bytes))); }
        finally { release(found); }
      } else {
        checked(security.SecKeychainAddGenericPassword(null, serviceBytes.length, ptr(serviceBytes),
          account.length, ptr(account), bytes.length, ptr(bytes), null));
      }
    },
    async remove() {
      const found = find();
      if (!found) return;
      try { checked(security.SecKeychainItemDelete(found.item)); }
      finally { release(found); }
    },
  };
}
