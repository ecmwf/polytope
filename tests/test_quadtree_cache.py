from types import SimpleNamespace

from polytope_feature.engine.quadtree_slicer import QuadTreeSlicer, _quadtree_cache
from polytope_feature.polytope import Polytope


class TestQuadTreeCache:
    def setup_method(self, method):
        # The cache is a module-level singleton shared across the whole process (see
        # polytope_feature/utility/cache.py), so make sure each test starts from a
        # clean slate regardless of test ordering / other tests touching it.
        _quadtree_cache.clear()
        _quadtree_cache.enabled = False

    teardown_method = setup_method

    def test_disabled_by_default(self):
        """No cache_key/cache_enabled given -> identical behaviour to before caching existed."""
        points = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)]
        s1 = QuadTreeSlicer(points)
        s2 = QuadTreeSlicer(points)
        assert s1.quad_tree is not s2.quad_tree
        assert len(_quadtree_cache) == 0

    def test_same_key_reuses_quadtree(self):
        points = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]
        s1 = QuadTreeSlicer(points, cache_key="grid-A", cache_enabled=True)
        s2 = QuadTreeSlicer(points, cache_key="grid-A", cache_enabled=True)
        assert s1.quad_tree is s2.quad_tree
        assert s1.points_array is s2.points_array
        assert len(_quadtree_cache) == 1

    def test_different_key_builds_separately(self):
        points = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]
        s1 = QuadTreeSlicer(points, cache_key="grid-A", cache_enabled=True)
        s2 = QuadTreeSlicer(points, cache_key="grid-B", cache_enabled=True)
        assert s1.quad_tree is not s2.quad_tree
        assert len(_quadtree_cache) == 2

    def test_cache_result_is_still_correct(self):
        """A cached quadtree answers queries identically to a freshly built one."""
        points = [(0.0, 0.0), (10.0, 10.0), (-10.0, 10.0), (10.0, -10.0), (5.0, 5.0)]
        s1 = QuadTreeSlicer(points, cache_key="grid-correctness", cache_enabled=True)
        s2 = QuadTreeSlicer(points, cache_key="grid-correctness", cache_enabled=True)
        assert s1.quad_tree.nearest_neighbor((5.1, 5.1)) == s2.quad_tree.nearest_neighbor((5.1, 5.1))

    def test_polytope_create_engines_wires_cache_key_and_flag(self):
        """Two Polytope instances targeting the same grid (same md5 hash) and
        opting into caching should share the underlying quadtree; the default
        (cache_quadtrees=False) should not."""
        points = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]

        def build(cache_quadtrees, md5):
            fake_polytope = SimpleNamespace(
                engine_options={"latitude": "quadtree", "longitude": "quadtree"},
                cache_quadtrees=cache_quadtrees,
                datacube=SimpleNamespace(grid_md5_hash=md5, find_point_cloud=lambda: points),
            )
            return Polytope.create_engines(fake_polytope)["quadtree"]

        s1 = build(cache_quadtrees=True, md5="grid-hash-A")
        s2 = build(cache_quadtrees=True, md5="grid-hash-A")
        assert s1.quad_tree is s2.quad_tree

        s3 = build(cache_quadtrees=True, md5="grid-hash-B")
        assert s3.quad_tree is not s1.quad_tree

        _quadtree_cache.clear()
        _quadtree_cache.enabled = False
        s4 = build(cache_quadtrees=False, md5="grid-hash-A")
        s5 = build(cache_quadtrees=False, md5="grid-hash-A")
        assert s4.quad_tree is not s5.quad_tree
