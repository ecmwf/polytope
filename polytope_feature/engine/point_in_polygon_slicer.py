from copy import copy

import numpy as np

from polytope_feature.polytope_rs import extract_point_in_poly

from ..datacube.datacube_axis import IntDatacubeAxis
from ..datacube.tensor_index_tree import TensorIndexTree
from ..datacube.transformations.datacube_cyclic.datacube_cyclic import (
    DatacubeAxisCyclic,
)
from .engine import Engine


class PointInPolygonSlicer(Engine):
    resolves_axes_jointly = True

    def __init__(self, points):
        self.points = points
        self._points = {point: i for i, point in enumerate(self.points)}
        self.points_array = np.asarray(self.points, dtype=np.float64).reshape(-1, 2)

    def find_point_index(self, point):
        index = self._points[point]
        return index

    # method to slice polygon against quadtree
    def extract(self, datacube, polytopes):
        # need to find the points to extract within the polytopes (polygons here in 2D)
        request = TensorIndexTree()
        extracted_points = []
        for polytope in polytopes:
            assert len(polytope._axes) == 2
            extracted_points.extend(self.extract_single(datacube, polytope))

        # what data format do we return extracted points as? Append those points to the index tree?

        # NOTE: for now, we return the indices of the points in the point cloud, instead of lat/lon
        for point in extracted_points:
            # append each found leaf to the tree
            idx = self.find_point_index(point)
            values_axis = IntDatacubeAxis()
            values_axis.name = "values"
            result = point.item
            # TODO: make finding the axes objects nicer?
            exists, child, _ = request.create_child(values_axis, idx, [])
            child.result = result

        return request

    def extract_single(self, datacube, polytope):
        # extract a single polygon

        # need to find points of the datacube contained within the polytope
        # We do this by intersecting the datacube point cloud quad tree with the polytope here
        if polytope.method == "nearest":
            # Point shapes queried with method="nearest" carry raw query points rather
            # than a polygon hull: resolve them with a brute-force k-nearest search,
            # the same approach used by the quadtree slicer.
            found_points = []
            for query in polytope.points:
                found_points.extend(self._nearest_points(query, polytope.k))
            return found_points
        if len(polytope.points) == 1:
            # A single-vertex "polygon" is really a Point shape querying an exact
            # location, not a real polygon: a containment test needs at least 3
            # vertices, so resolve this as an exact coordinate match instead.
            qx, qy = polytope.points[0]
            return [p for p in self.points if p[0] == qx and p[1] == qy]
        polytope_points = [tuple(point) for point in polytope.points]
        found_points = extract_point_in_poly(self.points, polytope_points)
        return found_points

    def _nearest_points(self, query, k):
        dists = np.sum((self.points_array - np.asarray(query)) ** 2, axis=1)
        k = min(k, len(dists))
        nearest = np.argpartition(dists, k - 1)[:k]
        nearest = nearest[np.argsort(dists[nearest])]
        return [self.points[i] for i in nearest.tolist()]

    def _build_branch(self, ax, node, datacube, next_nodes, api):
        for polytope in node["unsliced_polytopes"]:
            if ax.name in polytope._axes:
                # here, first check if the axis is an unsliceable axis and directly build node if it is

                # NOTE: here, we only have sliceable children, since the unsliceable children are handled by the
                # hullslicer engine? IS THIS TRUE?
                self._build_sliceable_child(polytope, ax, node, datacube, next_nodes, api)
                # TODO: what does this function actually return and what should it return?
                # It just modifies the next_nodes?
        del node["unsliced_polytopes"]

    def _build_sliceable_child(self, polytope, ax, node, datacube, next_nodes, api):
        lon_ax = datacube._axes["longitude"]

        # Split across the cyclic seam when needed. Nearest queries work on raw points
        # directly, so skip the polygon seam-splitting for them.
        sub_polytopes = [polytope]
        if lon_ax.is_cyclic and polytope.method != "nearest":
            for t in lon_ax.transformations:
                if isinstance(t, DatacubeAxisCyclic):
                    sub_polytopes = t.split_polytope_at_boundary(polytope, "longitude", lon_ax)
                    break

        # Gather unique points (dedup by (lat, lon) tuple).
        seen = {}  # (lat, lon) -> global index
        for sub_poly in sub_polytopes:
            for point in self.extract_single(datacube, sub_poly):
                key = (point[0], point[1])
                if key not in seen:
                    seen[key] = self.find_point_index(point)

        if len(seen) == 0:
            node.remove_branch()

        lat_ax = ax
        for (lat_val, lon_val), value in seen.items():
            exists, child, _ = node.create_child(lat_ax, lat_val, [])
            exists, grand_child, _ = child.create_child(lon_ax, lon_val, [])
            grand_child.indexes = [value]
            grand_child["unsliced_polytopes"] = copy(node["unsliced_polytopes"])
            grand_child["unsliced_polytopes"].remove(polytope)
