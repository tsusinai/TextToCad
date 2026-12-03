"""Studio regression for editable axial bolt circles from model generation."""

from copy import deepcopy
import math

from fastapi.testclient import TestClient
import pytest

import app
from test_golden_prompts import _flange_ir


PROMPT = (
    "生成一个直径 70 mm、厚 10 mm 的圆法兰，在直径 48 mm 的分度圆上均布 4 个 Ø8 mm 的 Z 向圆通孔，"
    "其中一个孔心在 +X 方向。"
)
POSITIONS = ((24, 0), (0, 24), (-24, 0), (0, -24))
requires_kernel = pytest.mark.skipif(app.cq is None, reason="CadQuery is required for flange geometry")


def _translated_pattern_draft(prompt):
    """Simulate the graph shape observed from the provider at the baseline."""
    ir = _flange_ir()
    body, seed = ir["nodes"][:2]
    seed["parameters"].pop("position")
    ir["document"]["intent"] = prompt
    ir["nodes"] = [
        body, seed,
        {"id": "placed", "kind": "feature", "operation": "translate", "inputs": [seed["id"]],
         "parameters": {"translation": [24, 0, -4]}},
        {"id": "polar_holes", "kind": "feature", "operation": "polar_pattern", "inputs": ["placed"],
         "parameters": {"axis": [0, 0, 1], "count": 4, "angle": 360}},
        {"id": "drilled", "kind": "feature", "operation": "cut", "inputs": [body["id"], "polar_holes"]},
    ]
    ir["outputs"][0]["node"] = "drilled"
    return ir


def _measured_holes(metrics):
    return {
        (round(face["axis_location"][0], 5), round(face["axis_location"][1], 5)): face["diameter_mm"]
        for face in metrics["feature_metrics"]["hole_faces"]
    }


def _outer_cylinder(metrics):
    return [face for face in metrics["feature_metrics"]["cylindrical_faces"] if not face["likely_internal"]]


@requires_kernel
@pytest.mark.parametrize("simulate_provider", [False, True], ids=["offline-prompt", "simulated-provider-graph"])
def test_polar_flange_resize_changes_one_instance(monkeypatch, tmp_path, simulate_provider):
    monkeypatch.setattr(app, "ARTIFACT_ROOT", tmp_path)
    monkeypatch.setattr(app, "LLM_API_KEY", None)
    if simulate_provider:
        monkeypatch.setattr(app, "_llm_ir_json", lambda prompt, *_: _translated_pattern_draft(prompt))
    client = TestClient(app.app)
    generated = client.post("/v1/models", json={"prompt": PROMPT})
    assert generated.is_success, generated.text
    original = generated.json()
    original_id = original["model_id"]
    assert original["llm_used"] is simulate_provider
    before = original["analysis"]["output_metrics"][0]["metrics"]
    golden = app.shape_metrics(app.execute_ir(app.validate_ir(_flange_ir()))["shape"])
    assert _measured_holes(before) == _measured_holes(golden) == dict.fromkeys(POSITIONS, 8)
    assert before["bbox_mm"] == golden["bbox_mm"] == {"x": 70, "y": 70, "z": 10}
    assert before["volume_mm3"] == pytest.approx(golden["volume_mm3"], abs=1e-6)
    assert before["solid_count"] == 1
    targets = original["analysis"]["studio_holes"]["targets"]
    assert [target["instance_index"] for target in targets] == [0, 1, 2, 3]
    assert targets[0]["mouth_mm"] == [24, 0, 10]

    base_ir = original["design_ir"]
    pattern_index = next(index for index, node in enumerate(base_ir["nodes"]) if node["operation"] == "polar_pattern")

    def compile_overrides(diameters, parent=original_id, cutter="instance_1", ir=base_ir):
        candidate = deepcopy(ir)
        candidate["nodes"][pattern_index]["parameters"]["instance_diameters"] = diameters
        response = client.post("/v1/ir/compile", json={
            "ir": candidate, "persist": True, "through_hole": {"parent_id": parent, "cutter_id": cutter},
        })
        return response, candidate

    for diameters, reason in [
        ({"0": 64}, "相交或相切"),
        ({"0": 24}, "孔"),
        ({"0": 10, "1": 9}, "only the selected cutter"),
        ({"4": 10}, "instance_diameters"),
    ]:
        rejected, _ = compile_overrides(diameters)
        assert rejected.status_code == 422, rejected.text
        assert reason in rejected.text
        assert {item.name for item in tmp_path.iterdir()} == {original_id}

    response, candidate = compile_overrides({"0": 10})
    assert response.is_success, response.text
    edit = response.json()
    assert edit["design_ir"] == candidate
    assert edit["studio_revision"]["field_path"] == f"nodes[{pattern_index}].parameters.instance_diameters[0]"
    after = edit["metrics"]
    assert _measured_holes(after) == {**_measured_holes(before), (24, 0): 10}
    assert after["solid_count"] == before["solid_count"]
    assert after["bbox_mm"] == before["bbox_mm"]
    assert _outer_cylinder(after) == _outer_cylinder(before)
    assert before["volume_mm3"] - after["volume_mm3"] == pytest.approx(90 * math.pi, abs=1e-6)

    second, second_ir = compile_overrides({"0": 10, "2": 6}, edit["model_id"], "instance_3", candidate)
    assert second.is_success, second.text
    assert _measured_holes(second.json()["metrics"]) == {**_measured_holes(after), (-24, 0): 6}
    for model_id, expected in ((original_id, base_ir), (edit["model_id"], candidate), (second.json()["model_id"], second_ir)):
        opened = client.get(f"/v1/models/{model_id}/manifest?reopen=true")
        assert opened.is_success, opened.text
        assert opened.json()["design_ir"] == expected
        assert len(opened.json()["studio_holes"]["targets"]) == 4


@requires_kernel
@pytest.mark.parametrize(("change", "status"), [("Ø24 mm", 422), ("Ø8", 503)])
def test_offline_flange_does_not_guess_incomplete_or_intersecting_input(monkeypatch, tmp_path, change, status):
    monkeypatch.setattr(app, "ARTIFACT_ROOT", tmp_path)
    monkeypatch.setattr(app, "LLM_API_KEY", None)
    response = TestClient(app.app).post("/v1/models", json={"prompt": PROMPT.replace("Ø8 mm", change)})
    assert response.status_code == status
    assert not list(tmp_path.iterdir())
