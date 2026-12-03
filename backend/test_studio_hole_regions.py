"""Real OCCT fixtures for Studio's independent axial hole regions."""

from copy import deepcopy
import math
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app


pytestmark = pytest.mark.skipif(app.cq is None, reason="CadQuery is required for hole geometry")


def seed_region_fixture(monkeypatch, artifact_root, layout="separate"):
    """Create a genuine generated manifest without relying on an LLM planner."""
    right_parameters = {"diameter": 12, "height": 16, "position": [0, 12, -2]}
    if layout == "coincident":
        right_parameters["position"] = [0, -12, -2]
    if layout == "shared":
        right_parameters = {"radius": "left_radius", "height": 16, "position": [0, 12, -2]}
    extra_holes = []
    if layout == "three":
        extra_holes = [("hole_outer", 18, 0, 12)]
    if layout == "eight":
        centers = [(x, y) for x in (-18, 18) for y in (-14, 0, 14)]
        extra_holes = [(f"hole_extra_{index}", x, y, 8) for index, (x, y) in enumerate(centers)]

    def plan(prompt, process, units, parameters):
        return {
            "schema_version": "0.2", "units": "mm", "process": process,
            "document": {"id": f"hole-fixture-{layout}", "intent": prompt, "units": "mm"},
            "parameters": {"left_radius": {"value": 6, "unit": "mm", "role": "dimension"}},
            "nodes": [
                {"id": "body", "kind": "primitive", "operation": "cylinder", "frame": "xy",
                 "parameters": {"radius": 32, "height": 12}},
                {"id": "hole_left", "kind": "primitive", "operation": "cylinder", "frame": "xy",
                 "parameters": {"radius": "left_radius", "height": 16, "position": [0, -12, -2]}},
                {"id": "hole_right", "kind": "primitive", "operation": "cylinder", "frame": "xy",
                 "parameters": right_parameters},
                *[
                    {"id": hole_id, "kind": "primitive", "operation": "cylinder", "frame": "xy",
                     "parameters": {"diameter": diameter, "height": 16, "position": [x, y, -2]}}
                    for hole_id, x, y, diameter in extra_holes
                ],
                {"id": "drilled", "kind": "feature", "operation": "cut",
                 "inputs": ["body", "hole_left", "hole_right", *(hole[0] for hole in extra_holes)]},
            ],
            "outputs": [{"id": "main", "node": "drilled"}],
        }

    monkeypatch.setattr(app, "ARTIFACT_ROOT", Path(artifact_root))
    monkeypatch.setattr(app, "LLM_API_KEY", None)
    monkeypatch.setattr(app, "_deterministic_ir_plan", plan)
    generated = TestClient(app.app).post("/v1/models", json={"prompt": f"Cylinder region fixture {layout}"})
    assert generated.is_success, generated.text
    return generated.json()


def target_geometry(result):
    return {target["cutter_id"]: (target["diameter_mm"], target["mouth_mm"])
            for target in result["studio_holes"]["targets"]}


def test_each_region_edits_only_its_own_hole(monkeypatch, tmp_path):
    original = seed_region_fixture(monkeypatch, tmp_path)
    assert target_geometry(original["analysis"]) == {"hole_left": (12, [0, -12, 12]), "hole_right": (12, [0, 12, 12])}
    client = TestClient(app.app)
    left_ir = deepcopy(original["design_ir"])
    left_ir["parameters"]["left_radius"]["value"] = 7
    left_edit = {"ir": left_ir, "persist": True, "through_hole": {"parent_id": original["model_id"], "cutter_id": "hole_left"}}

    two_fields = deepcopy(left_edit)
    two_fields["ir"]["nodes"][2]["parameters"]["diameter"] = 10
    assert "only the selected cutter" in client.post("/v1/ir/compile", json=two_fields).json()["detail"]
    stale_target = {**left_edit, "through_hole": {"parent_id": original["model_id"], "cutter_id": "other"}}
    assert client.post("/v1/ir/compile", json=stale_target).status_code == 422
    merged = deepcopy(left_edit)
    merged["ir"]["parameters"]["left_radius"]["value"] = 19
    assert client.post("/v1/ir/compile", json=merged).status_code == 422
    assert {path.name for path in tmp_path.iterdir()} == {original["model_id"]}

    response = client.post("/v1/ir/compile", json=left_edit)
    assert response.is_success, response.text
    left = response.json()
    assert left["design_ir"] == left_ir
    assert left["metrics"]["bbox_mm"] == {"x": 64, "y": 64, "z": 12}
    measured = left["metrics"]["feature_metrics"]
    assert {(tuple(face["axis_location"][:2]), face["diameter_mm"], tuple(face["z_bounds_mm"])) for face in measured["hole_faces"]} == {
        ((0, -12), 14, (0, 12)), ((0, 12), 12, (0, 12)),
    }
    assert target_geometry(left) == {"hole_left": (14, [0, -12, 12]), "hole_right": (12, [0, 12, 12])}

    right_ir = deepcopy(left["design_ir"])
    right_ir["nodes"][2]["parameters"]["diameter"] = 10
    response = client.post("/v1/ir/compile", json={
        "ir": right_ir, "persist": True, "through_hole": {"parent_id": left["model_id"], "cutter_id": "hole_right"},
    })
    assert response.is_success, response.text
    right = response.json()
    assert right["design_ir"] == right_ir
    assert right["metrics"]["bbox_mm"] == left["metrics"]["bbox_mm"]
    assert right["metrics"]["feature_metrics"]["hole_diameters_mm"] == [10, 14]
    assert target_geometry(right) == {"hole_left": (14, [0, -12, 12]), "hole_right": (10, [0, 12, 12])}
    assert right["studio_revision"]["field_path"] == "nodes[2].parameters.diameter"
    saved = client.get(f"/v1/models/{right['model_id']}/manifest?reopen=true").json()
    assert saved["studio_revision"]["cutter_id"] == "hole_right"
    assert target_geometry(saved) == target_geometry(right)


@pytest.mark.parametrize(("layout", "count"), [("three", 3), ("eight", 8)])
def test_edits_one_hole_and_reopens_all_regions(monkeypatch, tmp_path, layout, count):
    original = seed_region_fixture(monkeypatch, tmp_path, layout)
    original_regions = target_geometry(original["analysis"])
    assert len(original_regions) == count
    edited = deepcopy(original["design_ir"])
    edited["parameters"]["left_radius"]["value"] = 7

    client = TestClient(app.app)
    response = client.post("/v1/ir/compile", json={
        "ir": edited, "persist": True,
        "through_hole": {"parent_id": original["model_id"], "cutter_id": "hole_left"},
    })
    assert response.is_success, response.text
    revision = response.json()
    assert revision["design_ir"] == edited
    assert revision["studio_revision"]["parent_id"] == original["model_id"]
    expected = {**original_regions, "hole_left": (14, [0, -12, 12])}
    assert target_geometry(revision) == expected

    original_metrics = original["analysis"]["output_metrics"][0]["metrics"]
    original_features = original_metrics["feature_metrics"]
    measured = revision["metrics"]["feature_metrics"]
    assert measured["bounds_mm"] == pytest.approx(original_features["bounds_mm"], abs=1e-5)
    assert [face for face in measured["cylindrical_faces"] if not face["likely_internal"]] == [
        face for face in original_features["cylindrical_faces"] if not face["likely_internal"]
    ]
    assert revision["metrics"]["volume_mm3"] == pytest.approx(original_metrics["volume_mm3"] - 12 * math.pi * (7**2 - 6**2))
    assert {(tuple(face["axis_location"][:2]), face["diameter_mm"], tuple(face["z_bounds_mm"]))
            for face in measured["hole_faces"]} == {
        (tuple(mouth[:2]), diameter, (0, 12)) for diameter, mouth in expected.values()
    }

    for model_id, regions in [(original["model_id"], original_regions), (revision["model_id"], expected)]:
        reopened = client.get(f"/v1/models/{model_id}/manifest?reopen=true")
        assert reopened.is_success, reopened.text
        assert target_geometry(reopened.json()) == regions


@pytest.mark.parametrize("diameter", [32, 2 * (math.hypot(18, 12) - 6)], ids=["intersecting", "tangent"])
def test_resize_to_third_hole_is_rejected_before_compilation(monkeypatch, tmp_path, diameter):
    original = seed_region_fixture(monkeypatch, tmp_path, "three")
    edited = deepcopy(original["design_ir"])
    edited["parameters"]["left_radius"]["value"] = diameter / 2

    def unexpected_compile(*args, **kwargs):
        pytest.fail("Intersecting or tangent holes must be rejected before compilation")

    monkeypatch.setattr(app, "execute_ir", unexpected_compile)
    response = TestClient(app.app).post("/v1/ir/compile", json={
        "ir": edited, "persist": True,
        "through_hole": {"parent_id": original["model_id"], "cutter_id": "hole_left"},
    })
    assert response.status_code == 422
    assert "孔口 hole_left 与 hole_outer 相交或相切" in response.json()["detail"]
    assert {path.name for path in tmp_path.iterdir()} == {original["model_id"]}


def test_resize_through_outer_wall_is_rejected(monkeypatch, tmp_path):
    original = seed_region_fixture(monkeypatch, tmp_path, "three")
    edited = deepcopy(original["design_ir"])
    outer = next(node for node in edited["nodes"] if node["id"] == "hole_outer")
    # Ø30 clears both other holes but crosses the body's radius of 32 mm.
    outer["parameters"]["diameter"] = 30
    response = TestClient(app.app).post("/v1/ir/compile", json={
        "ir": edited, "persist": True,
        "through_hole": {"parent_id": original["model_id"], "cutter_id": "hole_outer"},
    })
    assert response.status_code == 422
    assert "孔壁" in response.json()["detail"] or "无法唯一确认孔口" in response.json()["detail"]
    assert {path.name for path in tmp_path.iterdir()} == {original["model_id"]}


@pytest.mark.parametrize("layout", ["coincident", "shared"])
def test_through_hole_edit_rejects_ambiguous_or_shared_regions(monkeypatch, tmp_path, layout):
    original = seed_region_fixture(monkeypatch, tmp_path, layout)
    assert original["analysis"]["studio_holes"]["targets"] == []
    assert original["analysis"]["studio_holes"]["reason"]
    edited = deepcopy(original["design_ir"])
    edited["parameters"]["left_radius"]["value"] = 7
    result = TestClient(app.app).post("/v1/ir/compile", json={
        "ir": edited, "persist": True,
        "through_hole": {"parent_id": original["model_id"], "cutter_id": "hole_left"},
    })
    assert result.status_code == 422
    assert {path.name for path in tmp_path.iterdir()} == {original["model_id"]}
