import shutil
import subprocess
from pathlib import Path

from tests.support.paths import FRONTEND_SOURCE, REPOSITORY_ROOT


def test_directory_management_api_and_setup_scripts() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(
        [node, "--experimental-strip-types", "--test",
         str(Path(__file__).with_name("organization-management-api.test.mjs")),
         str(Path(__file__).with_name("directory-setup-scripts.test.mjs"))],
        cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_mapping_row_uses_a_separate_field_for_each_input_or_select() -> None:
    source = (FRONTEND_SOURCE / "pages/directory-sync-panel.tsx").read_text()
    mapping = source.split("function MappingEditor", 1)[1].split("function BindingDialog", 1)[0]
    assert '<div key={index} className="directory-mapping-row">' in mapping
    assert '<Field key={index} className="directory-mapping-row">' not in mapping
    assert "<Field><FieldLabel htmlFor={`sync-group-${index}`}>" in mapping
    assert "<Field><FieldLabel>目标部门或团队</FieldLabel><DirectorySelect" in mapping
    assert "<Field><FieldLabel>成员范围</FieldLabel><DirectorySelect" in mapping
    assert mapping.count("</Field>") == 3


def test_sync_connections_mappings_jobs_and_changes_show_loading_skeletons() -> None:
    source = (FRONTEND_SOURCE / "pages/directory-sync-panel.tsx").read_text()
    assert "connections.isPending ? <DirectoryListSkeleton />" in source
    assert 'connection.scope === "selected_groups" && (mappings.isPending' in source
    assert "jobs.isPending ? <DirectoryListSkeleton />" in source
    assert "<tbody>{changes.isPending ? <DirectorySkeletonRows" in source
    assert "columns={syncColumnMinWidths.length}" in source
    assert 'aria-busy={changes.isPending}' in source
    assert 'connections.isPending ? "正在加载"' not in source
