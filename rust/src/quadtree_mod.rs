#![allow(dead_code)]

use pyo3::prelude::*;   // Do not use * for importing here

use std::error::Error;
use pyo3::exceptions::PyRuntimeError;

// TODO: look at rust built in arena

use crate::slicing_tools::{convex_hull_order, is_contained_in, slice_in_two};
use crate::distance::{dist2, box_dist2};

use std::collections::BinaryHeap;
use ordered_float::OrderedFloat;



#[derive(Debug)]
#[derive(Clone)]
#[pyclass(skip_from_py_object)]
pub struct QuadTreeNode {
    points: Option<Vec<usize>>,
    children: Vec<usize>,

    #[pyo3(get, set)]
    center: (f64, f64),
    size: (f64, f64),
    depth: i32,
}

impl QuadTreeNode {
    fn sizeof(&self) -> usize {
        let mut size = size_of::<Self>(); // Base struct size
        if let Some(points) = &self.points {
            let points_size: usize = points.len() * size_of::<usize>();
            size += points_size;
        }
        let children_size = self.children.len() * size_of::<usize>();
        size += children_size;
        size
    }
}


#[derive(Debug)]
#[pyclass]
pub struct QuadTree {
    nodes: Vec<QuadTreeNode>,
    points: Vec<(f64, f64)>,
}

#[pymethods]
impl QuadTree {
    #[new]
    fn new() -> Self {
        QuadTree {
            nodes: Vec::new(),
            points: Vec::new(),
        }
    }


    fn k_nearest_neighbor(&self, query: (f64, f64), k: usize) -> Option<Vec<usize>> {
        if self.nodes.is_empty() {
            return None;
        }
        // Max-heap of (dist², idx): top = farthest of the k current candidates.
        // Using a max-heap lets us prune by the k-th nearest distance and replace
        // the farthest candidate when a closer point is found.
        let mut heap = BinaryHeap::<(OrderedFloat<f64>, usize)>::new();
        self.knn_search(0, query, k, &mut heap, &self.points);

        // into_sorted_vec() returns ascending order (nearest first) for a max-heap.
        let results: Vec<usize> = heap.into_sorted_vec()
            .into_iter()
            .map(|(OrderedFloat(_d2), idx)| idx)
            .collect();

        Some(results)
    }

    fn nearest_neighbor(&self, query: (f64, f64)) -> Option<usize> {
        if self.nodes.is_empty() {
            return None;
        }
        let mut best_idx = None;
        let mut best_dist2 = f64::INFINITY;
        self.nn_search(0, query, &mut best_idx, &mut best_dist2, &self.points);
        best_idx
    }

    /// The points the tree was built from, in insertion order (their position is their index).
    fn points(&self) -> Vec<(f64, f64)> {
        self.points.clone()
    }

    fn sizeof(&self) -> usize {
        let mut size = size_of::<Self>();
        let nodes_size: usize = self.nodes.len() * size_of::<QuadTreeNode>();
        size += nodes_size;
        for (_i, node) in self.nodes.iter().enumerate() {
            let node_size = node.sizeof();
            size += node_size;
        }
        size
    }

    fn build_point_tree(&mut self, points: Vec<(f64, f64)>) {
        if points.is_empty() {
            return;
        }
        // Compute a tight bounding box so the root node covers only the actual
        // data extent rather than the entire globe.  This ensures useful pruning
        // starts at the very first level of the tree.
        let mut min_x = points[0].0;
        let mut max_x = points[0].0;
        let mut min_y = points[0].1;
        let mut max_y = points[0].1;
        for &(x, y) in &points {
            if x < min_x { min_x = x; }
            if x > max_x { max_x = x; }
            if y < min_y { min_y = y; }
            if y > max_y { max_y = y; }
        }
        let cx = (min_x + max_x) * 0.5;
        let cy = (min_y + max_y) * 0.5;
        // Add a tiny epsilon so boundary points are strictly inside the root.
        let sx = (max_x - min_x) * 0.5 + 1e-9;
        let sy = (max_y - min_y) * 0.5 + 1e-9;

        self.create_node((cx, cy), (sx, sy), 0);
        points.iter().enumerate().for_each(|(index, _p)| {
            self.insert(index, 0, &points);
        });
        self.points = points;
    }


    fn query_polygon(&self, node_idx: usize, mut polygon_points: Option<Vec<(f64, f64)>>)  -> PyResult<Vec<usize>> {
        // A plain `Vec` (rather than a `HashSet`) is correct here, not just faster: the
        // quadtree's insertion routes every point into exactly one leaf (mutually
        // exclusive quadrant partition, see `insert_into_children`), and this traversal
        // visits each leaf/subtree at most once, so the same point index can never be
        // pushed twice. Avoiding the hashing/probing cost of a `HashSet` matters because
        // once the quadtree itself is cached (its one-time build cost amortised away),
        // this traversal plus the final Rust->Python collection conversion is what
        // dominates the time of a query.
        let mut results: Vec<usize> = Vec::new();

        // Normalize the caller-supplied vertices into an ordered convex ring *once* up
        // front. `slice_in_two` preserves both convexity and vertex ordering through
        // every recursive split, so this single hull computation is all that's needed
        // for the whole query - the previous implementation recomputed a convex hull at
        // every slice (up to 3 times per tree node visited), which was pure overhead.
        let mut processed_polygon_points: Option<Vec<[f64; 2]>> = polygon_points
            .take()
            .map(|pts| pts.into_iter().map(|(x, y)| [x, y]).collect())
            .map(|pts: Vec<[f64; 2]>| if pts.len() >= 3 { convex_hull_order(&pts) } else { pts });

        let query_result: Result<(), Box<dyn Error>> = self._query_polygon(node_idx, processed_polygon_points.as_mut(), &mut results);

        query_result.map_err(|e| PyErr::new::<PyRuntimeError, _>(e.to_string()))?;

        Ok(results)
    }

    fn get_center(&self, index: usize) -> PyResult<(f64, f64)> {
        let nodes = &self.nodes;
        nodes.get(index).map(|n| n.center).ok_or_else(|| {
            pyo3::exceptions::PyIndexError::new_err("Invalid node index")
        })
    }

    fn quadrant_rectangle_points(&self, node_idx: usize) -> PyResult<Vec<[f64; 2]>> {
        let (cx, cy) = self.get_center(node_idx)?;
        let (sx, sy) = self.get_size(node_idx)?; 
    
        Ok(vec![
            [cx - sx, cy - sy],
            [cx - sx, cy + sy],
            [cx + sx, cy - sy],
            [cx + sx, cy + sy],
        ])
    }

    fn node_bbox_points(&self, node_idx: usize) -> PyResult<([f64; 2], [f64; 2])> {
        let (cx, cy) = self.get_center(node_idx)?;
        let (sx, sy) = self.get_size(node_idx)?;
        Ok((
            [cx - sx, cy - sy], // min corner
            [cx + sx, cy + sy], // max corner
        ))
    }

    fn find_nodes_in(&self, node_idx: usize) -> Vec<usize> {
        let mut results = Vec::new();
        self.collect_points(&mut results, node_idx);
        results
    }

    fn get_children_idxs(&self, index: usize) -> Vec<usize> {
        self.nodes.get(index).map_or_else(Vec::new, |node| node.children.to_vec())
    }

    fn get_point_idxs(&self, node_idx: usize) -> Vec<usize> {
        self.nodes.get(node_idx)
            .and_then(|n| n.points.as_ref()) // Get points if node exists
            .map_or_else(Vec::new, |points| points.iter().map(|p| *p).collect())
    }

}


impl QuadTree {

    const MAX: usize = 3;
    const MAX_DEPTH: i32 = 20;

    fn knn_search(
        &self,
        node_idx: usize,
        query: (f64, f64),
        k: usize,
        heap: &mut BinaryHeap<(OrderedFloat<f64>, usize)>, // max-heap: top = farthest of k candidates
        quadtree_points: &Vec<(f64, f64)>,
    ) {
        let node = &self.nodes[node_idx];

        // Threshold = distance to k-th nearest known point (farthest in the heap).
        // Any node whose closest possible point is >= this distance can be skipped.
        let prune_dist2 = if heap.len() < k {
            f64::INFINITY
        } else {
            heap.peek().unwrap().0.into_inner() // max dist² in heap = k-th nearest
        };

        if box_dist2(node.center, node.size, query) >= prune_dist2 {
            return;
        }

        // Leaf: check every point in this node.
        if let Some(point_indices) = &node.points {
            for &pi in point_indices {
                let p = quadtree_points[pi];
                let d2 = dist2(p, query);
                if heap.len() < k {
                    heap.push((OrderedFloat(d2), pi));
                } else if d2 < heap.peek().unwrap().0.into_inner() {
                    // Replace the current farthest candidate with this closer point.
                    heap.pop();
                    heap.push((OrderedFloat(d2), pi));
                }
            }
            return;
        }

        // Internal node: visit children closest-first so we tighten the bound
        // early and prune more aggressively on subsequent children.
        let children: Vec<usize> = node.children.to_vec();
        let mut children_by_dist: Vec<(f64, usize)> = children.iter()
            .map(|&ci| {
                let cn = &self.nodes[ci];
                (box_dist2(cn.center, cn.size, query), ci)
            })
            .collect();
        children_by_dist.sort_unstable_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

        for (_, child_idx) in children_by_dist {
            self.knn_search(child_idx, query, k, heap, quadtree_points);
        }
    }

    fn nn_search(
        &self,
        node_idx: usize,
        query: (f64, f64),
        best_idx: &mut Option<usize>,
        best_dist2: &mut f64,
        quadtree_points: &Vec<(f64, f64)>
    ) {
        let node = &self.nodes[node_idx];

        // Prune: node cannot improve on the current best.
        if box_dist2(node.center, node.size, query) >= *best_dist2 {
            return;
        }

        // Leaf: check every point.
        if let Some(point_indices) = &node.points {
            for &pi in point_indices {
                let p = quadtree_points[pi];
                let d2 = dist2(p, query);
                if d2 < *best_dist2 {
                    *best_dist2 = d2;
                    *best_idx = Some(pi);
                }
            }
            return;
        }

        // Internal node: visit children closest-first so the bound tightens fast.
        let children: Vec<usize> = node.children.to_vec();
        let mut children_by_dist: Vec<(f64, usize)> = children.iter()
            .map(|&ci| {
                let cn = &self.nodes[ci];
                (box_dist2(cn.center, cn.size, query), ci)
            })
            .collect();
        children_by_dist.sort_unstable_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

        for (_, child_idx) in children_by_dist {
            self.nn_search(child_idx, query, best_idx, best_dist2, quadtree_points);
        }
    }

    fn convert_polygon(&self, points: Option<Vec<(f64, f64)>>) -> Option<Vec<[f64; 2]>> {
        points.map(|pts| pts.into_iter().map(|(x, y)| [x, y]).collect())
    }

    fn create_node(&mut self, center: (f64, f64), size: (f64, f64), depth: i32) -> usize {
        let nodes = &mut self.nodes;
        let index = nodes.len();
        nodes.push(QuadTreeNode {
            points: None,
            children: Vec::new(),
            center,
            size,
            depth,
        });
        index
    }

    fn get_depth(&self, index: usize) -> i32 {
        let nodes = &self.nodes;
        nodes.get(index).map(|n| n.depth).expect("Index exists in QuadTree arena")
    }

    fn get_points_length(&self, index: usize) -> usize{
        let nodes = &self.nodes;
        if let Some(n) = nodes.get(index) {
            let point_count = n.points.as_ref().map_or(0, |v| v.len());
            point_count
        } else {
            panic!("Index exists in QuadTree arena");
        }
    }

    fn get_size(&self, index: usize) -> PyResult<(f64, f64)> {
        let nodes = &self.nodes;
        nodes.get(index).map(|n| n.size).ok_or_else(|| {
            pyo3::exceptions::PyIndexError::new_err("Invalid node index")
        })
    }

    fn add_point_to_node(&mut self, index: usize, point_idx: usize) {
        if let Some(n) = self.nodes.get_mut(index) {
            // If the node already has points, check for duplicates
            if let Some(ref mut points) = n.points {
                if !points.iter().any(|pt| *pt == point_idx) {
                    points.push(point_idx);
                }
            } 
            // If there are no points yet, initialize the vector
            else {
                n.points = Some(vec![point_idx]);
            }
        }
    }
    
    fn insert(&mut self, pt_index: usize, node_idx: usize, pts_ref: &Vec<(f64, f64)>) {
        if self.nodes[node_idx].children.is_empty() {
            self.add_point_to_node(node_idx, pt_index);
            let points_len = self.get_points_length(node_idx);
            let depth = self.get_depth(node_idx);
    
            if points_len > Self::MAX && depth < Self::MAX_DEPTH {
                self.split(node_idx, pts_ref);
                // TODO: here, can remove the points attribute of the node with node_idx
                self.nodes[node_idx].points = None;
            }
        } else {
            self.insert_into_children(pt_index, node_idx, pts_ref);
        }
    }


    fn insert_into_children(&mut self, pt_index: usize, node_idx: usize, pts_ref: &Vec<(f64, f64)>) {
        let (x,y) = pts_ref.get(pt_index).unwrap();
        let (cx, cy) = self.get_center(node_idx).unwrap();
        let child_idxs = self.get_children_idxs(node_idx);

        // NOTE: this must be a mutually exclusive partition of the plane into exactly one
        // quadrant per point. Using independent `<=`/`>=` checks on both axes (as before)
        // would insert any point lying exactly on a split line into two (or even all four,
        // for a point at the exact center) quadrants. `query_polygon` now relies on this
        // exclusivity to collect results in a plain `Vec` instead of a `HashSet` (no
        // duplicate index could ever occur), and it also breaks `k_nearest_neighbor`: the
        // same point index could then be pushed into the k-heap multiple times, wasting
        // heap slots and silently dropping the true k-th nearest neighbour from the result.
        if *x <= cx {
            if *y <= cy {
                self.insert(pt_index, child_idxs[0], pts_ref);
            } else {
                self.insert(pt_index, child_idxs[1], pts_ref);
            }
        } else {
            if *y <= cy {
                self.insert(pt_index, child_idxs[2], pts_ref);
            } else {
                self.insert(pt_index, child_idxs[3], pts_ref);
            }
        }
    }

    fn add_child(&mut self, node_idx: usize, center: (f64, f64), size: (f64, f64), depth: i32) {
        let child_idx = self.create_node( center, size, depth);
        if let Some(n) = self.nodes.get_mut(node_idx) {
            n.children.push(child_idx);
        }
    }

    fn split(&mut self, node_idx: usize, pts_ref: &Vec<(f64, f64)>) {
        let (w, h) = self.get_size(node_idx).unwrap();
        let (x_center, y_center) = self.get_center(node_idx).unwrap();
        let node_depth = self.get_depth(node_idx);

        let (hx, hy) = (w * 0.5, h * 0.5);
    
        let new_centers = [
            (x_center - hx, y_center - hy),
            (x_center - hx, y_center + hy),
            (x_center + hx, y_center - hy),
            (x_center + hx, y_center + hy),
        ];
    
        // Add children
        for &center in &new_centers {
            self.add_child(node_idx, center, (hx, hy), node_depth + 1);
        }
    
        // Minimize locking scope
        let points = self.nodes.get_mut(node_idx).and_then(|n| n.points.take());
    
        // Process points outside the lock
        if let Some(points) = points {
            for node in points {
                self.insert_into_children(node, node_idx, pts_ref);
            }
        }
    }

    fn collect_points(&self, results: &mut Vec<usize>, node_idx: usize) {
        let mut stack = vec![node_idx];

        while let Some(current_node_idx) = stack.pop() {
            if let Some(node) = self.nodes.get(current_node_idx) {
                if let Some(points) = &node.points {
                    results.extend(points.iter()); // more concise and efficient
                }

                // Add children to the stack
                for &child_idx in self.get_children_idxs(current_node_idx).iter() {
                    stack.push(child_idx);
                }
            }
        }
    }

    fn get_node_items(&self, node_idx: usize) -> Vec<usize> {
        let nodes = &self.nodes;
        nodes.get(node_idx)
            .and_then(|n| n.points.as_ref()) // Get `points` only if node exists
            .map_or_else(Vec::new, |points| points.iter().map(|p| *p).collect())
    }

    fn _query_polygon(
        &self,
        node_idx: usize,
        polygon_points: Option<&mut Vec<[f64; 2]>>,
        results: &mut Vec<usize>,
    ) -> Result<(), Box<dyn std::error::Error>> {
        if let Some(points) = polygon_points {

            let (node_min, node_max) = self.node_bbox_points(node_idx)?;
            let (poly_min, poly_max) = polygon_bbox(points);

            // Fast path 1: this node's bounding box doesn't overlap the query polygon's
            // bounding box at all, so nothing in this subtree (however large) can match.
            // Skip entirely without touching `slice_in_two`. This is the main win for
            // large-region queries: most of the tree is pruned by a handful of float
            // comparisons instead of being sliced level by level.
            if poly_max[0] < node_min[0]
                || poly_min[0] > node_max[0]
                || poly_max[1] < node_min[1]
                || poly_min[1] > node_max[1]
            {
                return Ok(());
            }

            // Fast path 2: this node's rectangle is entirely covered by the query polygon.
            // We test this cheaply by checking that all 4 corners of the rectangle lie
            // inside the polygon: the polygon here is always convex (by construction, see
            // `slice_in_two`), and a convex polygon is the intersection of half-planes, so
            // if every corner of the rectangle satisfies every half-plane, the whole
            // rectangle (the convex hull of its corners) does too. When this holds we can
            // grab the entire subtree in one shot instead of recursing with `slice_in_two`
            // all the way down to the leaves.
            let quadrant_points = self.quadrant_rectangle_points(node_idx)?;
            if quadrant_points
                .iter()
                .all(|&[x, y]| is_contained_in([x, y], points))
            {
                results.extend(self.find_nodes_in(node_idx));
                return Ok(());
            }

            let children_idxs = self.get_children_idxs(node_idx);
            if !children_idxs.is_empty() {
                let quadtree_center = self.get_center(node_idx)?;

                let (left_polygon, right_polygon) = slice_in_two(Some(points), quadtree_center.0, 0)?;
                let (q1_polygon, q2_polygon) = slice_in_two(left_polygon.as_ref(), quadtree_center.1, 1)?;
                let (q3_polygon, q4_polygon) = slice_in_two(right_polygon.as_ref(), quadtree_center.1, 1)?;

                if let Some(mut poly) = q1_polygon {
                    self._query_polygon(children_idxs[0], Some(poly.as_mut()), results)?;
                }
                if let Some(mut poly) = q2_polygon {
                    self._query_polygon(children_idxs[1], Some(poly.as_mut()), results)?;
                }
                if let Some(mut poly) = q3_polygon {
                    self._query_polygon(children_idxs[2], Some(poly.as_mut()), results)?;
                }
                if let Some(mut poly) = q4_polygon {
                    self._query_polygon(children_idxs[3], Some(poly.as_mut()), results)?;
                }
            } else {
                let filtered_nodes: Vec<usize> = self
                    .get_point_idxs(node_idx)
                    .into_iter()
                    .filter(|&node| {
                        let (x, y) = self.points[node];
                        is_contained_in([x, y], &points)
                    })
                    .collect();
                results.extend(filtered_nodes);
            }
        }
        Ok(())
    }
}

fn polygon_bbox(points: &[[f64; 2]]) -> ([f64; 2], [f64; 2]) {
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for &[x, y] in points {
        if x < min_x { min_x = x; }
        if x > max_x { max_x = x; }
        if y < min_y { min_y = y; }
        if y > max_y { max_y = y; }
    }
    ([min_x, min_y], [max_x, max_y])
}
