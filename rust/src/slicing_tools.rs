use std::error::Error;
use geo::{LineString, Polygon, point, ConvexHull, CoordsIter};
use std::fmt;

/// Point-in-polygon test, inclusive of the boundary: a point lying exactly on an edge
/// (or vertex) of the polygon counts as "contained".
///
/// This reproduces the original "vertical extent" semantics (find where the polygon
/// boundary crosses the vertical line through `point`, then check `point`'s y value
/// lies within that closed interval) but finds those boundary crossings by walking
/// consecutive polygon *edges* - O(n) in the number of vertices - rather than the
/// previous implementation, which tested every vertex above the line against every
/// vertex below it (O(n^2)), treating the polygon as an unordered point set.
pub fn is_contained_in(point: [f64; 2], polygon_points: &[[f64; 2]]) -> bool {
    let (min_y, max_y) = _slice_2d_vertical_extents(polygon_points, point[0]);
    point[1] >= min_y && point[1] <= max_y
}

fn _slice_2d_vertical_extents(polygon_points: &[[f64; 2]], val: f64) -> (f64, f64) {
    let intersects = _find_intersects(polygon_points, 0, val);
    intersects.iter().fold(
        (f64::INFINITY, f64::NEG_INFINITY),
        |(min, max), &[_x, y]| (min.min(y), max.max(y)),
    )
}

/// Find all points where the polygon boundary crosses (or touches) the plane
/// `axis == value`, walking consecutive edges only (O(n) in the number of vertices).
fn _find_intersects(ring: &[[f64; 2]], axis: usize, value: f64) -> Vec<[f64; 2]> {
    let n = ring.len();
    let mut intersects = Vec::new();
    if n < 2 {
        return intersects;
    }
    for i in 0..n {
        let a = ring[i];
        let b = ring[(i + 1) % n];
        let (av, bv) = (a[axis], b[axis]);

        // Vertex lies exactly on the plane.
        if av == value {
            intersects.push(a);
        }

        // Edge crosses the plane (strictly, so we don't double-count vertices already
        // handled above).
        if (av < value && bv > value) || (av > value && bv < value) {
            let t = (value - av) / (bv - av);
            intersects.push([a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])]);
        }
    }
    intersects
}

fn polygon_extents(polytope_points: &[[f64; 2]], slice_axis_idx: usize) -> (f64, f64) {
    polytope_points.iter().fold(
        (f64::INFINITY, f64::NEG_INFINITY),
        |(min, max), polytope_point| {
            let value = polytope_point[slice_axis_idx];
            (min.min(value), max.max(value))
        },
    )
}

/// Clip an ordered convex polygon ring against the half-plane `axis <= value`,
/// returning (left_ring, right_ring) each still in boundary order (no re-ordering /
/// convex-hull recomputation needed afterwards).
///
/// This walks the ring edge by edge (consecutive vertex pairs only) which is O(n) in
/// the number of vertices - as opposed to the previous implementation, which tested
/// *every* vertex above the plane against *every* vertex below it (O(n^2)), and then
/// had to run a full convex-hull reconstruction on the result because the partitioned
/// points were no longer in boundary order. Because clipping a convex polygon with a
/// half-plane always yields another convex polygon, and because this routine emits
/// vertices while walking the ring in order, the output ring is already correctly
/// ordered and convex - no hull step required.
fn clip_in_two(ring: &[[f64; 2]], value: f64, axis: usize) -> (Vec<[f64; 2]>, Vec<[f64; 2]>) {
    let n = ring.len();
    let mut left = Vec::with_capacity(n + 2);
    let mut right = Vec::with_capacity(n + 2);

    for i in 0..n {
        let curr = ring[i];
        let prev = ring[(i + n - 1) % n];

        let prev_in = prev[axis] <= value;
        let curr_in = curr[axis] <= value;

        if prev_in != curr_in {
            // Edge crosses the slicing plane: compute and emit the intersection point
            // to both sides before the current vertex.
            let denom = curr[axis] - prev[axis];
            let t = (value - prev[axis]) / denom;
            let intersect = [prev[0] + t * (curr[0] - prev[0]), prev[1] + t * (curr[1] - prev[1])];
            left.push(intersect);
            right.push(intersect);
        }

        if curr_in {
            left.push(curr);
        } else {
            right.push(curr);
        }
    }

    (left, right)
}

pub fn slice_in_two(
    polytope_points: Option<&Vec<[f64; 2]>>,
    value: f64,
    slice_axis_idx: usize,
) -> Result<(Option<Vec<[f64; 2]>>, Option<Vec<[f64; 2]>>), QhullError> {
    let polytope_points = match polytope_points {
        Some(p) if !p.is_empty() => p,
        _ => return Ok((None, None)),
    };

    // Calculate extents once
    let (x_lower, x_upper) = polygon_extents(polytope_points, slice_axis_idx);

    // Fast-path: no intersection with slicing plane
    if x_upper <= value {
        return Ok((Some(polytope_points.clone()), None));
    } else if value < x_lower {
        return Ok((None, Some(polytope_points.clone())));
    }

    let (left_points, right_points) = clip_in_two(polytope_points, value, slice_axis_idx);

    let left_polygon = if left_points.len() >= 3 { Some(left_points) } else { None };
    let right_polygon = if right_points.len() >= 3 { Some(right_points) } else { None };

    Ok((left_polygon, right_polygon))
}

fn vec_to_polygon(coords: &Vec<[f64; 2]>) -> Polygon {
    let closed_coords = close_ring(coords);
    let linestring: LineString = closed_coords
        .into_iter()
        .map(|[x, y]| point!(x: x, y: y))
        .collect();
    Polygon::new(linestring, vec![])
}

fn close_ring(coords: &Vec<[f64; 2]>) -> Vec<[f64; 2]> {
    let mut closed = coords.clone();
    if let (Some(first), Some(last)) = (coords.first(), coords.last()) {
        if first != last {
            closed.push(*first);
        }
    }
    closed
}

/// Compute the convex hull of an arbitrary (possibly unordered) point set and return it
/// as an ordered ring (no duplicated closing vertex).
///
/// This is only needed *once*, at the very start of a polygon query
/// (`QuadTree::query_polygon`), to turn whatever vertex order the caller supplied into a
/// proper ordered convex ring. From that point on, `slice_in_two`/`clip_in_two`
/// preserve both convexity and ordering through every recursive split, so there is no
/// need to recompute the hull again at every quadtree level (as the previous
/// implementation did, once per slice - i.e. up to 3 times per tree node visited).
pub fn convex_hull_order(points: &Vec<[f64; 2]>) -> Vec<[f64; 2]> {
    let poly = vec_to_polygon(points);
    let hull = poly.convex_hull();

    let exterior_coords = hull.exterior().coords_iter().collect::<Vec<_>>();

    // exterior_coords is closed, so remove the last point (duplicate of first)
    if exterior_coords.len() <= 1 {
        return Vec::new();
    }
    exterior_coords[..exterior_coords.len() - 1]
        .iter()
        .map(|c| [c.x, c.y])
        .collect()
}

#[derive(Debug)]
pub enum QhullError {
    FlatError,
    OtherError(String),
}

impl fmt::Display for QhullError {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        match self {
            QhullError::FlatError => write!(f, "QHull error: flat or invalid geometry"),
            QhullError::OtherError(msg) => write!(f, "QHull error: {}", msg),
        }
    }
}

impl Error for QhullError {}
