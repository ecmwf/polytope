import itertools

import pytest

from polytope_feature.datacube.datacube_axis import FloatDatacubeAxis, IntDatacubeAxis
from polytope_feature.datacube.qube_adapter import (
    BULK_HANDLE_DIM,
    qube_to_tensor_index_tree,
    tensor_index_tree_to_qube,
)
from polytope_feature.datacube.tensor_index_tree import (
    BulkMergedTensorIndexNode,
    MergedTensorIndexNode,
    TensorIndexTree,
)

qubed = pytest.importorskip("qubed")


def int_axis(name):
    axis = IntDatacubeAxis()
    axis.name = name
    return axis


def float_axis(name):
    axis = FloatDatacubeAxis()
    axis.name = name
    return axis


def leaf_values(tree):
    """Set of fully-expanded ``(axis_name, value)`` combinations covered by ``tree``'s leaves,
    for comparisons independent of exactly how the index set is bucketed into (possibly
    multi-valued) leaves -- e.g. ``TensorIndexTree.merge`` merges structurally (adding a sibling
    leaf when two leaves aren't exactly equal), while Qube's union+compress consolidates into one
    multi-valued leaf; both represent the same flat index set.

    Values are coerced to float since e.g. ``IntDatacubeAxis.parse`` always returns ``float``
    (its "int" axis still stores a continuous float internally, see ``datacube_axis.py``), so a
    round trip through ``axis.parse`` legitimately changes ``1`` to ``1.0``.
    """
    out = set()
    for leaf in tree.leaves:
        path = leaf.flatten()
        per_axis = [[float(x) for x in v] if hasattr(v, "__iter__") else [v] for v in path.values()]
        for combo in itertools.product(*per_axis):
            out.add(tuple(zip(path.keys(), combo)))
    return out


class TestTensorIndexTreeToQube:
    def test_simple_tree_round_trips(self):
        class_ax, expver_ax, param_ax = int_axis("class"), int_axis("expver"), int_axis("param")

        tree = TensorIndexTree()
        class_node = TensorIndexTree(class_ax, (1,))
        tree.add_child(class_node)
        expver_node = TensorIndexTree(expver_ax, (1, 2))
        class_node.add_child(expver_node)
        param_node = TensorIndexTree(param_ax, (167, 168))
        expver_node.add_child(param_node)

        qube, bulk_leaves = tensor_index_tree_to_qube(tree)
        assert bulk_leaves == {}
        assert qube.dimensions() == {"class", "expver", "param"}
        assert qube.to_datacubes() == [{"class": 1, "expver": [1, 2], "param": [167, 168]}]

        axes = {"class": class_ax, "expver": expver_ax, "param": param_ax}
        rebuilt = qube_to_tensor_index_tree(qube, axes)
        assert leaf_values(rebuilt) == leaf_values(tree)

    def test_two_requests_union_via_qube_matches_tree_merge(self):
        class_ax, param_ax = int_axis("class"), int_axis("param")
        axes = {"class": class_ax, "param": param_ax}

        def make(class_val, param_vals):
            tree = TensorIndexTree()
            class_node = TensorIndexTree(class_ax, (class_val,))
            tree.add_child(class_node)
            class_node.add_child(TensorIndexTree(param_ax, tuple(param_vals)))
            return tree

        tree_a = make(1, [167, 168])
        tree_b = make(1, [168, 169])  # overlapping param=168

        qube_a, _ = tensor_index_tree_to_qube(tree_a)
        qube_b, _ = tensor_index_tree_to_qube(tree_b)
        merged_qube = qube_a | qube_b

        tree_a.merge(tree_b)  # TensorIndexTree.merge is in-place

        rebuilt = qube_to_tensor_index_tree(merged_qube, axes)
        assert leaf_values(rebuilt) == leaf_values(tree_a)
        # exactly one combined param leaf with 3 distinct values, not 4 (168 deduped)
        assert len(rebuilt.leaves) == 1
        assert sorted(rebuilt.leaves[0].values) == [167.0, 168.0, 169.0]

    def test_float_axis_near_duplicate_values_collapse(self):
        """Values differing by float noise well inside tol=1e-12 collapse onto one coordinate,
        the same way TensorIndexTree's own tolerance-based equality treats them as equal."""
        lat_ax = float_axis("latitude")

        tree_a = TensorIndexTree()
        tree_a.add_child(TensorIndexTree(lat_ax, (10.0,)))
        tree_b = TensorIndexTree()
        tree_b.add_child(TensorIndexTree(lat_ax, (10.0 + 4e-13,)))

        qube_a, _ = tensor_index_tree_to_qube(tree_a)
        qube_b, _ = tensor_index_tree_to_qube(tree_b)
        merged = qube_a | qube_b

        assert len(merged) == 1  # one leaf identifier, not two

    def test_merged_lat_lon_node_round_trips(self):
        lat_ax, lon_ax = float_axis("latitude"), float_axis("longitude")
        tree = TensorIndexTree()
        node = MergedTensorIndexNode((lat_ax, lon_ax), (10.0, 20.0))
        tree.add_child(node)

        qube, bulk_leaves = tensor_index_tree_to_qube(tree)
        assert bulk_leaves == {}
        assert qube.dimensions() == {"latitude", "longitude"}

        rebuilt = qube_to_tensor_index_tree(qube, {"latitude": lat_ax, "longitude": lon_ax})
        assert leaf_values(rebuilt) == leaf_values(tree)

    def test_bulk_grid_leaf_preserved_via_handle(self):
        lat_ax, lon_ax = float_axis("latitude"), float_axis("longitude")
        tree = TensorIndexTree()
        step_node = TensorIndexTree(int_axis("step"), (0,))
        tree.add_child(step_node)

        import numpy as np

        coords = np.array([[10.0, 1.0], [10.0, 2.0], [11.0, 1.5]])
        bulk = BulkMergedTensorIndexNode((lat_ax, lon_ax), coords, indexes=[1, 2, 3])
        step_node.add_child(bulk)

        qube, bulk_leaves = tensor_index_tree_to_qube(tree)
        assert len(bulk_leaves) == 1
        [(handle, leaf)] = bulk_leaves.items()
        assert leaf.axes == ("latitude", "longitude")
        assert np.array_equal(leaf.coordinates, coords)

        # The qube only knows there's a placeholder leaf naming the handle, not the ragged data.
        assert BULK_HANDLE_DIM in qube.dimensions()
        datacubes = qube.to_datacubes()
        assert len(datacubes) == 1
        assert datacubes[0][BULK_HANDLE_DIM] == handle

        axes = {"step": step_node.axis, "latitude": lat_ax, "longitude": lon_ax}
        rebuilt = qube_to_tensor_index_tree(qube, axes, bulk_leaves)
        rebuilt_bulk = rebuilt.children[0].children[0]
        assert isinstance(rebuilt_bulk, BulkMergedTensorIndexNode)
        assert np.array_equal(rebuilt_bulk.coordinates, coords)

    def test_hidden_nodes_are_skipped(self):
        axis = int_axis("step")
        tree = TensorIndexTree()
        child = TensorIndexTree(axis, (0,))
        child.hidden = True
        tree.add_child(child)
        visible_child = TensorIndexTree(axis, (1,))
        tree.add_child(visible_child)

        qube, _ = tensor_index_tree_to_qube(tree)
        assert qube.to_datacubes() == [{"step": 1}]
