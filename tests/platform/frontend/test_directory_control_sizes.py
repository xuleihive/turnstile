from tests.support.paths import FRONTEND_SOURCE


def test_directory_controls_use_explicit_size_metadata_and_scoped_menu_styles() -> None:
    button = (FRONTEND_SOURCE / "components/ui/button.tsx").read_text()
    directory = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert "data-size={size}" in button and "data-variant={variant}" in button
    assert 'className="directory-person-menu"' in directory
    assert '[data-size="sm"]' in styles
    assert '[data-size^="icon"]' in styles
    assert '.directory-person-menu [data-slot="dropdown-menu-item"] > svg' in styles
    assert "width: 14px; height: 14px; flex: 0 0 14px" in styles


def test_directory_header_and_permission_tags_keep_compact_readable_dimensions() -> None:
    directory = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert '<FolderTree size={17} aria-hidden="true" />' in directory
    assert 'className="directory-table directory-people-table"' in directory
    assert "minWidths={peopleColumnMinWidths}" in directory
    assert "const peopleColumnMinWidths = [160, 160, 200, 160, 116, 100, 60] as const" in directory
    assert ".directory-people-table th:nth-child(5) { width: 116px; }" in styles
    tags = styles.split('.directory-permission-tags [data-slot="badge"]', 1)[1].split("}", 1)[0]
    assert "white-space: nowrap" in tags and "flex: 0 0 auto" in tags
    assert "overflow-wrap: normal" in tags and "max-width: none" in tags
    assert (
        ".directory-people-table th:nth-child(3) { width: 200px; white-space: nowrap; }"
        in styles
    )


def test_directory_add_and_disclosure_controls_share_the_right_edge() -> None:
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    heading = styles.split(".directory-tree-heading {", 1)[1].split("}", 1)[0]
    assert "padding: 2px 0 14px 8px" in heading
    disclosure = styles.split(".directory-organization-toggle {", 1)[1].split("}", 1)[0]
    assert "width: 28px" in disclosure and "flex: 0 0 28px" in disclosure


def test_directory_heading_keeps_name_archive_and_organization_source_status() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    heading = source.split('className="directory-context-heading"><div><h2', 1)[1].split(
        "</div><div>", 1,
    )[0]
    assert "{selectedUnit?.name ?? organization.name}" in heading
    assert "!selectedUnit && capabilities.can_manage_connections && connections.data" in heading
    assert 'className="directory-source-badge"' in heading
    assert 'item.organization_id === organization.id' in heading
    assert "<Badge variant=\"outline\">未接入外部目录</Badge>" in heading
    assert (
        'managedDirectoryStatus(selectedUnit?.status ?? organization.status) === "archived"'
        in heading
    )
    assert '<Badge variant="outline">已归档</Badge>' in heading
    loading = source.split("function DirectoryContentSkeleton()", 1)[1].split(
        "</div></div>", 1,
    )[0]
    assert "directory-skeleton-badge" not in loading


def test_directory_creation_buttons_and_hover_colors_follow_the_theme_variants() -> None:
    directory = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    for label in ("新增人员", "添加成员"):
        line = next(line for line in directory.splitlines() if f">{label}</Button>" in line)
        assert 'variant="outline" size="sm"' in line
    assert '[data-slot="button"]:hover:not(:disabled)' not in styles
    outline = styles.split(
        '.directory-dialog [data-slot="button"][data-variant="outline"] {', 1
    )[1].split("}", 1)[0]
    assert "background: var(--background)" in outline
    assert "color: var(--foreground)" in outline
    assert "border-color: var(--border)" in outline
    assert '[data-variant="outline"]:hover:not(:disabled)' in styles
    assert '[data-variant="default"]:hover:not(:disabled)' in styles
    assert "var(--primary) 85%, var(--background)" in styles


def test_enabled_person_status_uses_the_success_theme_without_recoloring_other_badges() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert (
        '<Badge className="directory-person-status" variant={person.status === "active"'
        in source
    )
    assert '!person.source_disabled ? "secondary" : "outline"' in source
    status = styles.split('.directory-person-status[data-variant="secondary"] {', 1)[1].split(
        "}", 1,
    )[0]
    assert "color: var(--success)" in status
    assert "background: color-mix(in srgb, var(--success) 10%, transparent)" in status


def test_person_action_dialog_controls_and_status_values_are_consistent() -> None:
    source = (FRONTEND_SOURCE / "pages/organization-management-page.tsx").read_text()
    action = source.split("function PersonActionDialog", 1)[1].split(
        "function AddMembersDialog", 1,
    )[0]
    controls = (FRONTEND_SOURCE / "components/directory-controls.tsx").read_text()
    styles = (FRONTEND_SOURCE / "styles/organization-management.css").read_text()
    assert "DialogClose" not in action
    assert '<Button type="button" variant="outline" disabled={save.isPending}' in action
    assert 'onClick={close}>取消</Button>' in action
    assert "confirmLeave(onClose)" in action
    assert '<dl className="directory-status-facts">' in action
    assert "<dt>人员状态</dt><dd><Badge>" in action
    assert 'className="directory-team-name" data-no-localize' in action
    assert 'title={selected?.display ? undefined : selectedLabel}' in controls
    assert "<SelectValue>{selected?.display ?? selectedLabel}</SelectValue>" in controls
    assert 'className="directory-select-content"' in controls
    trigger = styles.split('\n.directory-dialog [data-slot="select-trigger"] {', 1)[1].split(
        "}", 1,
    )[0]
    assert "width: 100%" in trigger and "min-width: 0" in trigger and "font-size: 12px" in trigger
    assert '.directory-status-facts [data-slot="badge"] { width: fit-content' in styles
