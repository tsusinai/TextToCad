"""Playwright regression against Vite and a live backend with the deterministic planner.

Run with pytest and playwright installed. Set TEXTTOCAD_STUDIO_URL to the Studio
URL including its ?backend= URL. TEXTTOCAD_CHROMIUM can select a local Chromium.
"""

from copy import deepcopy
import os
import re
import shutil
from urllib.parse import parse_qs, urlsplit

import pytest

studio_url = os.getenv("TEXTTOCAD_STUDIO_URL")
pytestmark = pytest.mark.skipif(not studio_url, reason="TEXTTOCAD_STUDIO_URL must point to a running Studio")


def studio_page(browser):
    page = browser.new_page(reduced_motion="reduce", locale="zh-CN", viewport={"width": 1024, "height": 768})
    page.route("https://fonts.googleapis.com/**", lambda route: route.abort())
    page.add_init_script("window.requestAnimationFrame = () => 0; window.cancelAnimationFrame = () => {};")
    return page


def test_apply_reopen_and_restore_axial_through_hole():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver, driver.chromium.launch(
        executable_path=os.getenv("TEXTTOCAD_CHROMIUM") or shutil.which("chromium"),
        # Exercise the real GLB loader without relying on a GPU to rasterize the viewport.
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-gl-drawing-for-tests", "--disable-gpu-compositing"],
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

        panel.get_by_label("切削节点").select_option("hole_cylinder")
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
