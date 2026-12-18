from tests.support.paths import FRONTEND_SOURCE


def test_model_platform_labels_order_and_page_headings_match() -> None:
    app = (FRONTEND_SOURCE / "app.tsx").read_text()
    group = app.split('label: "模型平台"', 1)[1].split('label: "组织治理"', 1)[0]
    items = [
        '{ label: "模型管理", icon: Cpu, page: "models" }',
        '{ label: "负载均衡", icon: Network, page: "apim-native-routes" }',
        '{ label: "模型路由", icon: Workflow, page: "model-router" }',
        '{ label: "发布历史", icon: History, page: "gateway-releases" }',
        '{ label: "订阅管理", icon: KeyRound, page: "applications" }',
    ]
    positions = [group.index(item) for item in items]
    assert positions == sorted(positions)
    assert '{ label: "订阅",' not in group and '{ label: "APIM 后端池",' not in group
    assert 'page === "applications"\n          ? "订阅管理"' in app
    assert 'page === "apim-native-routes"\n        ? "模型负载均衡"' in app
    pools = (FRONTEND_SOURCE / "pages/apim-native-routes-page.tsx").read_text()
    subscriptions = (FRONTEND_SOURCE / "pages/applications-page.tsx").read_text()
    releases = (FRONTEND_SOURCE / "pages/gateway-releases-page.tsx").read_text()
    assert "<h1>模型负载均衡</h1>" in pools
    assert "<DialogTitle>模型负载均衡</DialogTitle>" in pools
    assert 'aria-label="搜索负载均衡"' in pools
    assert 'aria-label="打开模型负载均衡列表"' in app
    assert "<h1>订阅管理</h1>" in subscriptions
    assert 'onClick={openApplicationRoute(null, detailCategory)}>订阅管理</a>' in subscriptions
    assert 'ChangeColumn title="负载均衡"' in releases
    assert 'aria-label="APIM 后端池列表"' in pools
    assert "加载 APIM 后端池列表" in pools
    for locale in ("en", "ja", "ko"):
        catalog = (FRONTEND_SOURCE / f"locales/{locale}/phrases-core.ts").read_text()
        for phrase in (
            "负载均衡", "订阅管理", "打开负载均衡列表", "搜索负载均衡", "负载均衡列表",
            "加载负载均衡列表", "无法加载负载均衡", "无法加载负载均衡：", "调整负载均衡列表宽度",
        ):
            assert f'"{phrase}":' in catalog


def test_organization_governance_precedes_platform_settings() -> None:
    app = (FRONTEND_SOURCE / "app.tsx").read_text()
    group = app.split('label: "组织治理"', 1)[1].split('label: "平台设置"', 1)[0]
    assert group.index('label: "组织管理"') < group.index('label: "权限管理"')
    assert 'selectedDataSource === "apim"' in group
    assert "directoryCapabilities" not in group
    assert 'page: "organization-management"' in group
    assert 'item.id === "budgets"' in group
    assert 'page: "settings"' not in group
    settings_group = app.split('label: "平台设置"', 1)[1].split("const visibleNavGroups", 1)[0]
    assert 'label: "系统设置"' in settings_group and 'page: "settings"' in settings_group
    assert 'item.id !== "budgets"' in app
    assert 'label: "系统管理"' not in app
    assert 'label: "设置"' not in group
    settings = (FRONTEND_SOURCE / "pages/settings-page.tsx").read_text()
    assert "<h1>系统配置</h1>" in settings
    assert 'aria-label="系统配置"' in settings
    for locale in ("en", "ja", "ko"):
        catalog = (FRONTEND_SOURCE / f"locales/{locale}/phrases-core.ts").read_text()
        assert '"组织治理":' in catalog
        assert '"平台设置":' in catalog
        assert '"系统配置":' in catalog
