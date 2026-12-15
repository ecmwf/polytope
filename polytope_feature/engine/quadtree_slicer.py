import logging

import numpy as np

from ..datacube.transformations.datacube_cyclic.datacube_cyclic import (
    DatacubeAxisCyclic,
)
from ._quadtree_axes import canonical_polytope, reorder_points
from .engine import Engine

use_rust = False
try:
    from polytope_feature.polytope_rs import QuadTree

    use_rust = True
except (ModuleNotFoundError, ImportError) as e:
    print(f"Failed to load Rust extension with error: {e}, falling back to Python implementation.")
    from ..datacube.quadtree.quad_tree import QuadTree


class QuadTreeSlicer(Engine):
    def __init__(self, points):
        # here need to construct quadtree, which is specific to datacube
        # NOTE: should this be inside of the datacube instead that we create the quadtree?
        # TODO: maybe we create the quadtree as soon as we have an unstructured slicer type and return it
        # to the slicer somehow?
        quad_tree = QuadTree()
        # NOTE: the points here are assumed to be lat/lon implicitly
        points = [tuple(point) for point in points]
        logging.debug("Creating point cloud quadtree...")
        quad_tree.build_point_tree(points)
        logging.debug("Created point cloud quadtree")
        self.points = points
        self.quad_tree = quad_tree
        self.points_array = np.asarray(points, dtype=np.float64).reshape(-1, 2)

    # All lat/lon polytopes of a node are resolved together into a single bulk leaf.
    batches_polytopes = True
    resolves_axes_jointly = True

    def _query_points(self, polytope, lon_ax=None):
        """The polytope's points as (latitude, longitude) tuples, regardless of the axis
        order the shape was originally declared with (see shapes.py).

        With ``lon_ax``, every longitude is first mapped into that axis' range, which is what a nearest
        query needs: the point cloud holds the grid's own longitudes, so against a [0, 360] axis a query at
        -9 degrees is nearest to the smallest longitude of the cloud rather than to the point at 351 -- a
        request of 10 000 scattered negative longitudes came back as 8 grid points.  Polygons do not go
        through this: their fragments are already mapped into the axis range when they are split at the
        seam (``_sub_polytopes``), and mapping them again would move a fragment edge at exactly 360 to 0.
        """
        points = reorder_points(polytope.points, polytope.axes())
        if lon_ax is None:
            return points
        return [(lat, lon_ax._remap_val_to_axis_range(lon)) for lat, lon in points]

    def extract_single(self, datacube, polytope):
        """Return the point-cloud indexes selected by one polytope."""
        axes = polytope.axes()
        assert len(axes) == 2
        assert "latitude" in axes and "longitude" in axes
        if polytope.method == "nearest":
            # Each nearest polytope carries its own query point(s) and k, so it can be
            # resolved on its own: this keeps the result (and tag) tied to the request.
            lon_ax = datacube._axes["longitude"]
            idxs = []
            for query in self._query_points(polytope):
                idxs.extend(self._nearest_indices(query, polytope.k, lon_ax))
            return idxs
        if use_rust:
            return self.quad_tree.query_polygon(0, self._query_points(polytope))
        return [node.index for node in self.quad_tree.query_polygon(canonical_polytope(polytope))]

    def _nearest_indices(self, query, k, lon_ax):
        """k-NN lookup that accounts for a cyclic longitude axis.

        The quadtree/Euclidean kNN search has no notion of a periodic axis: a query
        point just below the seam (e.g. lon=0.01 on a [0, 360) axis) and a stored point
        just above it (e.g. lon=359.99) are numerically ~360 apart even though they are
        geographically only ~0.02 degrees apart. Left unhandled, "nearest" queries near
        the antimeridian/seam would silently return the wrong (far away) points instead
        of the true nearest ones.

        We resolve this by also querying with the query point shifted by a full period
        in each direction (its "other copies" around the cyclic seam), merging the
        resulting candidates, and re-ranking them all by true periodic distance. This
        costs a small constant factor (up to 3 quadtree queries instead of 1) but is
        exact, unlike trying to teach the quadtree itself about periodicity.
        """
        is_cyclic = getattr(lon_ax, "is_cyclic", False)
        axis_range = self._cyclic_axis_range(lon_ax) if is_cyclic else None
        offsets = [0.0, axis_range, -axis_range] if axis_range else [0.0]

        candidates = set()
        for offset in offsets:
            shifted = (query[0], query[1] + offset)
            if use_rust:
                found = self.quad_tree.k_nearest_neighbor(shifted, k) or []
            else:
                found = self._python_knn(shifted, k)
            candidates.update(found)

        if not candidates:
            return []

        candidate_idxs = list(candidates)
        pts = self.points_array[candidate_idxs]
        lat_d = pts[:, 0] - query[0]
        lon_d = pts[:, 1] - query[1]
        if axis_range:
            # Wrap the longitude delta into (-axis_range/2, axis_range/2] so the
            # distance reflects the shortest way around the cyclic axis.
            lon_d = (lon_d + axis_range / 2) % axis_range - axis_range / 2
        d2 = lat_d**2 + lon_d**2
        order = np.argsort(d2)[:k]
        return [candidate_idxs[i] for i in order]

    @staticmethod
    def _cyclic_axis_range(axis):
        """The ``(upper - lower)`` period of ``axis``'s cyclic transformation, or None.

        Reads the range straight from the ``DatacubeAxisCyclic`` transformation itself rather
        than ``axis.range`` (set lazily, as a side effect of a transformation's own remapping
        calls - eg. ``_remap_val_to_axis_range``), which a fresh axis may not have had
        populated yet by the time a nearest query reaches this engine.
        """
        for t in axis.transformations:
            if isinstance(t, DatacubeAxisCyclic):
                return t.range[1] - t.range[0]
        return None

    def _python_knn(self, query, k):
        dists = np.sum((self.points_array - np.asarray(query)) ** 2, axis=1)
        k = min(k, len(dists))
        nearest = np.argpartition(dists, k - 1)[:k]
        return nearest[np.argsort(dists[nearest])].tolist()

    def _sub_polytopes(self, polytope, datacube):
        # A polygon crossing the cyclic longitude seam is split into canonical pieces
        # before querying the point cloud. Nearest queries work on points directly.
        lon_ax = datacube._axes["longitude"]
        if lon_ax.is_cyclic and polytope.method != "nearest":
            for t in lon_ax.transformations:
                if isinstance(t, DatacubeAxisCyclic):
                    return t.split_polytope_at_boundary(polytope, "longitude", lon_ax)
        return [polytope]

    def _build_branch(self, ax, node, datacube, next_nodes, api):
        # Resolve every lat/lon polytope on this node in one pass, recording which
        # polytope tags select each point.
        point_tags = {}
        for polytope in node["unsliced_polytopes"]:
            if ax.name not in polytope.axes():
                continue
            for sub_poly in self._sub_polytopes(polytope, datacube):
                for idx in self.extract_single(datacube, sub_poly):
                    tags = point_tags.setdefault(int(idx), set())
                    if polytope.tag is not None:
                        tags.add(polytope.tag)
        del node["unsliced_polytopes"]

        if len(point_tags) == 0:
            node.remove_branch()
            return

        indexes = np.fromiter(point_tags.keys(), dtype=np.int64, count=len(point_tags))
        coordinates = self.points_array[indexes]
        # Sort by (lat, lon) to match the legacy per-point leaf order while retaining the
        # canonical backend index needed for range planning.
        order = np.lexsort((coordinates[:, 1], coordinates[:, 0]))
        tags = [point_tags[int(i)] for i in indexes[order]]
        # `coordinates` columns are always in canonical (latitude, longitude) order (it comes
        # from self.points_array), so the child axis list must follow that same order too,
        # regardless of whether `ax` (the axis that triggered this branch) is latitude or
        # longitude - the datacube's internal axis registration order is not guaranteed to
        # put latitude first.
        lat_ax = datacube._axes["latitude"]
        lon_ax = datacube._axes["longitude"]
        node.create_bulk_merged_child([lat_ax, lon_ax], coordinates[order], indexes[order], [], point_tags=tags)
