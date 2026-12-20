import shutil
import subprocess
from pathlib import Path

from tests.support.paths import FRONTEND_SOURCE, REPOSITORY_ROOT


def test_directory_visibility_and_selection_behavior() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(
        [node, "--experimental-strip-types", "--test",
         str(Path(__file__).with_name("directory-visibility.test.mjs"))],
        cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_directory_uses_two_managed_statuses_and_default_archive_filter() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert "const [hideArchived, setHideArchived] = useState(true)" in source
    assert 'aria-label="隐藏已归档"' in source
    assert "confirmDirectoryLeave(() => setHideArchived(Boolean(checked)))" in source
    assert "visibleOrganizations.map" in source
    assert "visibleUnits.filter" in source
    assert "sortDirectoryNodes(organizations.data ?? [], locale)" in source
    assert "sortDirectoryNodes(units.data ?? [], locale)" in source
    assert "directoryOrganizationSelection(sortedOrganizations" in source
    assert 'status: person.status === "active" ? "archived" : "active"' in source
    assert "Record<ManagedDirectoryStatus, string>" in source
    assert "inactive:" not in source
    assert "setOrganizationId(effectiveOrgId); setUnitId" in source
    assert "setUnitId(effectiveUnitId)" in source
    for locale in ("en", "ja", "ko"):
        catalog = (FRONTEND_SOURCE / f"locales/{locale}/phrases-core.ts").read_text()
        assert '"隐藏已归档":' in catalog


def test_each_organization_row_is_one_disclosure_button_with_a_right_side_arrow() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert "expandedOrganizations[org.id] ?? org.id === effectiveOrgId" in source
    assert (
        'onClick={() => selectOrganization(org.id)} '
        'aria-expanded={expanded}'
    ) in source
    assert '<span data-no-localize title={org.name}>{org.name}</span>' in source
    assert '<span className="directory-organization-toggle" data-expanded={expanded}' in source
    assert '...current, [id]: !(current[id] ?? id === effectiveOrgId)' in source
    assert "hidden={!expanded}" in source
    assert "treeUnits.get(org.id)" in source
    assert "selectUnit(org.id, unit.id)" in source
    assert "selectUnit(org.id, team.id)" in source
    css = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert ".directory-organization-row { display: flex;" in css
    assert "flex: 0 0 28px" in css
    assert 'cn("directory-organization-row", effectiveOrgId === org.id' in source
    assert ".directory-organization-row:hover, .directory-organization-row.selected" in css
    assert "width: auto; background: transparent;" in css


def test_directory_shows_skeletons_for_initial_and_expanded_tree_loading() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert "capabilities && !canRead" in source
    assert "!capabilities || organizations.isPending ? <DirectoryTreeSkeleton />" in source
    assert "treeQueries[index].isPending" in source
    assert "treePending.get(org.id) ? <DirectoryTreeSkeleton childrenOnly />" in source
    assert "Boolean(unitId && units.isPending) ? <DirectoryContentSkeleton />" in source
    assert 'role="status" aria-label="正在加载" aria-busy="true"' in source


def test_directory_people_loading_preserves_table_rows_and_hides_unknown_counts() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert "const peoplePending = people.isPending || units.isPending" in source
    assert "<tbody>{peoplePending ? <DirectorySkeletonRows" in source
    assert "columns={peopleColumnMinWidths.length}" in source
    controls = (FRONTEND_SOURCE / "components/directory-controls.tsx").read_text()
    assert "Array.from({ length: columns }, (_, column)" in controls
    assert 'className="directory-people-panel" aria-busy={peoplePending}' in source
    assert 'directory-skeleton-summary" aria-hidden="true"' in source
    css = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert ".directory-skeleton-node[data-level=\"2\"] { padding-left: 43px; }" in css
    assert "@media (prefers-reduced-motion: reduce)" in css


def test_directory_tree_items_have_two_pixel_gaps_without_opening_hidden_groups() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert 'className="directory-tree-group" hidden={!expanded}' in source
    css = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert (
        ".directory-tree-nodes, .directory-tree-group:not([hidden]), "
        ".directory-tree-skeleton { display: flex; flex-direction: column; gap: 2px; }"
    ) in css


def test_directory_administrator_and_audit_loading_use_skeletons() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    assert "const administratorsPending = existing.isPending || people.isPending" in source
    assert "{administratorsPending ? <DirectoryListSkeleton />" in source
    assert 'aria-busy={audit.isPending}' in source
    assert "{audit.isPending ? <DirectoryListSkeleton />" in source
