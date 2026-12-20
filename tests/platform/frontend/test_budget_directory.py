import shutil
import subprocess
from pathlib import Path

from tests.support.paths import FRONTEND_SOURCE, REPOSITORY_ROOT


def test_budget_directory_filtering_and_read_pagination() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(
        [node, "--experimental-strip-types", "--test",
         str(Path(__file__).with_name("budget-directory.test.mjs"))],
        cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_budget_directory_controls_preserve_budget_mutations_and_primary_department() -> None:
    source = (FRONTEND_SOURCE / "data-sources/apim/pages/budget-page.tsx").read_text()
    assert "const [hideArchived, setHideArchived] = useState(true)" in source
    assert "const [expanded, setExpanded] = useState<Set<string>>(new Set())" in source
    assert "if (!expanded.has(organization.scope_id)) continue" in source
    assert "aria-expanded={expanded}" in source and "aria-pressed={selected}" in source
    assert 'aria-label="人员预算团队"' in source
    assert (
        '<SelectItem key={row.id} value={row.id} data-no-localize>{row.name}</SelectItem>'
        in source
    )
    assert '<span className="people-name-heading"><span>人员</span></span>' in source
    assert '<span><span>范围</span></span>' in source
    assert 'aria-label="人员预算部门"' not in source
    assert "budgetScopeDepartments" in source and "budgetScopeTeams" in source
    assert "readDepartmentBudgetPeople" in source and "readTeamBudgetMembers" in source
    assert 'dataSource.peopleBudgets(period, id, "", "all", start, size)' in source
    assert "selectedBudgetDepartment" in source and "selectionTooLarge" in source
    assert "dataSource.saveBudget(period, item.scope_type, item.scope_id, value)" in source
    assert "dataSource.deleteBudget(period, item.scope_type, item.scope_id)" in source
    assert "dataSource.saveDepartmentEnforcement(period, departmentId, mode)" in source
    assert "dataSource.bulkSavePeopleBudgets(submittedPeriod, write)" in source
    assert "period: submittedPeriod, write" in source
    assert "period === submittedPeriod && departmentId === write.department_id" in source
    editor = source.split("function BulkPeopleEditor", 1)[1].split(
        "function ModelAccessPicker", 1,
    )[0]
    assert "department_id: people.department_id" in editor
    assert 'allocation_mode: updateBudget ? mode : "preserve"' in editor
    assert 'user_ids: selection === "ids" ? selectedIds : []' in editor


def test_department_budget_edit_uses_the_parent_budget_mode() -> None:
    source = (FRONTEND_SOURCE / "data-sources/apim/pages/budget-page.tsx").read_text()
    assert "parentAllocated: budgetLimit(organization) != null" in source
    assert "parentAllocated: organization.token_limit != null" not in source
    assert 'const editDisabled = item.scope_type !== "organization" && !parentAllocated' in source


def test_directory_budget_entry_points_preserve_scope_and_menu_permissions() -> None:
    organization = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    budget = (FRONTEND_SOURCE / "data-sources/apim/pages/budget-page.tsx").read_text()
    assert 'canAccessMenu(user, "budgets")' in organization
    assert (
        'page: "budgets", organizationId: organization.id, unitId: selectedUnit?.id' in organization
    )
    assert 'selectedUnit?.kind === "team" ? "查看成员预算" : "查看预算"' in organization
    assert "budgetNavigationContext(" in budget
    assert "selectedScope ?? navigationContext.scope" in budget
    assert "teamId ?? navigationContext.teamId" in budget
    assert "current.has(parentScopeId)" in budget
    assert "new Set([...current, parentScopeId])" in budget
    assert 'get("budget_period")' in budget
    filterbar = budget.split('<div className="finops-filterbar budget-filterbar">', 1)[1].split(
        '<div className="finops-scroll-region">', 1
    )[0]
    assert "budget-period-control" in filterbar
    assert "budget-mode-badge" in filterbar
    assert "budget-scope-summary" not in filterbar
    assert "返回组织" not in filterbar


def test_people_budget_explanation_is_available_only_in_existing_help_tooltip() -> None:
    source = (FRONTEND_SOURCE / "data-sources/apim/pages/budget-page.tsx").read_text()
    heading = source.split('<div className="people-budget-heading">', 1)[1].split(
        '<div className="people-budget-scope">', 1
    )[0]
    assert "<FieldHelp>月度预算与长期模型访问分开管理。</FieldHelp>" in heading
    assert "<p>" not in heading
    assert "列表按需加载" not in heading
    for locale in ("en", "ja", "ko"):
        catalog = (FRONTEND_SOURCE / f"locales/{locale}/phrases-core.ts").read_text()
        assert '"月度预算与长期模型访问分开管理。":' in catalog
