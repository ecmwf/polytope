"""Adapter between ``TensorIndexTree`` (the slicing engine's working tree, see
``tensor_index_tree.py``) and `qubed <https://github.com/ecmwf/qubed>`_'s ``Qube``.

This targets the *index set* a ``TensorIndexTree`` represents -- which combinations of axis
values were selected -- not the live engine tree. Retrieval results, per-point tags/indexes and
the ``hidden``/pruning machinery used while slicing stay on ``TensorIndexTree``; see the module
docstring discussion in the PR/commit this file was added in for why a wholesale replacement of
``TensorIndexTree`` with ``Qube`` isn't a good fit (``Qube`` has no notion of a live, per-node
mutable payload, and bulk/ragged grid leaves aren't a cross-product so can't become real tree
structure without losing the only reason they exist).

What this *is* useful for: handing a sliced request's compressed index set to Qube for
union/select/serialisation -- e.g. merging the sub-trees produced by several slicers/shapes, or
as a structural export format (replacing what the now-removed protobuf tree encoding seemingly
once intended, see ``tree_encoding.py``'s removal).

Bulk/ragged grid leaves (``BulkMergedTensorIndexNode``/``BulkGridTensorIndexNode``, built by the
point-in-polygon slicers for irregular per-latitude longitude selections) are not a cross-product
and so are kept out of the Qube tree structure entirely, following the pattern documented in
qubed's ``docs/src/python/py_qubed.md`` ("bulk/ragged leaves"): each one becomes a single
placeholder leaf under a dedicated ``bulk_grid_handle`` dimension, whose coordinate *value* is a
handle into ``bulk_leaves`` (the returned side-table). The handle must be the leaf's own
coordinate value, not Qube metadata: Qube's ``compress()`` unions metadata across sibling
subtrees that become structurally identical, which would silently merge two distinct bulk
payloads together.

Floating-point axis values (``axis.can_round``) are rounded to ``-log10(axis.tol)`` decimal places
before being handed to Qube, mirroring both ``TensorIndexTree``'s own tolerance-based equality
(``tensor_index_tree.py``'s ``__eq__``/``__hash__``, backed by ``tree_values.values_within_tol``)
and qubed's own ``round_to_tolerance``/``Coordinates::append_float_with_tolerance`` -- so that two
near-duplicate float values arising from different code paths collapse onto the same Qube
coordinate instead of becoming two (spuriously distinct) siblings.
"""

import json
import math
from dataclasses import dataclass, field
from itertools import count
from typing import Any, Dict, Optional, Tuple

import numpy as np

from .datacube_axis import DatacubeAxis
from .tensor_index_tree import (
    BulkMergedTensorIndexNode,
    MergedTensorIndexNode,
    TensorIndexTree,
)

try:
    from qubed import Qube
except ImportError:  # pragma: no cover - optional dependency
    Qube = None

#: Dimension name used for the placeholder leaf standing in for a bulk/ragged grid selection;
#: see the module docstring.
BULK_HANDLE_DIM = "bulk_grid_handle"


def _require_qubed():
    if Qube is None:
        raise ImportError(
            "qube_adapter requires the optional 'qubed' package (pip install qubed); "
            "see pyproject.toml's 'qubed' extra."
        )


@dataclass
class BulkLeaf:
    """One bulk/ragged grid leaf pulled out of a ``TensorIndexTree``, referenced from the Qube by
    a ``bulk_grid_handle=<handle>`` placeholder leaf."""

    axes: Tuple[str, str]
    coordinates: np.ndarray
    indexes: Optional[np.ndarray]
    tags: set = field(default_factory=set)


def _decimal_places(axis: DatacubeAxis) -> Optional[int]:
    """``-log10(axis.tol)`` for a roundable axis, or ``None`` if values shouldn't be rounded."""
    tol = getattr(axis, "tol", None)
    if not getattr(axis, "can_round", False) or tol is None:
        return None
    try:
        if not math.isfinite(tol) or tol <= 0:
            return None
    except TypeError:
        return None
    return int(-math.log10(tol))


def _format_value(axis: DatacubeAxis, value: Any) -> str:
    """Render one axis value as a Qube path segment, rounding floats per ``_decimal_places``."""
    places = _decimal_places(axis)
    if places is not None:
        try:
            value = round(float(value), places)
        except (TypeError, ValueError):
            pass
    if hasattr(axis, "serialize"):
        value = axis.serialize(value)
    return str(value)


def tensor_index_tree_to_qube(tree: TensorIndexTree) -> Tuple["Qube", Dict[int, BulkLeaf]]:
    """Convert a ``TensorIndexTree`` into a ``Qube`` plus the bulk/ragged grid leaves pulled out
    of it (see the module docstring).

    :param tree: the root of a (sliced, result-less or result-bearing -- results are not carried
        over) ``TensorIndexTree``.
    :returns: ``(qube, bulk_leaves)``: a ``Qube`` representing the tree's index set, and a dict of
        ``{handle: BulkLeaf}`` for every bulk/ragged grid leaf, referenced from the qube by a
        ``bulk_grid_handle=<handle>`` leaf under the corresponding path.
    """
    _require_qubed()

    bulk_leaves: Dict[int, BulkLeaf] = {}
    handle_counter = count(1)

    def children_to_json(node) -> dict:
        result: dict = {}
        for child in node.children:
            if getattr(child, "hidden", False):
                continue

            if isinstance(child, BulkMergedTensorIndexNode):
                handle = next(handle_counter)
                bulk_leaves[handle] = BulkLeaf(
                    axes=child.axis_names,
                    coordinates=np.array(child.coordinates, copy=True),
                    indexes=None if child.indexes is None else np.array(child.indexes, copy=True),
                    tags=set(child.tags),
                )
                result[f"{BULK_HANDLE_DIM}={handle}"] = {}

            elif isinstance(child, MergedTensorIndexNode):
                lat_axis, lon_axis = child.axes
                lat_val, lon_val = child.values
                result[f"{lat_axis.name}={_format_value(lat_axis, lat_val)}"] = {
                    f"{lon_axis.name}={_format_value(lon_axis, lon_val)}": children_to_json(child)
                }

            else:
                values = child.values.tolist() if hasattr(child.values, "tolist") else child.values
                value_str = "/".join(_format_value(child.axis, v) for v in values)
                result[f"{child.axis.name}={value_str}"] = children_to_json(child)

        return result

    qube = Qube.from_json(children_to_json(tree))
    return qube, bulk_leaves


def qube_to_tensor_index_tree(
    qube: "Qube",
    axes: Dict[str, DatacubeAxis],
    bulk_leaves: Optional[Dict[int, BulkLeaf]] = None,
) -> TensorIndexTree:
    """The reverse of :func:`tensor_index_tree_to_qube`: rebuild a (result-less) ``TensorIndexTree``
    from a ``Qube``.

    :param axes: ``{axis_name: DatacubeAxis}``, e.g. ``datacube._axes``, used to parse each
        dimension's string values back to the axis' own value type and to order merged lat/lon
        pairs back into a single :class:`MergedTensorIndexNode`.
    :param bulk_leaves: the side-table returned by :func:`tensor_index_tree_to_qube`, if the qube
        contains any ``bulk_grid_handle`` placeholder leaves.
    """
    _require_qubed()
    bulk_leaves = bulk_leaves or {}

    tree_json = json.loads(qube.to_tree_json())
    root = tree_json["tree"]

    def build(node_json, parent: TensorIndexTree) -> None:
        dim = node_json["key"]
        raw_values = node_json["values"].get("values", [])

        if dim == BULK_HANDLE_DIM:
            for raw in raw_values:
                handle = int(raw)
                leaf = bulk_leaves.get(handle)
                if leaf is None:
                    continue
                bulk_node = BulkMergedTensorIndexNode(
                    axes=tuple(axes[name] for name in leaf.axes),
                    coordinates=leaf.coordinates,
                    indexes=leaf.indexes,
                )
                bulk_node.tags = set(leaf.tags)
                parent.add_child(bulk_node)
            return

        axis = axes[dim]
        values = tuple(axis.parse(v) for v in raw_values)
        node = TensorIndexTree(axis, values)
        parent.add_child(node)
        for child_json in node_json.get("children", []):
            build(child_json, node)

    tree = TensorIndexTree()
    for child_json in root.get("children", []):
        build(child_json, tree)
    return tree
