import importlib
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO.parent) not in sys.path:
    sys.path.insert(0, str(REPO.parent))


def load(module: str):
    return importlib.import_module(f"{REPO.name}.{module}")


class FakeSettings:
    def __init__(self):
        self.data = {}

    def get(self, key, default=""):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


# ---------------------------------------------------------------- headless QGIS


def remove_old_folders():
    """Temporary folders of earlier runs. Windows cannot delete them while that QGIS still has a file open."""
    for folder in Path(tempfile.gettempdir()).glob("qcopilot_test_*"):
        with suppress(OSError):
            if time.time() - folder.stat().st_mtime > 3600:
                shutil.rmtree(folder, ignore_errors=True)


def start_qgis():
    """One headless QGIS with its own settings folder, or None when the tests that need it must be skipped."""
    try:
        import qgis.utils
        from qgis.core import QgsApplication
        from qgis.PyQt.QtCore import QCoreApplication, QSettings
    except ImportError:
        return None
    if getattr(qgis.utils, "iface", None) is not None:
        return None  # inside a running QGIS: these tests clear the open project
    app = QCoreApplication.instance()
    if app is not None:
        return app if isinstance(app, QgsApplication) else None
    remove_old_folders()
    config = tempfile.mkdtemp(prefix="qcopilot_test_config_")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["QGIS_CUSTOM_CONFIG_PATH"] = config
    formats, scopes = getattr(QSettings, "Format", QSettings), getattr(QSettings, "Scope", QSettings)
    QSettings.setDefaultFormat(formats.IniFormat)
    QSettings.setPath(formats.IniFormat, scopes.UserScope, config)
    app = QgsApplication([], True, config)
    app.initQgis()
    start_qgis.app = app  # keep it alive for the whole test run
    return app


def start_processing() -> bool:
    """Registers the native algorithms so `run_processing` works in the tests."""
    from qgis.core import QgsApplication

    plugins = os.path.join(QgsApplication.pkgDataPath(), "python", "plugins")
    if os.path.isdir(plugins) and plugins not in sys.path:
        sys.path.append(plugins)
    try:
        from processing.core.Processing import Processing
    except ImportError:
        return False
    Processing.initialize()
    return QgsApplication.processingRegistry().algorithmById("native:centroids") is not None


_KINDS = {"LINESTRING": "LineString", "MULTILINESTRING": "MultiLineString", "POLYGON": "Polygon",
          "MULTIPOLYGON": "MultiPolygon", "POINT": "Point"}


def square(x, y, width=100.0, height=None):
    h = width if height is None else height
    return f"POLYGON(({x} {y},{x + width} {y},{x + width} {y + h},{x} {y + h},{x} {y}))"


def make_layer(name, wkts, rows=None, fields="id:integer", crs="EPSG:32748", kind="", add=True):
    """Memory layer with one feature per WKT (None = no geometry); `crs=""` gives a layer without CRS."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer

    kind = kind or _KINDS[next(w for w in wkts if w).split("(")[0].strip().upper()]
    uri = f"{kind}?" + "&".join(f"field={f}" for f in fields.split(",") if f)
    layer = QgsVectorLayer(uri, name, "memory")
    layer.setCrs(QgsCoordinateReferenceSystem(crs) if crs else QgsCoordinateReferenceSystem())
    features = []
    for i, wkt in enumerate(wkts):
        f = QgsFeature(layer.fields())
        if wkt:
            f.setGeometry(QgsGeometry.fromWkt(wkt))
        f.setAttributes(list(rows[i]) if rows else [i + 1] + [None] * (len(layer.fields()) - 1))
        features.append(f)
    ok, _ = layer.dataProvider().addFeatures(features)
    if not ok:
        raise AssertionError(layer.dataProvider().errors())
    layer.updateExtents()
    if add:
        QgsProject.instance().addMapLayer(layer)
    return layer


def write_file(layer, path, driver="GPKG", table=""):
    """Writes a fixture with QGIS itself, not with the code under test."""
    from qgis.core import QgsProject, QgsVectorFileWriter

    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = driver
    actions = QgsVectorFileWriter.ActionOnExistingFile
    if driver == "GPKG":
        opts.layerName = table or layer.name()
        opts.actionOnExistingFile = actions.CreateOrOverwriteLayer if os.path.exists(path) else actions.CreateOrOverwriteFile
    code, message = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, str(path), QgsProject.instance().transformContext(), opts)[:2]
    if code != QgsVectorFileWriter.WriterError.NoError:
        raise AssertionError(message)
    return str(path)


def tables(path):
    """{table: row count} of a GeoPackage or SpatiaLite file read with OGR, or None when the file is gone."""
    from osgeo import ogr

    if not os.path.exists(path):
        return None
    ogr.DontUseExceptions()  # still the default, but GDAL warns when nothing is chosen
    data = ogr.Open(str(path))
    layers = [data.GetLayer(i) for i in range(data.GetLayerCount())]
    return {lyr.GetName(): sum(1 for _ in lyr) for lyr in layers if lyr.GetName() != "layer_styles"}


@unittest.skipIf(start_qgis() is None, "needs a headless QGIS (python-qgis)")
class QgisTestCase(unittest.TestCase):
    """Calls tools through the real registry, with one Read & Write Connected Folder labelled 'data'."""

    def setUp(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsProject

        self.project = QgsProject.instance()
        self.project.clear()
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:32748"))
        self.tmp = Path(tempfile.mkdtemp(prefix="qcopilot_test_")).resolve()
        self.folder = self.tmp / "data"
        self.folder.mkdir()
        folders = load("core.connected_folders")
        self.settings = FakeSettings()
        folders.ConnectedFolderStore(self.settings).upsert_folder(str(self.folder), label="data")
        patcher = mock.patch.object(folders, "SettingsStore", lambda: self.settings)
        patcher.start()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(self.project.clear)
        self.addCleanup(patcher.stop)
        self.registry = load("tools").build_default_registry(self.settings)

    def call(self, tool, **args):
        return self.registry.execute(tool, args)

    def danger(self, tool, **args):
        return self.registry.get_tool(tool).effective_danger(args)

    def ok(self, result):
        self.assertNotIn("_error", result)
        return result

    def refused(self, result, code):
        self.assertIn("_error", result)
        self.assertEqual(result.get("code"), code, result["_error"])
        return result["_error"]

    def open_layer(self, path, name, table="", provider="ogr"):
        from qgis.core import QgsRasterLayer, QgsVectorLayer

        source = f"{path}|layername={table}" if table else str(path)
        layer = QgsRasterLayer(source, name, provider) if provider == "gdal" else QgsVectorLayer(source, name, provider)
        self.assertTrue(layer.isValid(), source)
        self.project.addMapLayer(layer)
        return layer

    def files(self, folder=None):
        """Every file below the folder, so leftovers of any kind are noticed."""
        base = Path(folder or self.folder)
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())
