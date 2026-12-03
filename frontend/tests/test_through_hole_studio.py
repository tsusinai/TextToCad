"""Playwright regression against Vite and a live geometry backend.

Run with pytest and playwright installed. Set TEXTTOCAD_STUDIO_URL to the Studio
URL including its ?backend= URL. TEXTTOCAD_CHROMIUM can select a local Chromium.
Set TEXTTOCAD_STUDIO_ARTIFACT_ROOT to the test backend's temporary artifact
directory to run the browser tests with the generated multi-hole fixtures.
Set TEXTTOCAD_EXPECT_LLM=1 when running only test_generate_and_resize_polar_flange
with an authorized, configured planning provider. The default suite runs offline.
"""

from copy import deepcopy
import math
import os
from pathlib import Path
import re
import runpy
import shutil
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest

studio_url = os.getenv("TEXTTOCAD_STUDIO_URL")
pytestmark = pytest.mark.skipif(not studio_url, reason="TEXTTOCAD_STUDIO_URL must point to a running Studio")


def studio_page(browser):
    page = browser.new_page(reduced_motion="reduce", locale="zh-CN", viewport={"width": 1024, "height": 768})
    page.route("https://fonts.googleapis.com/**", lambda route: route.abort())
    # Keep continuous animation off, while model loads and view controls still draw with SwiftShader.
    page.add_init_script("window.requestAnimationFrame = () => 0; window.cancelAnimationFrame = () => {};")
    return page


def test_apply_reopen_and_restore_axial_through_hole():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver, driver.chromium.launch(
        executable_path=os.getenv("TEXTTOCAD_CHROMIUM") or shutil.which("chromium"),
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-gpu-compositing"],
    ) as browser:
        page = studio_page(browser)
        expect = playwright.expect
        expect.set_options(timeout=30000)
        page.goto(studio_url, wait_until="domcontentloaded")
        page.locator("textarea").fill("直径24mm、高35mm的圆柱体，带Z轴中心通孔。")
        with page.expect_response(lambda response: response.url.endswith("/v1/jobs") and response.request.method == "POST") as queued:
            page.get_by_role("button", name="生成三维模型").press("Enter")

        panel = page.get_by_role("region", name="轴向通孔")
        expect(panel.get_by_text("当前 Ø12 mm · Z 轴")).to_be_visible()
        job = queued.value.json()["job_id"]
        original = page.request.get(f"{queued.value.url}/{job}").json()["result"]
        original_id = original["model_id"]
        current_id = page.locator(".model-name > span")
        assert parse_qs(urlsplit(page.url).query)["project"] == [original_id]
        page.reload(wait_until="domcontentloaded")
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        expect(panel.get_by_text("当前 Ø12 mm · Z 轴")).to_be_visible()
        baseline_exports = page.locator(".export-list")
        expect(baseline_exports.get_by_role("button", name=re.compile(r"^STEP"))).to_be_visible()
        page.get_by_role("button", name="CAD 尺寸量测").press("Enter")
        hud = page.get_by_label("CAD Metrology and Metrics")
        expect(hud.get_by_text("B-Rep 有效")).to_be_visible()

        page.get_by_role("button", name="TOP", exact=True).press("Enter")
        marker = page.get_by_role("button", name="孔口 hole_cylinder · Ø12 mm", exact=True)
        expect(marker).to_be_visible()
        marker.click(force=True)
        expect(marker).to_have_attribute("aria-pressed", "true")
        expect(panel.get_by_label("切削节点")).to_have_value("hole_cylinder")
        expect(panel.get_by_text(f"版本 {original_id[:8].upper()} · hole_cylinder")).to_be_visible()
        panel.get_by_role("button", name="清除选择").press("Enter")
        expect(marker).to_have_attribute("aria-pressed", "false")
        expect(panel.get_by_label("新直径（mm）")).to_have_count(0)

        panel.get_by_label("切削节点").select_option("hole_cylinder")
        expect(marker).to_have_attribute("aria-pressed", "true")
        input_field = panel.get_by_label("新直径（mm）")
        apply = panel.get_by_role("button", name="编译并应用")
        input_field.fill("0")
        expect(apply).to_be_disabled()
        expect(panel.get_by_text("请输入大于 0 的有限数值。")).to_be_visible()
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        input_field.fill("14")
        expect(panel.get_by_text("Ø12 mm → Ø14 mm")).to_be_visible()
        expect(panel.get_by_text("parameters.hole_radius.value · 6 → 7")).to_be_visible()

        compile_path = "**/v1/ir/compile"
        cors = {"access-control-allow-origin": "*"}

        def reject_compile(route):
            if route.request.method != "POST":
                route.continue_()
                return
            route.fulfill(status=422, headers=cors, json={"detail": {"constraints": {"violations": [
                {"message": "测试约束拒绝此直径"},
            ]}}})

        page.route(compile_path, reject_compile)
        apply.press("Enter")
        expect(panel.get_by_role("alert")).to_contain_text("测试约束拒绝此直径")
        expect(panel.get_by_text("当前 Ø12 mm · Z 轴")).to_be_visible()
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        page.unroute(compile_path, reject_compile)

        def reject_glb(route):
            route.fulfill(status=404, headers=cors, json={"detail": "测试 GLB 不可用"})

        glb_path = re.compile(r"/download\?format=glb$")
        page.route(glb_path, reject_glb)
        apply.press("Enter")
        expect(panel.get_by_role("alert")).to_contain_text("测试 GLB 不可用")
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        page.unroute(glb_path, reject_glb)

        def reject_measure(route):
            route.fulfill(status=503, headers=cors, json={"detail": "测试量测服务不可用"})

        measure_path = "**/v1/models/*/measure"
        page.route(measure_path, reject_measure)
        held = []

        def hold_compile(route):
            if route.request.method == "POST":
                held.append(route)
            else:
                route.continue_()

        page.route(compile_path, hold_compile)
        with page.expect_request(lambda request: request.url.endswith("/v1/ir/compile") and request.method == "POST"):
            apply.press("Enter")
        expect(panel.get_by_role("button", name="正在编译与校验…")).to_be_disabled()
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile") and response.request.method == "POST") as compile_response:
            held[0].continue_()
        page.unroute(compile_path)

        edited = deepcopy(original["design_ir"])
        edited["parameters"]["hole_radius"]["value"] = 7
        assert compile_response.value.request.post_data_json == {
            "ir": edited, "persist": True, "through_hole": {"parent_id": original_id, "cutter_id": "hole_cylinder"},
        }
        assert compile_response.value.ok
        revised = compile_response.value.json()
        assert revised["metrics"]["feature_metrics"]["hole_diameters_mm"] == [14.0]
        change_applied = panel.get_by_text("当前 Ø14 mm · Z 轴")
        compile_error = panel.get_by_role("alert")
        expect(change_applied.or_(compile_error)).to_be_visible()
        if compile_error.is_visible():
            pytest.fail(compile_error.inner_text())
        expect(current_id).to_have_text(f"ID {revised['model_id'][:8].upper()}")
        expect(panel.get_by_label("切削节点")).to_have_value("")
        expect(panel.get_by_label("新直径（mm）")).to_have_count(0)
        expect(hud.get_by_role("alert")).to_contain_text("测试量测服务不可用")
        expect(hud.get_by_text("零件体积")).to_have_count(0)
        expect(hud.get_by_text("B-Rep 有效")).to_have_count(0)
        page.unroute(measure_path, reject_measure)

        expect(baseline_exports.get_by_role("button", name=re.compile(r"^(STEP|3MF)"))).to_have_count(0)
        for format_name in ("GLB", "STL"):
            with page.expect_download() as file:
                baseline_exports.get_by_role("button", name=re.compile(f"^{format_name}")).press("Enter")
            assert file.value.suggested_filename == f"FORMA-{revised['model_id'][:8]}.{format_name.lower()}"
            data = file.value.path().read_bytes()
            assert data.startswith(b"glTF") if format_name == "GLB" else len(data) > 84

        revision_id = revised["model_id"]
        project_url = page.url
        assert parse_qs(urlsplit(project_url).query)["project"] == [revision_id]
        page.reload(wait_until="domcontentloaded")
        expect(change_applied).to_be_visible()
        expect(panel.get_by_label("切削节点")).to_have_value("")
        expect(current_id).to_have_text(f"ID {revision_id[:8].upper()}")
        expect(page.get_by_role("button", name=f"打开版本 {original['title']}", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name=re.compile(r"打开版本 .*Ø14 mm"))).to_be_visible()

        project_id = page.get_by_label("项目版本 ID")
        open_project = page.get_by_role("button", name="打开项目", exact=True)
        project_error = page.locator(".project-reopen").get_by_role("alert")

        project_id.fill("https://example.invalid/model")
        open_project.press("Enter")
        expect(project_error).to_contain_text("32 位十六进制")
        project_id.fill("a" * 32)
        open_project.press("Enter")
        expect(project_error).to_contain_text("model not found")
        expect(change_applied).to_be_visible()
        assert page.url == project_url

        def incompatible_revision(route):
            response = route.fetch()
            record = response.json()
            record["studio_revision"]["schema_version"] = 2
            route.fulfill(response=response, json=record)

        revision_manifest = re.compile(rf"/v1/models/{revision_id}/manifest\?reopen=true$")
        page.route(revision_manifest, incompatible_revision)
        project_id.fill(revision_id)
        open_project.press("Enter")
        expect(project_error).to_contain_text("不兼容的通孔修订记录")
        expect(current_id).to_have_text(f"ID {revision_id[:8].upper()}")
        assert page.url == project_url
        page.unroute(revision_manifest, incompatible_revision)

        page.route(glb_path, reject_glb)
        panel.get_by_role("button", name="恢复上一版").press("Enter")
        expect(project_error).to_contain_text("测试 GLB 不可用")
        expect(change_applied).to_be_visible()
        assert page.url == project_url
        page.unroute(glb_path, reject_glb)

        panel.get_by_role("button", name="恢复上一版").press("Enter")
        expect(panel.get_by_text("当前 Ø12 mm · Z 轴")).to_be_visible()
        expect(panel.get_by_label("切削节点")).to_have_value("")
        expect(current_id).to_have_text(f"ID {original_id[:8].upper()}")
        page.get_by_role("button", name="CAD 尺寸量测").press("Enter")
        expect(hud.get_by_text("B-Rep 有效")).to_be_visible()
        with page.expect_download() as step:
            baseline_exports.get_by_role("button", name=re.compile(r"^STEP")).press("Enter")
        assert step.value.path().read_bytes().startswith(b"ISO-10303-21")

        address = parse_qs(urlsplit(page.url).query)
        assert address["project"] == [revision_id] and address["version"] == [original_id]
        reopened = studio_page(browser)
        reopened.goto(page.url, wait_until="domcontentloaded")
        expect(reopened.get_by_text("当前 Ø12 mm · Z 轴")).to_be_visible()
        reopened.get_by_role("button", name=re.compile(r"打开版本 .*Ø14 mm")).press("Enter")
        expect(reopened.get_by_text("当前 Ø14 mm · Z 轴")).to_be_visible()


def project_url(project_id):
    parts = urlsplit(studio_url)
    query = parse_qs(parts.query)
    query["project"] = [project_id]
    return urlunsplit(parts._replace(query=urlencode(query, doseq=True)))


def test_two_hole_markers_require_unique_selection(monkeypatch):
    artifact_root = os.getenv("TEXTTOCAD_STUDIO_ARTIFACT_ROOT")
    if not artifact_root:
        pytest.skip("a temporary Studio artifact directory is required for the two-hole fixtures")
    helpers = runpy.run_path(str(Path(__file__).resolve().parents[2] / "backend" / "test_studio_hole_regions.py"))
    original = helpers["seed_region_fixture"](monkeypatch, artifact_root)
    ambiguous = helpers["seed_region_fixture"](monkeypatch, artifact_root, "coincident")

    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver, driver.chromium.launch(
        executable_path=os.getenv("TEXTTOCAD_CHROMIUM") or shutil.which("chromium"),
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-gpu-compositing"],
    ) as browser:
        page = studio_page(browser)
        expect = playwright.expect
        expect.set_options(timeout=15000)
        page.goto(project_url(original["model_id"]), wait_until="domcontentloaded")
        panel = page.get_by_role("region", name="轴向通孔")
        select = panel.get_by_label("切削节点")
        expect(select).to_be_enabled()

        left = page.get_by_role("button", name="孔口 hole_left · Ø12 mm", exact=True)
        right = page.get_by_role("button", name="孔口 hole_right · Ø12 mm", exact=True)
        requests = []
        page.on("request", lambda request: requests.append(request.url) if request.url.endswith("/v1/ir/compile") else None)

        page.get_by_role("button", name="FRONT", exact=True).press("Enter")
        expect(left).to_have_attribute("data-ambiguous", "true")
        expect(right).to_have_attribute("data-ambiguous", "true")
        right.click(force=True)
        expect(panel.get_by_text("视口标记重叠。请旋转视角，或从切削节点列表改选。")).to_be_visible()
        expect(select).to_have_value("")
        expect(panel.get_by_label("新直径（mm）")).to_have_count(0)
        assert not requests

        page.get_by_role("button", name="TOP", exact=True).press("Enter")
        expect(left).to_have_attribute("data-ambiguous", "false")
        left.click(force=True)
        expect(left).to_have_attribute("aria-pressed", "true")
        expect(right).to_have_attribute("aria-pressed", "false")
        expect(select).to_have_value("hole_left")
        diameter = panel.get_by_label("新直径（mm）")
        original_url = page.url
        diameter.fill("38")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as rejected:
            panel.get_by_role("button", name="编译并应用").press("Enter")
        assert rejected.value.status == 422
        expect(panel.get_by_role("alert")).to_contain_text("原版本仍为当前版本")
        expect(left).to_have_attribute("aria-pressed", "true")
        assert page.url == original_url

        diameter.fill("14")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as compiled:
            panel.get_by_role("button", name="编译并应用").press("Enter")
        assert compiled.value.ok, compiled.value.text()
        after_left = compiled.value.json()
        assert after_left["metrics"]["feature_metrics"]["hole_diameters_mm"] == [12, 14]
        assert helpers["target_geometry"](after_left) == {"hole_left": (14, [0, -12, 12]), "hole_right": (12, [0, 12, 12])}
        expect(page.get_by_role("button", name="孔口 hole_left · Ø14 mm", exact=True)).to_have_attribute("aria-pressed", "false")
        expect(select).to_have_value("")

        page.reload(wait_until="domcontentloaded")
        expect(select).to_be_enabled()
        expect(select).to_have_value("")
        select.select_option("hole_right")
        expect(right).to_have_attribute("aria-pressed", "true")
        panel.get_by_label("新直径（mm）").fill("10")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as compiled:
            panel.get_by_role("button", name="编译并应用").press("Enter")
        assert compiled.value.ok, compiled.value.text()
        after_right = compiled.value.json()
        assert after_right["studio_revision"]["parent_id"] == after_left["model_id"]
        assert helpers["target_geometry"](after_right) == {"hole_left": (14, [0, -12, 12]), "hole_right": (10, [0, 12, 12])}
        expect(page.get_by_role("button", name="孔口 hole_right · Ø10 mm", exact=True)).to_have_attribute("aria-pressed", "false")

        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_role("button", name="孔口 hole_right · Ø10 mm", exact=True)).to_be_visible()
        expect(select).to_have_value("")
        restore = panel.get_by_role("button", name="恢复上一版")
        restore.press("Enter")
        expect(right).to_be_visible()
        expect(page.get_by_role("button", name="孔口 hole_left · Ø14 mm", exact=True)).to_be_visible()
        restore.press("Enter")
        expect(left).to_be_visible()
        expect(right).to_be_visible()
        expect(select).to_have_value("")
        location = parse_qs(urlsplit(page.url).query)
        assert location["project"] == [after_right["model_id"]] and location["version"] == [original["model_id"]]

        page.goto(project_url(ambiguous["model_id"]), wait_until="domcontentloaded")
        expect(panel.get_by_text("无法将切削节点与完整孔壁一一对应，请改选模型。")).to_be_visible()
        expect(panel.get_by_role("combobox")).to_have_count(0)
        expect(page.get_by_role("button", name=re.compile(r"^孔口 "))).to_have_count(0)
        assert len(requests) == 3


def test_three_hole_project_edits_reopens_and_restores_without_reusing_selection(monkeypatch):
    artifact_root = os.getenv("TEXTTOCAD_STUDIO_ARTIFACT_ROOT")
    if not artifact_root:
        pytest.skip("a temporary Studio artifact directory is required for the three-hole fixture")
    helpers = runpy.run_path(str(Path(__file__).resolve().parents[2] / "backend" / "test_studio_hole_regions.py"))
    original = helpers["seed_region_fixture"](monkeypatch, artifact_root, "three")
    original_id = original["model_id"]

    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver, driver.chromium.launch(
        executable_path=os.getenv("TEXTTOCAD_CHROMIUM") or shutil.which("chromium"),
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-gpu-compositing"],
    ) as browser:
        page = studio_page(browser)
        expect = playwright.expect
        expect.set_options(timeout=15000)
        page.goto(studio_url, wait_until="domcontentloaded")
        page.get_by_label("项目版本 ID").fill(original_id)
        page.get_by_role("button", name="打开项目", exact=True).press("Enter")
        panel = page.get_by_role("region", name="轴向通孔")
        select = panel.get_by_label("切削节点")
        diameter = panel.get_by_label("新直径（mm）")
        apply = panel.get_by_role("button", name="编译并应用")
        expect(select).to_be_enabled()
        expect(select.get_by_role("option")).to_have_count(4)

        def marker(cutter, size):
            return page.get_by_role("button", name=f"孔口 {cutter} · Ø{size} mm", exact=True)

        page.get_by_role("button", name="TOP", exact=True).press("Enter")
        left, right, outer = (marker(cutter, 12) for cutter in ("hole_left", "hole_right", "hole_outer"))
        for opening in (left, right, outer):
            expect(opening).to_have_attribute("data-ambiguous", "false")
        left.click(force=True)
        expect(left).to_have_attribute("aria-pressed", "true")
        expect(right).to_have_attribute("aria-pressed", "false")
        expect(outer).to_have_attribute("aria-pressed", "false")
        expect(panel.get_by_text(f"版本 {original_id[:8].upper()} · hole_left")).to_be_visible()

        before_files = {path.name for path in Path(artifact_root).iterdir()}
        diameter.fill("32")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as rejected:
            apply.press("Enter")
        assert rejected.value.status == 422
        expect(panel.get_by_role("alert")).to_contain_text("孔口 hole_left 与 hole_outer 相交或相切")
        expect(left).to_have_attribute("aria-pressed", "true")
        assert parse_qs(urlsplit(page.url).query)["project"] == [original_id]
        assert {path.name for path in Path(artifact_root).iterdir()} == before_files

        diameter.fill("14")
        expect(panel.get_by_text("Ø12 mm → Ø14 mm")).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as compiled:
            apply.press("Enter")
        assert compiled.value.ok, compiled.value.text()
        first = compiled.value.json()
        assert first["metrics"]["bbox_mm"] == {"x": 64, "y": 64, "z": 12}
        assert helpers["target_geometry"](first) == {
            "hole_left": (14, [0, -12, 12]), "hole_right": (12, [0, 12, 12]), "hole_outer": (12, [18, 0, 12]),
        }
        expect(marker("hole_left", 14)).to_be_visible()
        expect(select).to_have_value("")

        page.reload(wait_until="domcontentloaded")
        expect(marker("hole_left", 14)).to_be_visible()
        expect(select).to_have_value("")
        expect(diameter).to_have_count(0)
        select.select_option("hole_outer")
        expect(outer).to_have_attribute("aria-pressed", "true")
        expect(panel.get_by_text(f"版本 {first['model_id'][:8].upper()} · hole_outer")).to_be_visible()
        diameter.fill("10")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as compiled:
            apply.press("Enter")
        assert compiled.value.ok, compiled.value.text()
        second = compiled.value.json()
        assert second["studio_revision"]["parent_id"] == first["model_id"]
        assert second["studio_revision"]["cutter_id"] == "hole_outer"
        assert second["metrics"]["bbox_mm"] == first["metrics"]["bbox_mm"]
        assert helpers["target_geometry"](second) == {
            **helpers["target_geometry"](first), "hole_outer": (10, [18, 0, 12]),
        }

        expect(marker("hole_outer", 10)).to_be_visible()
        select.select_option("hole_right")
        diameter.fill("13")
        restore = panel.get_by_role("button", name="恢复上一版")
        restore.press("Enter")
        expect(outer).to_be_visible()
        expect(select).to_have_value("")
        expect(diameter).to_have_count(0)
        expect(right).to_have_attribute("aria-pressed", "false")
        restore.press("Enter")
        expect(left).to_be_visible()
        expect(select).to_have_value("")
        location = parse_qs(urlsplit(page.url).query)
        assert location["project"] == [second["model_id"]] and location["version"] == [original_id]
        page.reload(wait_until="domcontentloaded")
        for opening in (left, right, outer):
            expect(opening).to_have_attribute("aria-pressed", "false")
        expect(diameter).to_have_count(0)


def test_generate_and_resize_polar_flange():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver, driver.chromium.launch(
        executable_path=os.getenv("TEXTTOCAD_CHROMIUM") or shutil.which("chromium"),
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-gpu-compositing"],
    ) as browser:
        page = studio_page(browser)
        expect = playwright.expect
        expect.set_options(timeout=45000)
        page.goto(studio_url, wait_until="domcontentloaded")
        page.locator("textarea").fill(
            "生成一个直径 70 mm、厚 10 mm 的圆法兰，在直径 48 mm 的分度圆上均布 4 个 Ø8 mm 的 Z 向圆通孔，"
            "其中一个孔心在 +X 方向。"
        )
        with page.expect_response(lambda response: response.url.endswith("/v1/jobs") and response.request.method == "POST") as queued:
            page.get_by_role("button", name="生成三维模型").press("Enter")

        panel = page.get_by_role("region", name="轴向通孔")
        select = panel.get_by_label("切削节点")
        expect(select).to_be_enabled()
        expect(select.get_by_role("option")).to_have_count(5)
        job_response = page.request.get(f"{queued.value.url}/{queued.value.json()['job_id']}")
        original = job_response.json()["result"]
        original_id = original["model_id"]
        assert original["llm_used"] is (os.getenv("TEXTTOCAD_EXPECT_LLM") == "1")
        base_ir = original["design_ir"]
        pattern = next(node for node in base_ir["nodes"] if node["operation"] == "polar_pattern")
        assert "instance_diameters" not in pattern["parameters"]
        targets = original["analysis"]["studio_holes"]["targets"]
        chosen = next(target for target in targets if target["mouth_mm"] == [24, 0, 10])

        page.get_by_role("button", name="TOP", exact=True).press("Enter")
        marker = page.get_by_role("button", name=f"孔口 {chosen['cutter_id']} · Ø8 mm", exact=True)
        expect(marker).to_have_attribute("data-ambiguous", "false")
        marker.click(force=True)
        expect(marker).to_have_attribute("aria-pressed", "true")
        expect(panel.get_by_text("只改此孔", exact=False)).to_be_visible()
        diameter = panel.get_by_label("新直径（mm）")
        apply = panel.get_by_role("button", name="编译并应用")
        directory = os.getenv("TEXTTOCAD_STUDIO_ARTIFACT_ROOT")
        original_files = set(Path(directory).iterdir()) if directory else None

        diameter.fill("64")
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as rejected:
            apply.press("Enter")
        assert rejected.value.status == 422
        expect(panel.get_by_role("alert")).to_contain_text("相交或相切")
        assert parse_qs(urlsplit(page.url).query)["project"] == [original_id]
        if directory:
            assert set(Path(directory).iterdir()) == original_files

        diameter.fill("10")
        expect(panel.get_by_text("Ø8 mm → Ø10 mm")).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith("/v1/ir/compile")) as compiled:
            apply.press("Enter")
        assert compiled.value.ok, compiled.value.text()
        revision = compiled.value.json()
        assert revision["studio_revision"]["parent_id"] == original_id
        assert revision["studio_revision"]["cutter_id"] == chosen["cutter_id"]
        expected_ir = deepcopy(base_ir)
        edited_pattern = next(node for node in expected_ir["nodes"] if node["id"] == pattern["id"])
        edited_pattern["parameters"]["instance_diameters"] = {str(chosen["instance_index"]): 10}
        assert revision["design_ir"] == expected_ir

        before = original["analysis"]["output_metrics"][0]["metrics"]
        after = revision["metrics"]
        assert before["bbox_mm"] == after["bbox_mm"] == {"x": 70, "y": 70, "z": 10}
        assert before["solid_count"] == after["solid_count"] == 1
        assert before["volume_mm3"] == pytest.approx(36473.890708, abs=1e-6)
        assert before["volume_mm3"] - after["volume_mm3"] == pytest.approx(90 * math.pi, abs=1e-6)
        assert {
            tuple(round(value, 5) for value in face["axis_location"][:2]): face["diameter_mm"]
            for face in after["feature_metrics"]["hole_faces"]
        } == {(24, 0): 10, (0, 24): 8, (-24, 0): 8, (0, -24): 8}

        edited_marker = page.get_by_role("button", name=f"孔口 {chosen['cutter_id']} · Ø10 mm", exact=True)
        expect(edited_marker).to_be_visible()
        expect(select).to_have_value("")
        page.reload(wait_until="domcontentloaded")
        expect(edited_marker).to_be_visible()
        expect(select).to_have_value("")
        expect(diameter).to_have_count(0)
        panel.get_by_role("button", name="恢复上一版").press("Enter")
        expect(marker).to_be_visible()
        expect(marker).to_have_attribute("aria-pressed", "false")
        assert parse_qs(urlsplit(page.url).query)["version"] == [original_id]
        page.reload(wait_until="domcontentloaded")
        expect(marker).to_be_visible()
        expect(select).to_have_value("")
