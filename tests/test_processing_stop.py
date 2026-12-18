# SPDX-License-Identifier: GPL-2.0-or-later
"""Processing tools run as a QGIS task: QGIS stays usable and Stop ends a long algorithm."""
from __future__ import annotations

import threading
import time
import unittest

from ._support import load, make_layer, square, start_processing, start_qgis

compat = load("core.compat")


def _slow_provider():
    from qgis.core import (QgsProcessingAlgorithm, QgsProcessingOutputNumber, QgsProcessingParameterNumber,
                           QgsProcessingProvider)

    class SlowAlgorithm(QgsProcessingAlgorithm):
        """Waits SECONDS, checking the Cancel of its feedback like every well-behaved algorithm."""

        def name(self):
            return "slow"

        def displayName(self):
            return "Slow"

        def createInstance(self):
            return SlowAlgorithm()

        def initAlgorithm(self, config=None):
            self.addParameter(QgsProcessingParameterNumber("SECONDS", "Seconds", defaultValue=5))
            self.addOutput(QgsProcessingOutputNumber("DONE", "Done"))

        def processAlgorithm(self, parameters, context, feedback):
            end = time.monotonic() + self.parameterAsDouble(parameters, "SECONDS", context)
            while time.monotonic() < end:
                if feedback.isCanceled():
                    return {"DONE": 0}
                time.sleep(0.05)
            return {"DONE": 1}

    class TestProvider(QgsProcessingProvider):
        def id(self):
            return "qctest"

        def name(self):
            return "Q-Copilot tests"

        def loadAlgorithms(self):
            self.addAlgorithm(SlowAlgorithm())

    return TestProvider()


@unittest.skipIf(start_qgis() is None or not start_processing(), "needs a headless QGIS with Processing")
class ProcessingTaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from qgis.core import QgsApplication

        cls.provider = _slow_provider()
        QgsApplication.processingRegistry().addProvider(cls.provider)

    @classmethod
    def tearDownClass(cls):
        from qgis.core import QgsApplication

        QgsApplication.processingRegistry().removeProvider(cls.provider)

    def tearDown(self):
        compat.set_active_cancel_event(None)

    def test_stop_ends_a_long_algorithm_while_qgis_stays_usable(self):
        from qgis.PyQt.QtCore import QTimer

        stop = threading.Event()
        compat.set_active_cancel_event(stop)
        QTimer.singleShot(300, stop.set)  # fires only if QGIS keeps handling events, like a click on Stop
        t0 = time.monotonic()
        with self.assertRaises(RuntimeError) as caught:
            compat.run_processing_safe("qctest:slow", {"SECONDS": 5})
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertIn("cancelled", str(caught.exception))

    def test_an_algorithm_that_finishes_returns_its_results(self):
        self.assertEqual(compat.run_processing_safe("qctest:slow", {"SECONDS": 0.2})["DONE"], 1)

    def test_output_layers_come_back_as_layers(self):
        from qgis.core import QgsProject, QgsVectorLayer

        layer = make_layer("plots", [square(0, 0), square(200, 0)])
        self.addCleanup(QgsProject.instance().removeMapLayer, layer.id())
        res = compat.run_processing_safe("native:buffer", {"INPUT": layer, "DISTANCE": 10, "OUTPUT": "TEMPORARY_OUTPUT"})
        out = res["OUTPUT"]
        self.assertIsInstance(out, QgsVectorLayer)
        self.assertEqual(out.featureCount(), 2)

    def test_a_wrong_input_raises_the_message_of_processing(self):
        from qgis.core import QgsProcessingException

        with self.assertRaises(QgsProcessingException) as caught:
            compat.run_processing_safe("native:buffer", {"INPUT": "no_such_layer", "DISTANCE": 10, "OUTPUT": "TEMPORARY_OUTPUT"})
        self.assertIn("INPUT", str(caught.exception))
