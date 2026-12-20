import { canDownloadPlugin, type AuthUser } from "../api/auth"

/** Navigation only; API data scopes and APIM admission remain independently enforced. */
export function canAccessMenu(user: AuthUser | null, page: string): boolean {
  if (!user) return false
  if (page === "settings" || page === "my-usage" || page === "models" || page === "model-router") return true
  if (page === "client-downloads")
    return canDownloadPlugin(user, "user-plugin") || canDownloadPlugin(user, "subscription-plugin")
  return hasMenuPermission(user, page)
}

export function hasMenuPermission(user: AuthUser | null, page: string): boolean {
  return !!user && (user.role === "owner" || (user.menu_permissions ?? ["user-settings", "finops-invoke"]).includes(page))
}

export function canAccessSettingsConfiguration(user: AuthUser | null): boolean {
  return !!user && (user.role === "owner" || (user.menu_permissions ?? []).includes("settings"))
}
