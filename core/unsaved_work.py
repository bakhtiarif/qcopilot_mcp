# SPDX-License-Identifier: GPL-2.0-or-later
"""
Work that exists only in this QGIS session: unsaved edits, temporary layers and unsaved changes of the project.
Tools that would throw it away use this to tell the user what would be lost. Main thread only.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .brand import PRODUCT, LOG_NAME
from .approval import Notice
from .compat import is_vector_layer

EDIT_PREFIX = PRODUCT  # starts the name of every undo step made by a tool
_OWN_RESULT = f"{LOG_NAME}_own_result"


def remember_own_result(layer: Any) -> None:
    """
    Marks a temporary layer that a tool has just made, until somebody edits it. This is not a custom property of the
    layer, because that would be copied to its duplicates, which belong to the user.
    """
    if _is_temporary(layer):
        layer.setProperty(_OWN_RESULT, True)
        layer.editingStarted.connect(lambda: layer.setProperty(_OWN_RESULT, False))


def _is_temporary(layer: Any) -> bool:
    return is_vector_layer(layer) and layer.providerType() == "memory"


def _count(number: int, what: str) -> str:
    return f"{number} {what}" if number == 1 else f"{number} {what}s"


def _edits(layer: Any) -> str:
    """For example "Unsaved edits in 'Parcels': 2 new features, 1 deleted feature"; '' without unsaved edits."""
    if not is_vector_layer(layer) or not layer.isModified():
        return ""
    buffer = layer.editBuffer()
    counts = (
        (len(buffer.addedFeatures()), "new feature"),
        (len({*buffer.changedAttributeValues(), *buffer.changedGeometries()}), "changed feature"),
        (len(buffer.deletedFeatureIds()), "deleted feature"),
        (len(buffer.addedAttributes()) + len(buffer.deletedAttributeIds()), "field change"),
    )
    details = ", ".join(_count(number, what) for number, what in counts if number)
    return f"Unsaved edits in '{layer.name()}': {details or 'changes of fields'}"


def layer_losses(layer: Any) -> list[str]:
    """What is gone for good when QGIS closes this layer; [] when everything is saved somewhere."""
    lost = []
    if _is_temporary(layer) and str(layer.customProperty("skipMemoryLayersCheck", "")).lower() not in ("1", "true"):
        number = int(layer.featureCount())
        if number or layer.subsetString():
            lost.append(f"Temporary layer '{layer.name()}': {_count(number, 'feature')}, not saved in any file")
    edits = _edits(layer)
    return [*lost, edits] if edits else lost


def removal_losses(layer: Any) -> list[str]:
    """What is gone when this layer is removed from the project."""
    from qgis.core import QgsAnnotationLayer

    lost = layer_losses(layer)
    if isinstance(layer, QgsAnnotationLayer) and layer.items():
        lost.append(f"Annotation layer '{layer.name()}': {_count(len(layer.items()), 'annotation')}")
    return lost


def project_losses() -> list[str]:
    """What is gone when QGIS closes the open project without saving."""
    from qgis.core import QgsProject

    project = QgsProject.instance()
    lost = [text for layer in project.mapLayers().values() for text in layer_losses(layer)]
    # A new project that only has a CRS or a title counts as changed, but holds nothing to lose
    holds_work = (project.fileName() or project.layerTreeRoot().children() or project.mapLayers() or project.layoutManager().layouts()
                  or project.bookmarkManager().bookmarks() or project.annotationManager().annotations() or project.mainAnnotationLayer().items())
    if project.isDirty() and holds_work:
        name = project.baseName()
        lost.insert(0, f"Unsaved changes of the project '{name}'" if name else "The current project, which has never been saved")
    return lost


def _notices(lost: list[str], always_ask: bool = True) -> list[Notice]:
    if not lost:
        return []
    more = [f"and {len(lost) - 12} more"] if len(lost) > 12 else []
    return [Notice("\n- ".join(["This would be lost:", *lost[:12], *more]), always_ask)]


def removal_notices(layer: Any) -> list[Notice]:
    """A result that the tools made themselves, and that nobody has edited since, may go without a question in Autopilot."""
    return _notices(removal_losses(layer), always_ask=not layer.property(_OWN_RESULT))


def project_notices() -> list[Notice]:
    return _notices(project_losses())


def rollback_notices(layers: Iterable[Any]) -> list[Notice]:
    """The tools may undo their own edits without a question in Autopilot, but not those of the user."""
    edited = [layer for layer in layers if _edits(layer)]
    return _notices([_edits(layer) for layer in edited], always_ask=not all(_only_own_edits(layer) for layer in edited))


def _only_own_edits(layer: Any) -> bool:
    stack = layer.undoStack()
    steps = [stack.text(i) for i in range(stack.index())]  # steps after the index have been undone
    return bool(steps) and all(step.startswith(f"{EDIT_PREFIX}: ") for step in steps)
