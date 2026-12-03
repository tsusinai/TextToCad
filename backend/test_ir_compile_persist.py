"""Tests for the persist option of POST /v1/ir/compile (parametric re-compile)."""
from copy import deepcopy
from math import pi
from pathlib import Path
import shutil
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app

requires_kernel = pytest.mark.skipif(app.cq is None, reason="CadQuery required for compile persist")


def _flange_ir() -> dict:
    return {
        "schema_version": "0.2",
        "document": {"id": "flange", "intent": "flange with four mounting holes", "units": "mm"},
        "units": "mm", "process": "fdm", "parameters": {}, "datums": [{"id": "xy", "type": "plane"}],
        "nodes": [
            {"id": "body", "kind": "primitive", "operation": "cylinder",
             "parameters": {"radius": 30, "height": 10}, "frame": "xy"},
            {"id": "h1", "kind": "primitive", "operation": "cylinder",
             "parameters": {"radius": 4, "height": 14, "position": [16, 0, -2]}},
            {"id": "h2", "kind": "primitive", "operation": "cylinder",
             "parameters": {"radius": 4, "height": 14, "position": [-16, 0, -2]}},
            {"id": "drilled", "kind": "feature", "operation": "cut",
             "inputs": ["body", "h1", "h2"], "parameters": {}},
        ],
        "constraints": [],
        "outputs": [{"id": "main", "node": "drilled"}],
    }


@requires_kernel
def test_compile_persist_writes_glb_and_manifest():
    request = app.IRCompileRequest(ir=_flange_ir(), persist=True)
    response = app.compile_ir_endpoint(request)
    model_id = response["model_id"]
    assert model_id and len(model_id) == 32
    assert response["artifacts"]["glb"].startswith(f"/v1/models/{model_id}/download?format=glb")

    target_dir = app.ARTIFACT_ROOT / model_id
    try:
        glb_path = target_dir / "model.glb"
        assert glb_path.exists() and glb_path.stat().st_size > 0
        assert glb_path.read_bytes()[:4] == b"glTF"
        assert (target_dir / "model.stl").exists(), "persist must export STL for true-projection drawings"
        manifest_path = target_dir / "manifest.json"
        assert manifest_path.exists()
        # The persisted manifest must keep /v1/models/{id}/measure working.
        measured = app.measure_model(model_id)
        assert measured["solid_count"] == 1
        assert measured["dimensions"]["width"] == pytest.approx(60.0, abs=0.05)
        # The drawing endpoint must produce true projections from the STL.
        drawing = app.get_model_drawing(model_id)
        assert b"data:image/png;base64" in drawing.body
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)


@requires_kernel
def test_compile_without_persist_leaves_no_artifacts():
    response = app.compile_ir_endpoint(app.IRCompileRequest(ir=_flange_ir()))
    assert response["model_id"] is None
    assert response["artifacts"] is None
    assert response["valid"] is True


@requires_kernel
def test_compile_persist_glb_is_downloadable():
    from fastapi.testclient import TestClient

    request = app.IRCompileRequest(ir=_flange_ir(), persist=True)
    response = app.compile_ir_endpoint(request)
    model_id = response["model_id"]
    target_dir = app.ARTIFACT_ROOT / model_id
    client = TestClient(app.app)
    try:
        download = client.get(f"/v1/models/{model_id}/download?format=glb")
        assert download.status_code == 200
        assert download.content[:4] == b"glTF"
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)


@requires_kernel
def test_axial_through_hole_edit_preserves_envelope(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(app, "ARTIFACT_ROOT", tmp_path)
    ir = {
        "schema_version": "0.2", "units": "mm",
        "parameters": {"hole_radius": {"value": 6, "unit": "mm", "role": "dimension"}},
        "nodes": [
            {"id": "body", "kind": "primitive", "operation": "cylinder",
             "parameters": {"radius": 16, "height": 35}},
            {"id": "bore", "kind": "primitive", "operation": "cylinder",
             "parameters": {"radius": "hole_radius", "height": 39, "position": [0, 0, -2]}},
            {"id": "drilled", "kind": "feature", "operation": "cut", "inputs": ["body", "bore"]},
        ],
        "outputs": [{"id": "main", "node": "drilled"}],
    }
    revised_ir = deepcopy(ir)
    revised_ir["parameters"]["hole_radius"]["value"] = 7
    client = TestClient(app.app)
    versions = []
    # Retrying the same IR hits the node cache after GLB/STL tessellation.
    for design, diameter in [(ir, 12), (revised_ir, 14), (revised_ir, 14)]:
        response = client.post("/v1/ir/compile", json={"ir": design, "persist": True})
        assert response.status_code == 200, response.text
        compiled = response.json()
        assert compiled["valid"] and compiled["output_quality"]["valid"]
        metrics = compiled["metrics"]
        assert metrics["valid_brep"] and metrics["solid_count"] == 1
        assert metrics["bbox_mm"] == pytest.approx({"x": 32, "y": 32, "z": 35})
        hole, = metrics["feature_metrics"]["hole_faces"]
        assert hole["diameter_mm"] == pytest.approx(diameter)
        assert [abs(value) for value in hole["axis"]] == pytest.approx([0, 0, 1])
        assert hole["extent_mm"] == pytest.approx(35)
        assert hole["area_mm2"] == pytest.approx(pi * diameter * 35)
        formats = compiled["artifacts"]
        assert set(formats) == {"glb", "stl"}
        assert client.get(formats["glb"]).content[:4] == b"glTF"
        stl = client.get(formats["stl"])
        assert stl.is_success and len(stl.content) > 84
        model_url = f"/v1/models/{compiled['model_id']}"
        assert client.get(f"{model_url}/download?format=step").status_code == 404
        assert client.get(f"{model_url}/measure").json()["volume_mm3"] == metrics["volume_mm3"]
        versions.append((model_url, metrics["volume_mm3"]))

    (original_url, original_volume), (revised_url, revised_volume), (retry_url, retry_volume) = versions
    assert len({original_url, revised_url, retry_url}) == 3
    assert revised_volume == retry_volume
    assert original_volume - revised_volume == pytest.approx(pi * (7**2 - 6**2) * 35, abs=1e-6)
    assert client.get(f"{original_url}/measure").json()["volume_mm3"] == original_volume
