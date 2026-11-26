export const FINOPS_NAVIGATE_EVENT = "finops:navigate"
export const DIRECTORY_BEFORE_LEAVE_EVENT = "directory:before-leave"

export type OrganizationPageTarget = {
	page: "organization-management" | "budgets"
	organizationId: string
	unitId?: string
	period?: string
}

export function organizationPageUrl(current: string, target: OrganizationPageTarget) {
	const url = new URL(current)
	url.searchParams.set("source", "apim")
	url.searchParams.set("page", target.page)
	url.searchParams.set("directory_org", target.organizationId)
	if (target.unitId) url.searchParams.set("directory_unit", target.unitId)
	else url.searchParams.delete("directory_unit")
	if (target.period) url.searchParams.set("budget_period", target.period)
	return url
}

export function navigateOrganizationPage(target: OrganizationPageTarget) {
	if (!window.dispatchEvent(new CustomEvent(DIRECTORY_BEFORE_LEAVE_EVENT, { cancelable: true }))) return false
	window.history.pushState(null, "", organizationPageUrl(window.location.href, target))
	window.dispatchEvent(new Event(FINOPS_NAVIGATE_EVENT))
	return true
}
