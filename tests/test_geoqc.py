"""GeoQC audit + repair safety on synthetic UTM polygons (no network, no QGIS window).

Run with QGIS's Python, e.g. on Windows:
    "C:\\Program Files\\QGIS 3.44.15\\bin\\python-qgis-ltr.bat" tests\\test_geoqc.py
The plugin must be importable as `q_copilot_mcp`: set QCM_PLUGIN_PARENT to the folder that contains it
(default: the QGIS_PLUGINPATH dev folder next to this repository).
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("QCM_PLUGIN_PARENT")
                or os.path.join(os.path.dirname(os.path.dirname(_here)), "qgis_dev_plugins"))
from qgis.core import QgsApplication, QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer

app = QgsApplication([], True)
app.setOrganizationName("QCopilotMCPTest"); app.setApplicationName("test_geoqc")
app.initQgis()
proj = QgsProject.instance()

from q_copilot_mcp.core.settings import SettingsStore
from q_copilot_mcp.tools import build_default_registry

reg = build_default_registry(SettingsStore())
X0, Y0, S = 700000.0, 9300000.0, 1000.0  # UTM 48S, 1 km squares


def sq(i, j, dx=0.0):
    x, y = X0 + i * S, Y0 + j * S
    return f"POLYGON(({x} {y},{x + S + dx} {y},{x + S + dx} {y + S},{x} {y + S},{x} {y}))"


def layer(name, wkts):
    lyr = QgsVectorLayer("Polygon?crs=EPSG:32748&field=name:string", name, "memory")
    feats = []
    for k, w in enumerate(wkts):
        f = QgsFeature(lyr.fields()); f.setGeometry(QgsGeometry.fromWkt(w)); f["name"] = f"R{k}"; feats.append(f)
    lyr.dataProvider().addFeatures(feats)
    proj.addMapLayer(lyr)
    return lyr


def codes(audit):
    out = {}
    for it in audit.get("issues") or []:
        out[it["code"]] = out.get(it["code"], 0) + 1
    return out


def area_sum(name):
    lyr = proj.mapLayersByName(name)[0]
    return sum(f.geometry().area() for f in lyr.getFeatures())


ring = [sq(i, j) for i in range(3) for j in range(3) if (i, j) != (1, 1)]  # 3x3 grid, centre missing

# 1. a 1 km² enclosed gap: FAIL, and the advice says it may be an unloaded region
src = layer("ring", ring)
a = reg.execute("geoqc_audit_layer", {"layer": "ring", "preset": "batas-administrasi"})
print("ring audit:", a["verdict"], a["quality_score"], codes(a))
assert a["verdict"] == "FAIL" and codes(a).get("TOP-ENCLOSED_GAP") == 1, a
gap = [it for it in a["issues"] if it["code"] == "TOP-ENCLOSED_GAP"][0]
assert "tidak ikut dimuat" in gap["recommendation"], gap["recommendation"]

# 2. coverage repair forced to fill that gap: the fill moves a boundary far more than 5 m -> rolled back
before = area_sum("ring")
r = reg.execute("geoqc_repair_safely", {"layer": "ring", "mode": "coverage", "gap_area_threshold": 1e9, "output_name": "ring_fixed"})
print("ring repair:", r["status"], "flagged", r["flagged_for_human_review"], r["metrics"]["max_hausdorff_shift_m"])
assert r["flagged_for_human_review"] >= 1 and r["metrics"]["max_hausdorff_shift_m"] <= 5.0, r
assert abs(area_sum("ring_fixed") - before) < 1e-3, "gap must not be filled"
assert abs(area_sum("ring") - before) < 1e-6 and r["source_layer_untouched"], "source layer must stay unchanged"

# 3. a 0.5 m overlap is removed (within the limits), a 400 m overlap is rolled back for review
small = layer("small_ov", [sq(0, 0, dx=0.5), sq(1, 0)])
r = reg.execute("geoqc_repair_safely", {"layer": "small_ov", "mode": "coverage", "output_name": "small_fixed"})
print("small overlap repair:", r["repaired_features"], "repaired,", r["flagged_for_human_review"], "flagged")
assert r["repaired_features"] >= 1 and r["flagged_for_human_review"] == 0, r
a = reg.execute("geoqc_audit_layer", {"layer": "small_fixed", "preset": "batas-administrasi"})
assert "TOP-NO_OVERLAP" not in codes(a), codes(a)

big = layer("big_ov", [sq(0, 0, dx=400.0), sq(1, 0)])
r = reg.execute("geoqc_repair_safely", {"layer": "big_ov", "mode": "coverage", "output_name": "big_fixed"})
print("big overlap repair:", r["repaired_features"], "repaired,", r["flagged_for_human_review"], "flagged:",
      [it["reason"][:70] for it in r.get("review_items", [])])
assert r["flagged_for_human_review"] >= 1 and r["repaired_features"] == 0, r
assert r.get("review_layer") and proj.mapLayersByName(r["review_layer"]), r
assert any("exceeds" in it["reason"] for it in r["review_items"]), r["review_items"]
assert abs(area_sum("big_fixed") - area_sum("big_ov")) < 1e-3, "large overlap must be left for review"

# 4. safe mode never changes shapes
r = reg.execute("geoqc_repair_safely", {"layer": "big_ov", "mode": "safe", "output_name": "big_safe"})
assert r["metrics"]["max_hausdorff_shift_m"] == 0.0, r

# 5. score vs verdict: one overlap in a 400-polygon layer keeps a high score but still FAILs
grid = [sq(i, j) for i in range(20) for j in range(20)]
grid[0] = sq(0, 0, dx=50.0)
layer("grid", grid)
a = reg.execute("geoqc_audit_layer", {"layer": "grid", "preset": "batas-administrasi"})
print("grid audit:", a["verdict"], a["quality_score"], codes(a))
assert a["verdict"] == "FAIL" and a["quality_score"] > 90, a["quality_score"]

# 6. a clean grid passes
layer("clean", [sq(i, j) for i in range(3) for j in range(3)])
a = reg.execute("geoqc_audit_layer", {"layer": "clean", "preset": "batas-administrasi"})
print("clean audit:", a["verdict"], a["quality_score"], codes(a))
assert a["verdict"] == "PASS", codes(a)

print("GEOQC TESTS OK")
