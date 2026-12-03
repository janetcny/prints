#!/usr/bin/env python3
"""Convert a multi-color AMS .3mf file into a color-separated No-AMS .3mf file."""

import argparse
import io
import json
import math
import tempfile
import os
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict

import numpy as np

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_3MF_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"

MODEL_HEADER = """\
<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US"\
 xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"\
 xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"\
 xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"\
 requiredextensions="p">
"""

STALE_PREFIXES = (
    "3D/Objects/",
    "3D/_rels/",
    "3D/3dmodel.model",
    "Metadata/model_settings.config",
    "Metadata/cut_information.xml",
    "Metadata/filament_sequence.json",
)


def positive_float(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def nonnegative_float(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return number


def bed_dimensions(value):
    try:
        width, depth = value.lower().split("x")
        return positive_float(width), positive_float(depth)
    except (ValueError, argparse.ArgumentTypeError):
        raise argparse.ArgumentTypeError("bed size must be positive WxD, e.g. 256x256") from None


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Convert AMS .3mf to No-AMS .3mf")
    p.add_argument("input", help="Input AMS .3mf file")
    p.add_argument("-o", "--output", help="Output .3mf file (default: {input}_NoAMS.3mf)")
    p.add_argument("--no-close", action="store_true",
                   help="Skip hole closing (output open surface patches)")
    p.add_argument("--no-cavity", action="store_true",
                   help="Use flat centroid caps instead of depth-offset cavities")
    p.add_argument("--depth", type=positive_float, default=1.0,
                   help="Cavity/plug depth in mm (default: 1.0)")
    p.add_argument("--clearance", type=nonnegative_float, default=0.15,
                   help="Plug-to-cavity clearance gap in mm (default: 0.15)")
    p.add_argument("--snap", type=nonnegative_float, default=0.15,
                   help="Snap ridge interference in mm (default: 0.15)")
    p.add_argument("--no-snap", action="store_true",
                   help="Disable snap ridge (equivalent to --snap 0)")
    p.add_argument("--peg-radius", type=positive_float, default=1.5,
                   help="Cylinder peg radius in mm (default: 1.5)")
    p.add_argument("--peg-length", type=positive_float, default=3.0,
                   help="Cylinder peg length in mm (default: 3.0)")
    p.add_argument("--peg", action="store_true",
                   help="Enable cylinder peg connectors (off by default)")
    p.add_argument("--no-peg", action="store_true",
                   help="Disable cylinder peg connectors (default)")
    p.add_argument("--smooth", type=int, default=20,
                   help="FFT harmonics to keep for boundary smoothing (default: 20, lower=smoother, 0=off)")
    p.add_argument("--no-smooth", action="store_true",
                   help="Disable boundary loop smoothing")
    p.add_argument("--min-peg-perimeter", type=nonnegative_float, default=30.0,
                   help="Skip peg/hole on loops with perimeter below this (mm, default: 30)")
    p.add_argument("--no-peg-ext", type=int, nargs="+", default=[],
                   help="Extruder numbers to exclude from peg/hole generation")
    p.add_argument("--taper", type=nonnegative_float, default=20.0,
                   help="Taper angle in degrees for cavity/plug walls (default: 20.0, wider at opening)")
    p.add_argument("--min-wall", type=positive_float, default=0.8,
                   help="Minimum wall thickness in mm between cavity and body surface (default: 0.8)")
    p.add_argument("--slide-mode", choices=["auto", "normal", "uniform"], default="auto",
                   help="Slide direction: auto (adaptive per-loop), normal (per-vertex), uniform (per-loop mean)")
    p.add_argument("--min-component", type=int, default=50,
                   help="Minimum triangle count for a component to become a separate part (default: 50)")
    p.add_argument("--no-auto-split", action="store_true",
                   help="Disable automatic protrusion detection and splitting on body mesh")
    p.add_argument("--no-orient", action="store_true",
                   help="Disable automatic print orientation optimization")
    p.add_argument("--bed-size", type=bed_dimensions, default="256x256",
                   help="Build plate size in mm as WxD (default: 256x256)")
    args = p.parse_args(argv)
    if args.min_component < 1 or args.smooth < 0 or args.taper >= 90:
        p.error("min-component must be >= 1, smooth >= 0, and taper < 90 degrees")
    return args


def die(msg):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def new_uuid():
    return str(uuid.uuid4())


def xml_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def decode_paint_color(value, default_extruder=1):
    if value is None:
        return (default_extruder, False)
    try:
        val = int(value, 16)
    except ValueError:
        return (default_extruder, True)
    if val == 4:
        return (1, False)
    if val == 8:
        return (2, False)
    if val >= 12 and val % 16 == 12 and val <= 252:
        return ((val - 12) // 16 + 3, False)
    return (default_extruder, True)


def validate_input(zf):
    names = zf.namelist()
    if "3D/3dmodel.model" not in names:
        die("Not a valid .3mf file: missing 3D/3dmodel.model")


def read_source_model(zf):
    with zf.open("3D/3dmodel.model") as f:
        tree = ET.parse(f)
    root = tree.getroot()
    if root.get("unit", "millimeter") != "millimeter":
        die("Only millimeter input models are supported")

    metadata_lines = []
    for meta in root.findall(f"{{{NS_CORE}}}metadata"):
        name = meta.get("name", "")
        text = meta.text or ""
        metadata_lines.append(f' <metadata name="{xml_escape(name)}">{xml_escape(text)}</metadata>')

    resources = root.find(f"{{{NS_CORE}}}resources")
    objects = resources.findall(f"{{{NS_CORE}}}object") if resources is not None else []

    build = root.find(f"{{{NS_CORE}}}build")
    items = build.findall(f"{{{NS_CORE}}}item") if build is not None else []

    if len(items) == 0:
        die("No <item> found in <build> section")
    if len(items) > 1:
        die(f"Multi-object input not supported ({len(items)} items found). "
            "File may already be split into parts.")

    item = items[0]
    build_transform = item.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0")

    try:
        transform_values = [float(x) for x in build_transform.split()]
    except ValueError:
        die("Invalid build transform")
    if len(transform_values) != 12 or not all(math.isfinite(x) for x in transform_values):
        die("Build transform must contain 12 finite numbers")
    if not np.allclose(transform_values[:9], [1,0,0,0,1,0,0,0,1], rtol=0, atol=1e-9):
        die("Only identity rotation/scale with optional build translation is supported")
    target_objectid = item.get("objectid")
    mesh_model_path = None
    mesh_object_id = target_objectid

    for obj in objects:
        if obj.get("id") == target_objectid:
            comps = obj.find(f"{{{NS_CORE}}}components")
            if comps is not None:
                components = comps.findall(f"{{{NS_CORE}}}component")
                if len(components) != 1:
                    die("Only one mesh component is supported")
                comp = components[0]
                if comp is not None:
                    if comp.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0") != "1 0 0 0 1 0 0 0 1 0 0 0":
                        die("Non-identity component transforms are not supported")
                    mesh_object_id = comp.get("objectid")
                    if not mesh_object_id:
                        die("Component is missing objectid")
                    path = comp.get(f"{{{NS_PROD}}}path", "")
                    if path.startswith("/"):
                        path = path[1:]
                    mesh_model_path = path
            mesh_el = obj.find(f"{{{NS_CORE}}}mesh")
            if mesh_el is not None:
                mesh_model_path = "3D/3dmodel.model"
            break

    if not mesh_model_path:
        die(f"Could not find mesh for object id={target_objectid}")

    if mesh_model_path not in zf.namelist():
        die(f"Referenced model file not found in archive: {mesh_model_path}")

    return mesh_model_path, build_transform, "\n".join(metadata_lines), mesh_object_id


def read_default_extruder(zf):
    if "Metadata/model_settings.config" not in zf.namelist():
        return 1
    with zf.open("Metadata/model_settings.config") as f:
        tree = ET.parse(f)
    root = tree.getroot()
    for obj in root.findall("object"):
        for meta in obj.findall("metadata"):
            if meta.get("key") == "extruder":
                try:
                    return int(meta.get("value", "1"))
                except ValueError:
                    return 1
    return 1


def parse_mesh(zf, path, object_id=None):
    with zf.open(path) as source:
        root = ET.parse(source).getroot()
    if root.get("unit", "millimeter") != "millimeter":
        die("Only millimeter input models are supported, including external models")
    resources = root.find(f"{{{NS_CORE}}}resources")
    objects = resources.findall(f"{{{NS_CORE}}}object") if resources is not None else []
    if object_id is not None:
        objects = [obj for obj in objects if obj.get("id") == object_id]
    if len(objects) != 1:
        die(f"Expected one referenced mesh object (objectid={object_id})")
    meshes = objects[0].findall(f"{{{NS_CORE}}}mesh")
    if len(meshes) != 1:
        die("Referenced object must contain exactly one mesh")
    mesh = meshes[0]
    vertices = []
    triangles = []
    for vertex in mesh.findall(f"{{{NS_CORE}}}vertices/{{{NS_CORE}}}vertex"):
        coordinates = tuple(vertex.get(axis) for axis in ("x", "y", "z"))
        if any(value is None for value in coordinates):
            die("Vertex must have x, y, and z attributes")
        vertices.append(coordinates)
    for triangle in mesh.findall(f"{{{NS_CORE}}}triangles/{{{NS_CORE}}}triangle"):
        indices = tuple(triangle.get(axis) for axis in ("v1", "v2", "v3"))
        if any(value is None for value in indices):
            die("Triangle must have v1, v2, and v3 attributes")
        a, b, c = map(int, indices)
        triangles.append((a, b, c, triangle.get("paint_color")))
    if not vertices or not triangles:
        die("Mesh must contain vertices and triangles")
    coordinates = np.asarray(vertices, dtype=float)
    if not np.isfinite(coordinates).all():
        die("Vertex coordinates must be finite")
    for a, b, c, _ in triangles:
        if min(a, b, c) < 0 or max(a, b, c) >= len(vertices):
            die("Triangle vertex index is out of range")
        if len({a, b, c}) != 3 or np.linalg.norm(np.cross(coordinates[b] - coordinates[a], coordinates[c] - coordinates[a])) == 0:
            die("Degenerate triangle in input mesh")
    return vertices, triangles


def group_by_extruder(triangles, default_extruder):
    groups = defaultdict(list)
    boundary_count = 0
    no_paint_count = 0

    for i, (v1, v2, v3, pc) in enumerate(triangles):
        ext, is_boundary = decode_paint_color(pc, default_extruder)
        if is_boundary:
            boundary_count += 1
        if pc is None:
            no_paint_count += 1
        groups[ext].append(i)

    return groups, boundary_count, no_paint_count


def compute_vertex_normals(vertices, triangles):
    n_verts = len(vertices)
    n_tris = len(triangles)
    verts_np = np.array([[float(x), float(y), float(z)] for x, y, z in vertices],
                        dtype=np.float64)
    tris_np = np.array([(v1, v2, v3) for v1, v2, v3, _ in triangles], dtype=np.int32)

    v0 = verts_np[tris_np[:, 0]]
    v1 = verts_np[tris_np[:, 1]]
    v2 = verts_np[tris_np[:, 2]]
    face_normals = np.cross(v1 - v0, v2 - v0)

    vertex_normals = np.zeros((n_verts, 3), dtype=np.float64)
    for axis in range(3):
        np.add.at(vertex_normals[:, axis], tris_np[:, 0], face_normals[:, axis])
        np.add.at(vertex_normals[:, axis], tris_np[:, 1], face_normals[:, axis])
        np.add.at(vertex_normals[:, axis], tris_np[:, 2], face_normals[:, axis])

    norms = np.linalg.norm(vertex_normals, axis=1, keepdims=True)
    norms = np.maximum(norms, 1e-12)
    vertex_normals /= norms
    return vertex_normals


def build_submeshes(vertices, triangles, groups, normals=None):
    submeshes = {}
    for ext in sorted(groups):
        tri_indices = groups[ext]
        vert_set = set()
        for i in tri_indices:
            v1, v2, v3, _ = triangles[i]
            vert_set.add(v1)
            vert_set.add(v2)
            vert_set.add(v3)

        sorted_verts = sorted(vert_set)
        old_to_new = {old: new for new, old in enumerate(sorted_verts)}

        new_verts = [vertices[old] for old in sorted_verts]
        new_tris = []
        for i in tri_indices:
            v1, v2, v3, _ = triangles[i]
            new_tris.append((old_to_new[v1], old_to_new[v2], old_to_new[v3]))

        sub = {
            "verts": new_verts,
            "tris": new_tris,
            "face_count": len(new_tris),
        }
        if normals is not None:
            sub["normals"] = np.array([normals[old] for old in sorted_verts],
                                      dtype=np.float64)
        submeshes[ext] = sub

    return submeshes


def cut_mesh_by_plane(submesh, plane_point, plane_normal):
    verts = list(submesh["verts"])
    tris = submesh["tris"]
    has_normals = "normals" in submesh
    if has_normals:
        nrm = submesh["normals"]

    positions = np.array([[float(x), float(y), float(z)]
                          for x, y, z in verts], dtype=np.float64)
    plane_point = np.asarray(plane_point, dtype=np.float64)
    plane_normal = np.asarray(plane_normal, dtype=np.float64)
    plane_normal = plane_normal / np.linalg.norm(plane_normal)

    signed_dist = (positions - plane_point) @ plane_normal

    edge_cache = {}
    new_dists = []
    new_normals = []

    def split_edge(va, vb):
        key = (min(va, vb), max(va, vb))
        if key in edge_cache:
            return edge_cache[key]
        da = signed_dist[va] if va < len(signed_dist) else new_dists[va - len(signed_dist)]
        db = signed_dist[vb] if vb < len(signed_dist) else new_dists[vb - len(signed_dist)]
        t = da / (da - db)
        new_pos = positions[va] * (1 - t) + positions[vb] * t
        new_idx = len(verts)
        verts.append((str(new_pos[0]), str(new_pos[1]), str(new_pos[2])))
        new_dists.append(0.0)

        if has_normals:
            new_n = nrm[va] * (1 - t) + nrm[vb] * t
            nn = np.linalg.norm(new_n)
            if nn > 1e-12:
                new_n /= nn
            new_normals.append(new_n)

        edge_cache[key] = new_idx
        return new_idx

    above_tris = []
    below_tris = []

    for v0, v1, v2 in tris:
        d = (signed_dist[v0] >= 0, signed_dist[v1] >= 0, signed_dist[v2] >= 0)
        n_above = sum(d)

        if n_above == 3:
            above_tris.append((v0, v1, v2))
        elif n_above == 0:
            below_tris.append((v0, v1, v2))
        elif n_above == 1:
            if d[0]:
                alone, pair0, pair1 = v0, v1, v2
            elif d[1]:
                alone, pair0, pair1 = v1, v2, v0
            else:
                alone, pair0, pair1 = v2, v0, v1
            m0 = split_edge(alone, pair0)
            m1 = split_edge(alone, pair1)
            above_tris.append((alone, m0, m1))
            below_tris.append((m0, pair0, pair1))
            below_tris.append((m0, pair1, m1))
        else:
            if not d[0]:
                alone, pair0, pair1 = v0, v1, v2
            elif not d[1]:
                alone, pair0, pair1 = v1, v2, v0
            else:
                alone, pair0, pair1 = v2, v0, v1
            m0 = split_edge(alone, pair0)
            m1 = split_edge(alone, pair1)
            below_tris.append((alone, m0, m1))
            above_tris.append((m0, pair0, pair1))
            above_tris.append((m0, pair1, m1))

    def make_submesh(tri_list):
        vert_set = set()
        for a, b, c in tri_list:
            vert_set.add(a)
            vert_set.add(b)
            vert_set.add(c)
        sorted_v = sorted(vert_set)
        old_to_new = {old: new for new, old in enumerate(sorted_v)}
        new_verts = [verts[old] for old in sorted_v]
        new_tris = [(old_to_new[a], old_to_new[b], old_to_new[c])
                    for a, b, c in tri_list]
        sub = {"verts": new_verts, "tris": new_tris,
               "face_count": len(new_tris)}
        if has_normals:
            all_nrm = np.vstack([nrm, np.array(new_normals)]) \
                if new_normals else nrm
            sub["normals"] = all_nrm[sorted_v]
        return sub

    return make_submesh(above_tris), make_submesh(below_tris)


def cut_mesh_by_vertex_labels(submesh, is_group_a):
    """Split mesh into two parts along the boundary defined by per-vertex
    boolean labels.  Triangles that span the boundary are subdivided and
    new vertices are placed at edge midpoints.
    is_group_a: boolean array of length n_verts (True = group A).
    Returns (group_a_submesh, group_b_submesh)."""
    verts = list(submesh["verts"])
    tris = submesh["tris"]
    has_normals = "normals" in submesh
    if has_normals:
        nrm = submesh["normals"]

    edge_cache = {}
    new_normals = []

    def split_edge(va, vb):
        key = (min(va, vb), max(va, vb))
        if key in edge_cache:
            return edge_cache[key]
        pa = np.array([float(c) for c in verts[va]], dtype=np.float64)
        pb = np.array([float(c) for c in verts[vb]], dtype=np.float64)
        mid = (pa + pb) * 0.5
        new_idx = len(verts)
        verts.append((str(mid[0]), str(mid[1]), str(mid[2])))
        if has_normals:
            new_n = (nrm[va] + nrm[vb]) * 0.5
            nn = np.linalg.norm(new_n)
            if nn > 1e-12:
                new_n /= nn
            new_normals.append(new_n)
        edge_cache[key] = new_idx
        return new_idx

    a_tris = []
    b_tris = []

    for v0, v1, v2 in tris:
        d = (bool(is_group_a[v0]), bool(is_group_a[v1]), bool(is_group_a[v2]))
        n_a = sum(d)

        if n_a == 3:
            a_tris.append((v0, v1, v2))
        elif n_a == 0:
            b_tris.append((v0, v1, v2))
        elif n_a == 1:
            if d[0]:
                alone, pair0, pair1 = v0, v1, v2
            elif d[1]:
                alone, pair0, pair1 = v1, v2, v0
            else:
                alone, pair0, pair1 = v2, v0, v1
            m0 = split_edge(alone, pair0)
            m1 = split_edge(alone, pair1)
            a_tris.append((alone, m0, m1))
            b_tris.append((m0, pair0, pair1))
            b_tris.append((m0, pair1, m1))
        else:
            if not d[0]:
                alone, pair0, pair1 = v0, v1, v2
            elif not d[1]:
                alone, pair0, pair1 = v1, v2, v0
            else:
                alone, pair0, pair1 = v2, v0, v1
            m0 = split_edge(alone, pair0)
            m1 = split_edge(alone, pair1)
            b_tris.append((alone, m0, m1))
            a_tris.append((m0, pair0, pair1))
            a_tris.append((m0, pair1, m1))

    def make_submesh(tri_list):
        vert_set = set()
        for a, b, c in tri_list:
            vert_set.add(a)
            vert_set.add(b)
            vert_set.add(c)
        sorted_v = sorted(vert_set)
        old_to_new = {old: new for new, old in enumerate(sorted_v)}
        new_verts = [verts[old] for old in sorted_v]
        new_tris = [(old_to_new[a], old_to_new[b], old_to_new[c])
                    for a, b, c in tri_list]
        sub = {"verts": new_verts, "tris": new_tris,
               "face_count": len(new_tris)}
        if has_normals:
            all_nrm = np.vstack([nrm, np.array(new_normals)]) \
                if new_normals else nrm
            sub["normals"] = all_nrm[sorted_v]
        return sub

    return make_submesh(a_tris), make_submesh(b_tris)


def find_and_separate_protrusions(submesh, min_component=50):
    """Detect protrusions by sweeping axis-aligned planes to find a seed,
    then computing geodesic distance from that seed and cutting at the
    wavefront-width minimum (the topological bottleneck / neck).
    Returns a list of submeshes (body first, then any protrusions found).
    Returns [submesh] unchanged if no protrusion is detected."""
    from collections import deque

    positions = np.array([[float(x), float(y), float(z)]
                          for x, y, z in submesh["verts"]], dtype=np.float64)
    tris = submesh["tris"]
    n_verts = len(positions)

    if len(tris) < min_component * 3:
        return [submesh]

    best = None

    for axis in range(3):
        vals = positions[:, axis]
        lo, hi = vals.min(), vals.max()
        span = hi - lo
        if span < 5.0:
            continue

        for frac in np.linspace(0.20, 0.80, 13):
            threshold = lo + frac * span
            above = vals > threshold

            parent = list(range(n_verts))

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            def union(a, b):
                a, b = find(a), find(b)
                if a != b:
                    parent[b] = a

            for v1, v2, v3 in tris:
                if above[v1] and above[v2] and above[v3]:
                    union(v1, v2)
                    union(v2, v3)

            comp_verts = defaultdict(set)
            comp_tris = defaultdict(int)
            for v1, v2, v3 in tris:
                if above[v1] and above[v2] and above[v3]:
                    r = find(v1)
                    comp_verts[r].update([v1, v2, v3])
                    comp_tris[r] += 1

            comps = sorted(comp_tris.items(), key=lambda x: x[1], reverse=True)
            if len(comps) < 2 or comps[1][1] < min_component:
                continue

            total = comps[0][1] + comps[1][1]
            minor_frac = comps[1][1] / total
            if minor_frac < 0.05 or minor_frac > 0.40:
                continue

            score = abs(minor_frac - 0.15)
            if best is None or score < best[0]:
                minor_root = comps[1][0]
                best = (score, comp_verts[minor_root],
                        comps[1][1], axis, threshold)

    if best is None:
        return [submesh]

    _, prot_seed, minor_size, axis, threshold = best

    adj = defaultdict(set)
    for v1, v2, v3 in tris:
        adj[v1].update([v2, v3])
        adj[v2].update([v1, v3])
        adj[v3].update([v1, v2])

    gdist = np.full(n_verts, -1, dtype=np.int32)
    q = deque()
    for v in prot_seed:
        gdist[v] = 0
        q.append(v)
    while q:
        v = q.popleft()
        for u in adj[v]:
            if gdist[u] < 0:
                gdist[u] = gdist[v] + 1
                q.append(u)

    max_d = int(gdist.max())
    wavefront = np.bincount(gdist[gdist >= 0], minlength=max_d + 1).astype(float)

    win = max(3, min(11, max_d // 20))
    kernel = np.ones(win) / win
    smoothed = np.convolve(wavefront, kernel, mode="same")

    skip = max(5, max_d // 20)
    search_end = max_d * 2 // 3

    if search_end <= skip + 10:
        return [submesh]

    running_min = float(smoothed[skip])
    running_min_idx = skip
    neck_dist = -1
    rise_ratio = 1.5

    for d in range(skip + 1, search_end):
        val = float(smoothed[d])
        if val < running_min:
            running_min = val
            running_min_idx = d
        elif running_min > 0 and val > rise_ratio * running_min:
            neck_dist = running_min_idx
            break

    if neck_dist < 0:
        return [submesh]

    prot_verts_count = int((gdist <= neck_dist).sum())
    prot_frac = prot_verts_count / n_verts
    if prot_frac < 0.03 or prot_frac > 0.45:
        return [submesh]

    post_peak = float(smoothed[neck_dist:min(neck_dist + 50, max_d)].max())
    neck_val = running_min

    is_prot = gdist <= neck_dist

    neck_verts_mask = gdist == neck_dist
    if neck_verts_mask.any() and is_prot.any():
        neck_pos = positions[neck_verts_mask]
        prot_pos = positions[is_prot]
        neck_diameter = float((neck_pos.max(axis=0) - neck_pos.min(axis=0)).max())
        prot_extent = float((prot_pos.max(axis=0) - prot_pos.min(axis=0)).max())
        if prot_extent > 0 and neck_diameter / prot_extent > 0.5:
            return [submesh]

    prot_tri_count = sum(1 for v1, v2, v3 in tris
                         if is_prot[v1] and is_prot[v2] and is_prot[v3])
    if prot_tri_count < min_component:
        return [submesh]

    prot_sub, body_sub = cut_mesh_by_vertex_labels(submesh, is_prot)

    print(f"  Protrusion: {'xyz'[axis]}={threshold:.1f} seed={minor_size} tris, "
          f"neck at geodesic dist={neck_dist} (wavefront {neck_val:.0f} -> {post_peak:.0f}), "
          f"body={len(body_sub['tris'])} / protrusion={len(prot_sub['tris'])} tris",
          file=sys.stderr)

    return [body_sub, prot_sub]


def detect_and_split_wraparound(submesh, angle_threshold=160.0):
    if "normals" not in submesh:
        return None
    loops = find_boundary_loops(submesh["tris"])
    if not loops:
        return None

    verts = submesh["verts"]
    normals = submesh["normals"]

    for loop in loops:
        if len(loop) < 6:
            continue
        loop_normals = normals[loop]
        mean_n = loop_normals.mean(axis=0)
        mn = np.linalg.norm(mean_n)
        if mn < 1e-12:
            continue
        mean_n /= mn
        dots = np.clip(np.einsum("ij,j->i", loop_normals, mean_n), -1.0, 1.0)
        max_dev = np.degrees(np.arccos(dots.min()))
        if max_dev >= angle_threshold / 2.0:
            positions = np.array([[float(c) for c in verts[v]] for v in loop],
                                 dtype=np.float64)
            centroid = positions.mean(axis=0)
            centered = positions - centroid
            _, _, vh = np.linalg.svd(centered, full_matrices=False)
            split_normal = vh[-1]
            all_positions = np.array([[float(c) for c in v] for v in verts],
                                     dtype=np.float64)
            mesh_centroid = all_positions.mean(axis=0)
            above, below = cut_mesh_by_plane(submesh, mesh_centroid, split_normal)
            if (above is not None and below is not None
                    and len(above["tris"]) > 10 and len(below["tris"]) > 10):
                return [above, below]
    return None


def split_components(submesh, min_triangles=4):
    tris = submesh["tris"]
    verts = submesh["verts"]
    n_verts = len(verts)
    has_normals = "normals" in submesh

    parent = list(range(n_verts))
    rank = [0] * n_verts

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        a, b = find(a), find(b)
        if a == b:
            return
        if rank[a] < rank[b]:
            a, b = b, a
        parent[b] = a
        if rank[a] == rank[b]:
            rank[a] += 1

    for v1, v2, v3 in tris:
        union(v1, v2)
        union(v2, v3)

    comp_tris = defaultdict(list)
    for i, (v1, v2, v3) in enumerate(tris):
        comp_tris[find(v1)].append(i)

    if len(comp_tris) <= 1:
        return [submesh]

    sorted_comps = sorted(comp_tris.values(), key=len, reverse=True)

    largest_extra_tris = []
    real_comps = [sorted_comps[0]]
    for comp in sorted_comps[1:]:
        if len(comp) < min_triangles:
            largest_extra_tris.extend(comp)
        else:
            real_comps.append(comp)

    if largest_extra_tris:
        real_comps[0] = real_comps[0] + largest_extra_tris

    if len(real_comps) <= 1:
        return [submesh]

    result = []
    for comp_tri_indices in real_comps:
        vert_set = set()
        for i in comp_tri_indices:
            v1, v2, v3 = tris[i]
            vert_set.add(v1)
            vert_set.add(v2)
            vert_set.add(v3)

        sorted_verts = sorted(vert_set)
        old_to_new = {old: new for new, old in enumerate(sorted_verts)}

        new_verts = [verts[old] for old in sorted_verts]
        new_tris = []
        for i in comp_tri_indices:
            v1, v2, v3 = tris[i]
            new_tris.append((old_to_new[v1], old_to_new[v2], old_to_new[v3]))

        sub = {
            "verts": new_verts,
            "tris": new_tris,
            "face_count": len(new_tris),
        }
        if has_normals:
            sub["normals"] = submesh["normals"][sorted_verts]
        result.append(sub)

    return result


def find_boundary_loops(tris):
    half_edges = set()
    for v1, v2, v3 in tris:
        half_edges.add((v1, v2))
        half_edges.add((v2, v3))
        half_edges.add((v3, v1))

    boundary = {(a, b) for (a, b) in half_edges if (b, a) not in half_edges}
    if not boundary:
        return []

    next_v = {}
    for a, b in boundary:
        if a in next_v:
            print(f"Warning: non-manifold boundary vertex {a}, skipping closure",
                  file=sys.stderr)
            return []
        next_v[a] = b

    visited = set()
    loops = []
    for start in next_v:
        if start in visited:
            continue
        loop = []
        v = start
        while v not in visited:
            visited.add(v)
            loop.append(v)
            v = next_v[v]
        if v != start:
            print(f"Warning: boundary chain did not close (start={start}), skipping",
                  file=sys.stderr)
            return []
        loops.append(loop)

    return loops


def close_submesh(submesh):
    loops = find_boundary_loops(submesh["tris"])
    if not loops:
        return 0

    verts = submesh["verts"]
    tris = submesh["tris"]
    added = 0

    for loop in loops:
        n = len(loop)
        cx = sum(float(verts[v][0]) for v in loop) / n
        cy = sum(float(verts[v][1]) for v in loop) / n
        cz = sum(float(verts[v][2]) for v in loop) / n

        c_idx = len(verts)
        verts.append((str(cx), str(cy), str(cz)))

        for i in range(n):
            a = loop[i]
            b = loop[(i + 1) % n]
            tris.append((b, a, c_idx))
            added += 1

    submesh["face_count"] = len(tris)
    return added


def compute_inward_directions(verts, normals, loop, uniform_normal=None):
    n = len(loop)
    positions = np.array([[float(c) for c in verts[v]] for v in loop], dtype=np.float64)
    centroid = positions.mean(axis=0)

    inward = {}
    for i, v in enumerate(loop):
        to_center = centroid - positions[i]
        n_dir = uniform_normal if uniform_normal is not None else normals[v]
        to_center -= np.dot(to_center, n_dir) * n_dir
        length = np.linalg.norm(to_center)
        if length > 1e-12:
            inward[v] = to_center / length
        else:
            inward[v] = np.zeros(3)
    return inward


def smooth_boundary(verts, loop, n_harmonics=20):
    """FFT low-pass filter: keep only the lowest n_harmonics frequency
    components of the boundary loop, discarding high-frequency jaggedness."""
    n = len(loop)
    if n < 6:
        return
    n_keep = max(3, min(n_harmonics, n // 2))
    positions = np.array([[float(c) for c in verts[v]] for v in loop],
                         dtype=np.float64)
    for dim in range(3):
        coeffs = np.fft.fft(positions[:, dim])
        mask = np.zeros(n, dtype=bool)
        mask[0] = True
        mask[1:n_keep + 1] = True
        mask[n - n_keep:] = True
        coeffs[~mask] = 0
        positions[:, dim] = np.fft.ifft(coeffs).real
    for i, v in enumerate(loop):
        verts[v] = (str(positions[i, 0]), str(positions[i, 1]),
                     str(positions[i, 2]))


def make_peg_cylinder(center, normal, radius, length, n_sides=12):
    up = normal
    if abs(up[2]) < 0.9:
        right = np.cross(up, np.array([0.0, 0.0, 1.0]))
    else:
        right = np.cross(up, np.array([1.0, 0.0, 0.0]))
    right /= np.linalg.norm(right)
    fwd = np.cross(right, up)
    fwd /= np.linalg.norm(fwd)

    tip_center = center - length * normal

    peg_verts = []
    for k in range(n_sides):
        angle = 2 * np.pi * k / n_sides
        offset = radius * (np.cos(angle) * right + np.sin(angle) * fwd)
        peg_verts.append(center + offset)
    for k in range(n_sides):
        angle = 2 * np.pi * k / n_sides
        offset = radius * (np.cos(angle) * right + np.sin(angle) * fwd)
        peg_verts.append(tip_center + offset)
    peg_verts.append(center)
    peg_verts.append(tip_center)

    base_center_idx = 2 * n_sides
    tip_center_idx = 2 * n_sides + 1

    peg_tris = []
    for k in range(n_sides):
        k_next = (k + 1) % n_sides
        peg_tris.append((k, k_next, base_center_idx))
        peg_tris.append((n_sides + k_next, n_sides + k, tip_center_idx))
        peg_tris.append((k_next, k, n_sides + k))
        peg_tris.append((k_next, n_sides + k, n_sides + k_next))

    return peg_verts, peg_tris


def compute_loop_perimeter(verts, loop):
    n = len(loop)
    perimeter = 0.0
    for i in range(n):
        a = np.array([float(c) for c in verts[loop[i]]], dtype=np.float64)
        b = np.array([float(c) for c in verts[loop[(i + 1) % n]]], dtype=np.float64)
        perimeter += np.linalg.norm(b - a)
    return perimeter


def make_hole_annular(verts, tris, off_keys, hole_center, avg_normal,
                      hole_radius, hole_depth, _append_vert, n_sides=12):
    n = len(off_keys)
    if n < 3:
        return 0

    up = avg_normal
    if abs(up[2]) < 0.9:
        right = np.cross(up, np.array([0.0, 0.0, 1.0]))
    else:
        right = np.cross(up, np.array([1.0, 0.0, 0.0]))
    right /= np.linalg.norm(right)
    fwd = np.cross(right, up)
    fwd /= np.linalg.norm(fwd)

    hole_ring = []
    for k in range(n_sides):
        angle = 2 * np.pi * k / n_sides
        pos = hole_center + hole_radius * (np.cos(angle) * right + np.sin(angle) * fwd)
        hole_ring.append(_append_vert(pos, avg_normal))

    bottom_center_pos = hole_center - hole_depth * avg_normal
    bottom_ring = []
    for k in range(n_sides):
        angle = 2 * np.pi * k / n_sides
        pos = bottom_center_pos + hole_radius * (np.cos(angle) * right + np.sin(angle) * fwd)
        bottom_ring.append(_append_vert(pos, avg_normal))
    bottom_center_idx = _append_vert(bottom_center_pos, avg_normal)

    boundary_angles = []
    for k in off_keys:
        pos = np.array([float(c) for c in verts[k]], dtype=np.float64)
        d = pos - hole_center
        boundary_angles.append(np.arctan2(np.dot(d, fwd), np.dot(d, right)))

    total_turn = 0.0
    for i in range(n):
        diff = boundary_angles[(i + 1) % n] - boundary_angles[i]
        diff = (diff + np.pi) % (2 * np.pi) - np.pi
        total_turn += diff
    ccw = total_turn > 0

    ring_angles = []
    for j in range(n_sides):
        if ccw:
            ring_angles.append(2 * np.pi * j / n_sides)
        else:
            ring_angles.append(-2 * np.pi * j / n_sides)

    assignments = []
    for ba in boundary_angles:
        best = 0
        best_diff = float('inf')
        for j in range(n_sides):
            diff = abs((ba - ring_angles[j] + np.pi) % (2 * np.pi) - np.pi)
            if diff < best_diff:
                best_diff = diff
                best = j
        assignments.append(best)

    added = 0

    for i in range(n):
        j = assignments[i]
        j_next = assignments[(i + 1) % n]
        a = off_keys[i]
        b = off_keys[(i + 1) % n]

        tris.append((b, a, hole_ring[j]))
        added += 1

        if j != j_next:
            steps = (j_next - j) % n_sides
            cur = j
            for _ in range(steps):
                nxt = (cur + 1) % n_sides
                tris.append((b, hole_ring[cur], hole_ring[nxt]))
                added += 1
                cur = nxt

    for k in range(n_sides):
        k_next = (k + 1) % n_sides
        tris.append((hole_ring[k_next], hole_ring[k], bottom_ring[k]))
        tris.append((hole_ring[k_next], bottom_ring[k], bottom_ring[k_next]))
        added += 2

    for k in range(n_sides):
        k_next = (k + 1) % n_sides
        tris.append((bottom_ring[k_next], bottom_ring[k], bottom_center_idx))
        added += 1

    return added


def close_with_depth(submesh, depth, clearance=0.0, snap=0.0,
                     peg_radius=0.0, peg_length=0.0, smooth_harmonics=0,
                     plug_clearance=0.0, min_peg_perimeter=0.0,
                     taper_deg=0.0, depth_limits=None, min_wall=0.0,
                     slide_mode="auto"):
    loops = find_boundary_loops(submesh["tris"])
    if not loops:
        return 0, {}, (0, 0), []

    verts = submesh["verts"]
    tris = submesh["tris"]
    normals = submesh["normals"]
    added = 0
    n_original_verts = len(verts)
    safe_depths = {}
    slide_uniform_count = 0
    slide_pervertex_count = 0
    loop_records = []

    def _append_vert(pos, normal_vec):
        nonlocal normals
        idx = len(verts)
        verts.append((str(pos[0]), str(pos[1]), str(pos[2])))
        normals = np.vstack([normals, normal_vec.reshape(1, 3)])
        return idx

    for loop in loops:
        n = len(loop)
        has_clearance = clearance > 0
        has_snap = snap > 0 and has_clearance
        has_peg = peg_radius > 0 and peg_length > 0
        is_plug = has_clearance

        if smooth_harmonics > 0:
            smooth_boundary(verts, loop, n_harmonics=smooth_harmonics)
            # Also smooth normals along the loop so offset/ridge directions are clean
            loop_nrms = normals[loop]
            n_keep = max(3, min(smooth_harmonics, n // 2))
            for dim in range(3):
                coeffs = np.fft.fft(loop_nrms[:, dim])
                mask = np.zeros(n, dtype=bool)
                mask[0] = True
                mask[1:n_keep + 1] = True
                mask[n - n_keep:] = True
                coeffs[~mask] = 0
                loop_nrms[:, dim] = np.fft.ifft(coeffs).real
            # Re-normalize
            nrm_lens = np.linalg.norm(loop_nrms, axis=1, keepdims=True)
            nrm_lens[nrm_lens < 1e-12] = 1.0
            loop_nrms /= nrm_lens
            normals[loop] = loop_nrms

        # Compute cap normal from boundary fan (uniform depth direction → flat bottom)
        positions = np.array([[float(c) for c in verts[v]] for v in loop],
                             dtype=np.float64)
        centroid = positions.mean(axis=0)
        cap_normal = np.zeros(3)
        for gi in range(n):
            pa = positions[gi]
            pb = positions[(gi + 1) % n]
            cap_normal += np.cross(pa - pb, centroid - pb)
        fn = np.linalg.norm(cap_normal)
        if fn > 1e-12:
            cap_normal /= fn
        else:
            cap_normal = np.array([0.0, 0.0, 1.0])

        # Orient cap_normal outward: point from submesh centroid toward boundary
        mesh_centroid = np.mean(
            [[float(c) for c in verts[v]] for v in range(n_original_verts)],
            axis=0)
        outward_hint = centroid - mesh_centroid
        if np.dot(cap_normal, outward_hint) < 0:
            cap_normal = -cap_normal

        loop_normals = normals[loop]
        mean_normal = loop_normals.mean(axis=0)
        mn_norm = np.linalg.norm(mean_normal)
        if mn_norm > 1e-12:
            mean_normal /= mn_norm
        else:
            mean_normal = cap_normal

        if slide_mode == "auto":
            dots = np.clip(np.einsum("ij,j->i", loop_normals, mean_normal),
                           -1.0, 1.0)
            max_dev_deg = np.degrees(np.arccos(dots.min()))
            threshold_deg = 45.0 * np.sqrt(0.5 / max(depth, 0.1))
            loop_uniform = max_dev_deg < threshold_deg
        elif slide_mode == "uniform":
            loop_uniform = True
            max_dev_deg = 0.0
            threshold_deg = 0.0
        else:
            loop_uniform = False
            max_dev_deg = 0.0
            threshold_deg = 0.0

        if loop_uniform:
            inward = compute_inward_directions(verts, normals, loop,
                                               uniform_normal=cap_normal)
            slide_uniform_count += 1
        else:
            inward = compute_inward_directions(verts, normals, loop)
            slide_pervertex_count += 1

        taper_shrink = depth * np.tan(np.radians(taper_deg)) if taper_deg > 0 else 0.0
        loop_depth = depth

        # Apply body-computed depth limits to matching plug loops
        if depth_limits and clearance > 0:
            centroid_key = tuple(np.round(centroid, 1))
            for bk, bd in depth_limits.items():
                if np.linalg.norm(np.array(bk) - np.array(centroid_key)) < 2.0:
                    loop_depth = min(loop_depth, bd)
                    taper_shrink = loop_depth * np.tan(np.radians(taper_deg)) \
                        if taper_deg > 0 else 0.0
                    break

        # Safety check 1: skip deep cavity if boundary is too small
        min_radius = min(
            np.linalg.norm(positions[i] - centroid)
            for i in range(n))
        if min_radius < loop_depth + taper_shrink:
            c_idx = _append_vert(centroid, cap_normal)
            for i in range(n):
                a = loop[i]
                b = loop[(i + 1) % n]
                tris.append((b, a, c_idx))
                added += 1
            loop_records.append({
                "centroid": centroid, "cap_normal": cap_normal,
                "depth": 0.0, "is_body": (clearance == 0), "perimeter": 0.0,
            })
            continue

        # Safety check 2 (body only): verify offset ring stays inside body
        if clearance == 0:
            all_pos = np.array(
                [[float(c) for c in verts[v]] for v in range(n_original_verts)],
                dtype=np.float64)
            bb_margin = loop_depth + 3.0
            bb_lo = positions.min(axis=0) - bb_margin
            bb_hi = positions.max(axis=0) + bb_margin
            near_mask = np.all((all_pos >= bb_lo) & (all_pos <= bb_hi), axis=1)
            nearby = all_pos[near_mask]
            if len(nearby) > 10:
                nearby_proj = (nearby - centroid) @ cap_normal
                nearby_tang = nearby - centroid - np.outer(nearby_proj, cap_normal)
                nearby_r = np.linalg.norm(nearby_tang, axis=1)
                proj_v = (positions - centroid) @ cap_normal
                tang_v = positions - centroid - np.outer(proj_v, cap_normal)
                radial_v = np.linalg.norm(tang_v, axis=1)

                up_ref = np.array([0.0, 0.0, 1.0])
                right_ref = np.cross(up_ref, cap_normal)
                rl = np.linalg.norm(right_ref)
                if rl < 1e-6:
                    up_ref = np.array([1.0, 0.0, 0.0])
                    right_ref = np.cross(up_ref, cap_normal)
                    rl = np.linalg.norm(right_ref)
                right_ref /= rl
                fwd_ref = np.cross(cap_normal, right_ref)
                nearby_angle = np.arctan2(nearby_tang @ fwd_ref,
                                          nearby_tang @ right_ref)
                bnd_angle = np.arctan2(tang_v @ fwd_ref,
                                       tang_v @ right_ref)
                angle_win = np.radians(20)

                while loop_depth > 0.3:
                    ts = loop_depth * np.tan(np.radians(taper_deg)) \
                        if taper_deg > 0 else 0.0
                    protrudes = False
                    for i in range(n):
                        off_d = proj_v[i] - loop_depth
                        off_r = radial_v[i] - ts
                        if off_r < 0.5:
                            continue
                        d_win = max(1.0, loop_depth * 0.3)
                        d_mask = (nearby_proj >= off_d - d_win) & \
                                 (nearby_proj <= off_d + d_win)
                        a_diff = np.abs(nearby_angle - bnd_angle[i])
                        a_diff = np.minimum(a_diff, 2 * np.pi - a_diff)
                        a_mask = a_diff < angle_win
                        combined = d_mask & a_mask
                        if combined.sum() < 1:
                            continue
                        body_r = nearby_r[combined].max()
                        if off_r > body_r:
                            protrudes = True
                            break
                    if not protrudes:
                        break
                    loop_depth -= 0.1
                else:
                    c_idx = _append_vert(centroid, cap_normal)
                    for i in range(n):
                        a = loop[i]
                        b = loop[(i + 1) % n]
                        tris.append((b, a, c_idx))
                        added += 1
                    loop_records.append({
                        "centroid": centroid, "cap_normal": cap_normal,
                        "depth": 0.0, "is_body": True, "perimeter": 0.0,
                    })
                    continue
                if loop_depth < depth:
                    taper_shrink = loop_depth * np.tan(np.radians(taper_deg)) \
                        if taper_deg > 0 else 0.0

        if clearance == 0 and loop_depth < depth:
            centroid_key = tuple(np.round(centroid, 1))
            safe_depths[centroid_key] = loop_depth

        # Precompute per-vertex wall insets
        wall_insets = {}
        if min_wall > 0:
            for i_v, v in enumerate(loop):
                alignment = abs(np.dot(cap_normal, normals[v]))
                wall_insets[v] = min_wall * (1.0 - alignment)
            # For body: clamp insets so lip doesn't get too close to opposite surface
            if clearance == 0 and len(nearby) > 0:
                for i_v, v in enumerate(loop):
                    wi = wall_insets[v]
                    if wi < 0.01:
                        continue
                    pos = positions[i_v]
                    lip_pos = pos + wi * inward[v]
                    dists = np.linalg.norm(nearby - lip_pos, axis=1)
                    nearest_dist = dists.min()
                    if nearest_dist < min_wall:
                        wall_insets[v] = max(0.0, wi - (min_wall - nearest_dist))

        cl_map = {}
        ridge_map = {}
        offset_map = {}
        lip_map = {}

        for i_v, v in enumerate(loop):
            pos = np.array([float(c) for c in verts[v]], dtype=np.float64)
            wall_inset = wall_insets.get(v, 0.0)

            if has_clearance:
                cl_pos = pos + (clearance + wall_inset) * inward[v]
                cl_map[v] = _append_vert(cl_pos, cap_normal)

                off_pos = cl_pos - loop_depth * cap_normal + taper_shrink * inward[v]
                offset_map[v] = _append_vert(off_pos, cap_normal)

                if has_snap:
                    ridge_pos = cl_pos * 0.3 + off_pos * 0.7 - snap * inward[v]
                    ridge_map[v] = _append_vert(ridge_pos, cap_normal)
            else:
                if wall_inset > 0.01:
                    lip_pos = pos + wall_inset * inward[v]
                    lip_map[v] = _append_vert(lip_pos, cap_normal)
                off_pos = pos + wall_inset * inward[v] - loop_depth * cap_normal \
                    + taper_shrink * inward[v]
                offset_map[v] = _append_vert(off_pos, cap_normal)

        for i in range(n):
            a = loop[i]
            b = loop[(i + 1) % n]
            a_off = offset_map[a]
            b_off = offset_map[b]

            if has_clearance:
                a_cl = cl_map[a]
                b_cl = cl_map[b]

                tris.append((b, a, a_cl))
                tris.append((b, a_cl, b_cl))
                added += 2

                if has_snap:
                    a_r = ridge_map[a]
                    b_r = ridge_map[b]
                    tris.append((b_cl, a_cl, a_r))
                    tris.append((b_cl, a_r, b_r))
                    tris.append((b_r, a_r, a_off))
                    tris.append((b_r, a_off, b_off))
                    added += 4
                else:
                    tris.append((b_cl, a_cl, a_off))
                    tris.append((b_cl, a_off, b_off))
                    added += 2
            else:
                a_has_lip = a in lip_map
                b_has_lip = b in lip_map
                if a_has_lip or b_has_lip:
                    a_lip = lip_map[a] if a_has_lip else a
                    b_lip = lip_map[b] if b_has_lip else b
                    # A lip may collapse at just one endpoint. Do not emit a
                    # repeated-index triangle when that endpoint stays put.
                    if a_has_lip:
                        tris.append((b, a, a_lip))
                        added += 1
                    if b_has_lip:
                        tris.append((b, a_lip, b_lip))
                        added += 1
                    tris.append((b_lip, a_lip, a_off))
                    tris.append((b_lip, a_off, b_off))
                    added += 2
                else:
                    tris.append((b, a, a_off))
                    tris.append((b, a_off, b_off))
                    added += 2

        off_keys = [offset_map[v] for v in loop]
        cap_center = np.mean(
            [[float(c) for c in verts[k]] for k in off_keys], axis=0)

        min_dist = min(
            np.linalg.norm(np.array([float(c) for c in verts[k]]) - cap_center)
            for k in off_keys
        )
        peg_fits = has_peg and min_dist > 2.0 * peg_radius

        perimeter = compute_loop_perimeter(verts, loop)
        peg_needed = peg_fits and perimeter >= min_peg_perimeter

        is_body = not is_plug

        if is_body and peg_needed and plug_clearance > 0:
            inward_body = compute_inward_directions(verts, normals, loop)
            inward_shift = np.mean(
                [plug_clearance * inward_body[v] for v in loop], axis=0)
            hole_center = cap_center + inward_shift
            hole_radius = peg_radius + plug_clearance
            added += make_hole_annular(
                verts, tris, off_keys, hole_center, cap_normal,
                hole_radius, peg_length, _append_vert)
        elif is_body and peg_needed:
            hole_center = cap_center
            hole_radius = peg_radius + 0.15
            added += make_hole_annular(
                verts, tris, off_keys, hole_center, cap_normal,
                hole_radius, peg_length, _append_vert)
        else:
            c_idx = _append_vert(cap_center, cap_normal)
            for i in range(n):
                a = loop[i]
                b = loop[(i + 1) % n]
                tris.append((offset_map[b], offset_map[a], c_idx))
                added += 1

        if is_plug and peg_needed:
            peg_verts, peg_tris = make_peg_cylinder(
                cap_center, cap_normal, peg_radius, peg_length)
            base_idx = len(verts)
            for pv in peg_verts:
                _append_vert(pv, cap_normal)
            for pv1, pv2, pv3 in peg_tris:
                tris.append((base_idx + pv1, base_idx + pv2, base_idx + pv3))
                added += 1

        loop_records.append({
            "centroid": centroid,
            "cap_normal": cap_normal,
            "depth": loop_depth,
            "is_body": (clearance == 0),
            "perimeter": perimeter,
        })

    submesh["normals"] = normals
    submesh["face_count"] = len(tris)
    return added, safe_depths, (slide_uniform_count, slide_pervertex_count), loop_records


def compute_part_bbox(submesh):
    positions = np.array([[float(c) for c in v] for v in submesh["verts"]],
                         dtype=np.float64)
    return positions.min(axis=0), positions.max(axis=0)


def check_insertion_blocked(plug_a_bbox, plug_a_normal, plug_b_bbox):
    a_min, a_max = plug_a_bbox
    b_min, b_max = plug_b_bbox
    insertion = -plug_a_normal
    extent = np.max(a_max - a_min) + np.max(b_max - b_min) + 50.0
    swept_min = np.minimum(a_min, a_min + insertion * extent)
    swept_max = np.maximum(a_max, a_max + insertion * extent)
    return np.all(swept_min <= b_max) and np.all(swept_max >= b_min)


def compute_assembly_order(submeshes, loop_records, default_extruder):
    body_loops = [lr for lr in loop_records if lr["is_body"] and lr["depth"] > 0]
    plug_loops = [lr for lr in loop_records if not lr["is_body"] and lr["depth"] > 0]

    plug_keys = set()
    for pl in plug_loops:
        for bl in body_loops:
            dist = np.linalg.norm(pl["centroid"] - bl["centroid"])
            if dist < 3.0:
                plug_keys.add(pl["part_key"])
                break

    if len(plug_keys) < 2:
        order = {}
        body_keys = [k for k in submeshes if k[0] == default_extruder]
        step = 1
        for bk in sorted(body_keys):
            order[bk] = step
            step += 1
        for pk in sorted(plug_keys):
            order[pk] = step
            step += 1
        for k in sorted(submeshes):
            if k not in order:
                order[k] = step
                step += 1
        return order, {}

    plug_bboxes = {}
    plug_normals = {}
    for pk in plug_keys:
        plug_bboxes[pk] = compute_part_bbox(submeshes[pk])
        normals_for_key = [lr["cap_normal"] for lr in plug_loops
                           if lr["part_key"] == pk]
        if normals_for_key:
            plug_normals[pk] = normals_for_key[0]

    prereqs = {k: set() for k in plug_keys}
    for a in plug_keys:
        if a not in plug_normals:
            continue
        for b in plug_keys:
            if a == b:
                continue
            if check_insertion_blocked(plug_bboxes[a], plug_normals[a],
                                       plug_bboxes[b]):
                prereqs[a].add(b)

    ordered = []
    visited = set()
    remaining = set(plug_keys)
    while remaining:
        ready = [k for k in remaining if prereqs[k] <= visited]
        if not ready:
            print("Warning: assembly order cycle detected, breaking arbitrarily",
                  file=sys.stderr)
            ready = [min(remaining)]
        for k in sorted(ready):
            ordered.append(k)
            visited.add(k)
            remaining.discard(k)

    order = {}
    step = 1
    body_keys = sorted(k for k in submeshes if k[0] == default_extruder)
    for bk in body_keys:
        order[bk] = step
        step += 1
    for pk in ordered:
        order[pk] = step
        step += 1
    for k in sorted(submeshes):
        if k not in order:
            order[k] = step
            step += 1
    edges = {k: prereqs.get(k, set()) for k in plug_keys}
    return order, edges


def classify_position(centroid, model_center, model_span):
    labels = []
    rel = centroid - model_center
    for axis, neg_name, pos_name in [(2, "Bottom", "Top"),
                                      (0, "Left", "Right"),
                                      (1, "Front", "Back")]:
        if model_span[axis] < 1.0:
            continue
        frac = rel[axis] / (model_span[axis] / 2.0) if model_span[axis] > 0 else 0
        if abs(frac) < 0.4:
            continue
        labels.append(pos_name if frac > 0 else neg_name)
    return "_".join(labels) if labels else "Center"


def compute_part_names(submeshes, default_extruder, protrusion_keys=None):
    if protrusion_keys is None:
        protrusion_keys = set()
    bboxes = {}
    centroids = {}
    for key, sm in submeshes.items():
        bb_min, bb_max = compute_part_bbox(sm)
        bboxes[key] = (bb_min, bb_max)
        centroids[key] = (bb_min + bb_max) / 2.0

    all_mins = np.array([bboxes[k][0] for k in submeshes])
    all_maxs = np.array([bboxes[k][1] for k in submeshes])
    model_min = all_mins.min(axis=0)
    model_max = all_maxs.max(axis=0)
    model_center = (model_min + model_max) / 2.0
    model_span = model_max - model_min

    body_keys = sorted(k for k in submeshes if k[0] == default_extruder
                       and k not in protrusion_keys)
    body_sizes = {k: submeshes[k]["face_count"] for k in body_keys}

    labels = {}
    for key in sorted(submeshes):
        ext, comp = key
        pos = classify_position(centroids[key], model_center, model_span)
        if ext == default_extruder:
            if key in protrusion_keys:
                labels[key] = f"{pos}_Protrusion"
            elif len(body_keys) == 1:
                labels[key] = "Body"
            else:
                if body_sizes.get(key, 0) == max(body_sizes.values()):
                    labels[key] = "Body"
                else:
                    labels[key] = f"Body_{pos}"
        else:
            same_ext = [k for k in submeshes if k[0] == ext]
            if len(same_ext) == 1:
                labels[key] = f"Ext{ext}_{pos}"
            else:
                labels[key] = f"Ext{ext}_{pos}"

    seen = {}
    for key in sorted(labels):
        name = labels[key]
        if name in seen:
            prev_key = seen[name]
            if prev_key is not None:
                labels[prev_key] = f"{labels[prev_key]}_a"
                seen[name] = None
            count = sum(1 for v in labels.values() if v.startswith(name + "_")
                        and v[-1].islower() and len(v) == len(name) + 2)
            labels[key] = f"{name}_{chr(97 + count)}"
        else:
            seen[name] = key

    return labels


CANDIDATE_ROTATIONS = [
    np.eye(3),
    np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0]], dtype=float),
    np.array([[1, 0, 0], [0, -1, 0], [0, 0, -1]], dtype=float),
    np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], dtype=float),
    np.array([[0, 0, 1], [0, 1, 0], [-1, 0, 0]], dtype=float),
    np.array([[0, 0, -1], [0, 1, 0], [1, 0, 0]], dtype=float),
    np.array([[-1, 0, 0], [0, 1, 0], [0, 0, -1]], dtype=float),
]


def compute_overhang_area(positions, tri_indices, rotation):
    cos_thresh = -np.cos(np.radians(45))
    p0 = (rotation @ positions[tri_indices[:, 0]].T).T
    p1 = (rotation @ positions[tri_indices[:, 1]].T).T
    p2 = (rotation @ positions[tri_indices[:, 2]].T).T
    normals = np.cross(p1 - p0, p2 - p0)
    areas = np.linalg.norm(normals, axis=1) * 0.5
    total_area = areas.sum()
    safe_areas = np.maximum(areas, 1e-12)
    nz = normals[:, 2] / (safe_areas * 2.0)
    overhang_mask = nz < cos_thresh
    total_overhang = areas[overhang_mask].sum()
    return total_overhang, total_area


def find_best_orientation(submesh):
    positions = np.array([[float(c) for c in v] for v in submesh["verts"]],
                         dtype=np.float64)
    tri_indices = np.array(submesh["tris"], dtype=np.int64)
    best_rot = CANDIDATE_ROTATIONS[0]
    best_overhang, total_area = compute_overhang_area(positions, tri_indices, best_rot)
    default_overhang = best_overhang
    for rot in CANDIDATE_ROTATIONS[1:]:
        overhang, _ = compute_overhang_area(positions, tri_indices, rot)
        if overhang < best_overhang:
            best_overhang = overhang
            best_rot = rot
    if default_overhang - best_overhang < 0.05 * total_area:
        return np.eye(3)
    return best_rot


def format_build_transform(rotation, translation):
    r = rotation.flatten()
    t = translation
    return (f"{r[0]:.6g} {r[1]:.6g} {r[2]:.6g} "
            f"{r[3]:.6g} {r[4]:.6g} {r[5]:.6g} "
            f"{r[6]:.6g} {r[7]:.6g} {r[8]:.6g} "
            f"{t[0]:.6g} {t[1]:.6g} {t[2]:.6g}")


def compute_orientations(submeshes, base_transform_str, no_orient=False):
    transforms = {}
    base_parts = base_transform_str.split()
    base_rot = np.array([float(x) for x in base_parts[:9]]).reshape(3, 3)
    base_trans = np.array([float(x) for x in base_parts[9:12]])

    orient_count = 0
    for key in sorted(submeshes):
        if no_orient:
            transforms[key] = base_transform_str
            continue
        rot = find_best_orientation(submeshes[key])
        if np.allclose(rot, np.eye(3)):
            transforms[key] = base_transform_str
        else:
            combined_rot = rot @ base_rot
            bb_min, bb_max = compute_part_bbox(submeshes[key])
            center = (bb_min + bb_max) / 2.0
            new_center = combined_rot @ center
            offset = base_trans + center - new_center
            transforms[key] = format_build_transform(combined_rot, offset)
            orient_count += 1
    return transforms, orient_count


def assign_plates(submeshes, build_transforms, bed_w, bed_d, assembly_edges):
    footprints = {}
    for key in sorted(submeshes):
        bb_min, bb_max = compute_part_bbox(submeshes[key])
        t_str = build_transforms[key] if isinstance(build_transforms, dict) else build_transforms
        parts = t_str.split()
        rot = np.array([float(x) for x in parts[:9]]).reshape(3, 3)
        corners = np.array([[bb_min[0], bb_min[1], bb_min[2]],
                            [bb_max[0], bb_min[1], bb_min[2]],
                            [bb_min[0], bb_max[1], bb_min[2]],
                            [bb_max[0], bb_max[1], bb_min[2]],
                            [bb_min[0], bb_min[1], bb_max[2]],
                            [bb_max[0], bb_min[1], bb_max[2]],
                            [bb_min[0], bb_max[1], bb_max[2]],
                            [bb_max[0], bb_max[1], bb_max[2]]])
        rotated = (rot @ corners.T).T
        w = rotated[:, 0].max() - rotated[:, 0].min()
        d = rotated[:, 1].max() - rotated[:, 1].min()
        footprints[key] = (w, d)

    linked = {}
    for k, prereqs in assembly_edges.items():
        for p in prereqs:
            linked.setdefault(k, set()).add(p)
            linked.setdefault(p, set()).add(k)

    sorted_keys = sorted(submeshes, key=lambda k: footprints[k][0] * footprints[k][1],
                          reverse=True)

    plates = []
    plate_map = {}

    for key in sorted_keys:
        if key in plate_map:
            continue

        group = [key]
        if key in linked:
            for partner in sorted(linked[key]):
                if partner not in plate_map:
                    group.append(partner)

        placed = False
        for pi, (used_w, used_d, plate_keys) in enumerate(plates):
            max_w = max(footprints[k][0] for k in group)
            total_d = sum(footprints[k][1] for k in group)
            if used_w + max_w <= bed_w and max(used_d, total_d) <= bed_d:
                plates[pi] = (used_w + max_w + 5.0, max(used_d, total_d),
                               plate_keys + group)
                for k in group:
                    plate_map[k] = pi + 1
                placed = True
                break

        if not placed:
            max_w = max(footprints[k][0] for k in group)
            total_d = sum(footprints[k][1] for k in group)
            if max_w > bed_w or total_d > bed_d:
                for k in group:
                    if footprints[k][0] > bed_w or footprints[k][1] > bed_d:
                        print(f"Warning: {part_name(k, submeshes)} exceeds bed size "
                              f"({footprints[k][0]:.1f}x{footprints[k][1]:.1f}mm)",
                              file=sys.stderr)
            plates.append((max_w, total_d, group))
            for k in group:
                plate_map[k] = len(plates)

    for key in sorted(submeshes):
        if key not in plate_map:
            plate_map[key] = 1

    return plate_map, len(plates)


def verify_watertight(submesh, label):
    edges = Counter()
    for a, b, c in submesh["tris"]:
        edges.update(((a, b), (b, c), (c, a)))
    invalid = sum(count != 1 or edges[(b, a)] != 1 for (a, b), count in edges.items())
    if invalid:
        print(f"Warning: {label} has {invalid} invalid directed edges (not a closed manifold)", file=sys.stderr)
        return False
    return True


def write_object_model(ext_num, part_id, submesh):
    buf = io.StringIO()
    buf.write(MODEL_HEADER)
    buf.write(' <metadata name="BambuStudio:3mfVersion">1</metadata>\n')
    buf.write(" <resources>\n")
    buf.write(f'  <object id="{part_id}" p:UUID="{new_uuid()}" type="model">\n')
    buf.write("   <mesh>\n")
    buf.write("    <vertices>\n")
    for x, y, z in submesh["verts"]:
        buf.write(f'     <vertex x="{x}" y="{y}" z="{z}"/>\n')
    buf.write("    </vertices>\n")
    buf.write("    <triangles>\n")
    for v1, v2, v3 in submesh["tris"]:
        buf.write(f'     <triangle v1="{v1}" v2="{v2}" v3="{v3}"/>\n')
    buf.write("    </triangles>\n")
    buf.write("   </mesh>\n")
    buf.write("  </object>\n")
    buf.write(" </resources>\n")
    buf.write(" <build/>\n")
    buf.write("</model>\n")
    return buf.getvalue()


def part_ids(submeshes):
    ids = {}
    for i, key in enumerate(sorted(submeshes), 1):
        ids[key] = (i * 2 - 1, i * 2)
    return ids


_part_labels = {}


def part_name(key, submeshes):
    if _part_labels and key in _part_labels:
        return _part_labels[key]
    ext, comp = key
    same_ext = [k for k in submeshes if k[0] == ext]
    if len(same_ext) == 1:
        return f"Part_Ext{ext}"
    return f"Part_Ext{ext}{chr(97 + comp)}"


def write_main_model(submeshes, build_transforms, metadata_xml):
    buf = io.StringIO()
    buf.write(MODEL_HEADER)
    buf.write(metadata_xml)
    buf.write("\n <resources>\n")

    ids = part_ids(submeshes)
    for key in sorted(submeshes):
        part_id, wrapper_id = ids[key]
        buf.write(f'  <object id="{wrapper_id}" p:UUID="{new_uuid()}" type="model">\n')
        buf.write("   <components>\n")
        buf.write(f'    <component p:path="/3D/Objects/object_{part_id}.model"'
                  f' objectid="{part_id}" p:UUID="{new_uuid()}"'
                  f' transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n')
        buf.write("   </components>\n")
        buf.write("  </object>\n")

    buf.write(" </resources>\n")
    buf.write(f' <build p:UUID="{new_uuid()}">\n')

    for key in sorted(submeshes):
        _, wrapper_id = ids[key]
        t = build_transforms[key] if isinstance(build_transforms, dict) else build_transforms
        buf.write(f'  <item objectid="{wrapper_id}" p:UUID="{new_uuid()}"'
                  f' transform="{t}" printable="1"/>\n')

    buf.write(" </build>\n")
    buf.write("</model>\n")
    return buf.getvalue()


def write_rels(submeshes):
    buf = io.StringIO()
    buf.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    buf.write(f'<Relationships xmlns="{NS_RELS}">\n')
    ids = part_ids(submeshes)
    for i, key in enumerate(sorted(submeshes), 1):
        part_id, _ = ids[key]
        buf.write(f' <Relationship Target="/3D/Objects/object_{part_id}.model"'
                  f' Id="rel-{i}" Type="{NS_3MF_REL_TYPE}"/>\n')
    buf.write("</Relationships>\n")
    return buf.getvalue()


def write_model_settings(submeshes, plate_map=None):
    buf = io.StringIO()
    buf.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    buf.write("<config>\n")

    ids = part_ids(submeshes)
    for key in sorted(submeshes):
        ext, comp = key
        part_id, wrapper_id = ids[key]
        fc = submeshes[key]["face_count"]
        name = part_name(key, submeshes)
        buf.write(f'  <object id="{wrapper_id}">\n')
        buf.write(f'    <metadata key="name" value="{name}"/>\n')
        buf.write(f'    <metadata key="extruder" value="{ext}"/>\n')
        buf.write(f'    <metadata face_count="{fc}"/>\n')
        buf.write(f'    <part id="{part_id}" subtype="normal_part">\n')
        buf.write(f'      <metadata key="name" value="{name}"/>\n')
        buf.write(f'      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n')
        buf.write(f'      <metadata key="source_object_id" value="0"/>\n')
        buf.write(f'      <metadata key="source_volume_id" value="0"/>\n')
        buf.write(f'      <metadata key="source_offset_x" value="0"/>\n')
        buf.write(f'      <metadata key="source_offset_y" value="0"/>\n')
        buf.write(f'      <metadata key="source_offset_z" value="0"/>\n')
        buf.write(f'      <mesh_stat face_count="{fc}" edges_fixed="0"'
                  f' degenerate_facets="0" facets_removed="0"'
                  f' facets_reversed="0" backwards_edges="0"/>\n')
        buf.write(f"    </part>\n")
        buf.write(f"  </object>\n")

    if plate_map is None:
        plate_map = {k: 1 for k in submeshes}
    n_plates = max(plate_map.values()) if plate_map else 1
    for plate_num in range(1, n_plates + 1):
        buf.write("  <plate>\n")
        buf.write(f'    <metadata key="plater_id" value="{plate_num}"/>\n')
        buf.write(f'    <metadata key="plater_name" value=""/>\n')
        buf.write(f'    <metadata key="locked" value="false"/>\n')
        for key in sorted(submeshes):
            if plate_map.get(key, 1) != plate_num:
                continue
            _, wrapper_id = ids[key]
            buf.write(f"    <model_instance>\n")
            buf.write(f'      <metadata key="object_id" value="{wrapper_id}"/>\n')
            buf.write(f'      <metadata key="instance_id" value="0"/>\n')
            buf.write(f'      <metadata key="identify_id" value="{wrapper_id}"/>\n')
            buf.write(f"    </model_instance>\n")
        buf.write("  </plate>\n")

    buf.write("</config>\n")
    return buf.getvalue()


def write_cut_information(submeshes):
    buf = io.StringIO()
    buf.write('<?xml version="1.0" encoding="utf-8"?>\n')
    buf.write("<objects>\n")
    ids = part_ids(submeshes)
    for key in sorted(submeshes):
        part_id, _ = ids[key]
        buf.write(f' <object id="{part_id}">\n')
        buf.write(f'  <cut_id id="0" check_sum="1" connectors_cnt="0"/>\n')
        buf.write(f" </object>\n")
    buf.write("</objects>\n")
    return buf.getvalue()


def is_stale(name):
    for prefix in STALE_PREFIXES:
        if name.startswith(prefix):
            return True
    return False


def _write_output(input_path, submeshes, build_transform, metadata_xml, output_path,
                  plate_map=None):
    with zipfile.ZipFile(input_path, "r") as zf_in:
        with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf_out:
            ids = part_ids(submeshes)
            for key in sorted(submeshes):
                part_id, _ = ids[key]
                xml_str = write_object_model(key[0], part_id, submeshes[key])
                zf_out.writestr(f"3D/Objects/object_{part_id}.model",
                                xml_str.encode("utf-8"))

            zf_out.writestr("3D/3dmodel.model",
                            write_main_model(submeshes, build_transform, metadata_xml).encode("utf-8"))
            zf_out.writestr("3D/_rels/3dmodel.model.rels",
                            write_rels(submeshes).encode("utf-8"))
            zf_out.writestr("Metadata/model_settings.config",
                            write_model_settings(submeshes, plate_map=plate_map).encode("utf-8"))
            zf_out.writestr("Metadata/cut_information.xml",
                            write_cut_information(submeshes).encode("utf-8"))
            n_plates = max(plate_map.values()) if plate_map else 1
            filament_data = {}
            for pi in range(1, n_plates + 1):
                filament_data[f"plate_{pi}"] = {"nozzle_sequence": [],
                                                 "optimal_assignment": [],
                                                 "sequence": []}
            zf_out.writestr("Metadata/filament_sequence.json",
                            json.dumps(filament_data).encode("utf-8"))

            for info in zf_in.infolist():
                if not is_stale(info.filename):
                    data = zf_in.read(info.filename)
                    zf_out.writestr(info, data)


def write_output(input_path, submeshes, build_transform, metadata_xml, output_path, plate_map=None):
    """Finish the archive in a temporary file before replacing the destination."""
    if os.path.realpath(input_path) == os.path.realpath(output_path) or (os.path.exists(output_path) and os.path.samefile(input_path, output_path)):
        die("Input and output must be different files")
    fd, temporary = tempfile.mkstemp(suffix=".3mf", dir=os.path.dirname(os.path.abspath(output_path)))
    os.close(fd)
    try:
        _write_output(input_path, submeshes, build_transform, metadata_xml, temporary, plate_map)
        os.replace(temporary, output_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    args = parse_args()

    if not os.path.isfile(args.input):
        die(f"File not found: {args.input}")

    if args.output:
        output_path = args.output
    else:
        stem, _ = os.path.splitext(args.input)
        output_path = f"{stem}_NoAMS.3mf"

    import time
    t0 = time.monotonic()

    with zipfile.ZipFile(args.input, "r") as zf:
        validate_input(zf)
        mesh_model_path, build_transform, metadata_xml, mesh_object_id = read_source_model(zf)
        default_extruder = read_default_extruder(zf)

        print(f"Parsing mesh: {mesh_model_path} ...", file=sys.stderr)
        vertices, triangles = parse_mesh(zf, mesh_model_path, mesh_object_id)

    print(f"  {len(vertices):,} vertices, {len(triangles):,} triangles", file=sys.stderr)

    if not any(t[3] is not None for t in triangles):
        print("Warning: no paint_color attributes found. Output will be a single part.",
              file=sys.stderr)

    groups, boundary_count, no_paint_count = group_by_extruder(triangles, default_extruder)

    use_depth = not args.no_close and not args.no_cavity
    if use_depth:
        print(f"Computing vertex normals ...", file=sys.stderr)
        normals = compute_vertex_normals(vertices, triangles)
    else:
        normals = None

    raw_submeshes = build_submeshes(vertices, triangles, groups, normals)

    submeshes = {}
    split_info = {}
    protrusion_info = {}
    protrusion_keys = set()
    for ext in sorted(raw_submeshes):
        components = split_components(raw_submeshes[ext], min_triangles=args.min_component)
        if len(components) > 1:
            split_info[ext] = len(components)
            print(f"  Ext {ext}: split into {len(components)} components", file=sys.stderr)
        sub_idx = 0
        for comp in components:
            if ext == default_extruder and not args.no_auto_split:
                parts = find_and_separate_protrusions(comp,
                                                      min_component=args.min_component)
                if len(parts) > 1:
                    protrusion_info[ext] = protrusion_info.get(ext, 0) + len(parts) - 1
            else:
                parts = [comp]
            for pi, part in enumerate(parts):
                submeshes[(ext, sub_idx)] = part
                if pi > 0:
                    protrusion_keys.add((ext, sub_idx))
                sub_idx += 1

    wraparound_splits = 0
    for key in list(submeshes):
        ext, comp = key
        if ext == default_extruder:
            continue
        halves = detect_and_split_wraparound(submeshes[key])
        if halves is not None:
            del submeshes[key]
            max_idx = max(k[1] for k in submeshes if k[0] == ext) + 1 if \
                any(k[0] == ext for k in submeshes) else 0
            for hi, half in enumerate(halves):
                submeshes[(ext, max_idx + hi)] = half
            wraparound_splits += 1

    snap_val = 0.0 if args.no_snap else args.snap
    peg_on = args.peg and not args.no_peg
    peg_r = args.peg_radius if peg_on else 0.0
    peg_l = args.peg_length if peg_on else 0.0
    smooth_n = 0 if args.no_smooth else args.smooth
    no_peg_exts = set(args.no_peg_ext)

    closing_stats = {}
    body_depth_limits = {}
    total_slide_uniform = 0
    total_slide_pervertex = 0
    all_loop_records = []
    if not args.no_close:
        for key in sorted(submeshes):
            ext, comp = key
            if use_depth:
                is_body = (ext == default_extruder)
                skip_peg = ext in no_peg_exts
                cl = 0.0 if is_body else args.clearance
                sn = 0.0 if is_body else snap_val
                p_cl = args.clearance if is_body else 0.0
                ext_peg_r = 0.0 if skip_peg else peg_r
                ext_peg_l = 0.0 if skip_peg else peg_l
                n_added, dl, (su, sp), lrecs = close_with_depth(
                    submeshes[key], args.depth, cl, sn,
                    peg_radius=ext_peg_r,
                    peg_length=ext_peg_l,
                    smooth_harmonics=smooth_n,
                    plug_clearance=p_cl,
                    min_peg_perimeter=args.min_peg_perimeter,
                    taper_deg=args.taper,
                    depth_limits=body_depth_limits,
                    min_wall=args.min_wall,
                    slide_mode=args.slide_mode)
                total_slide_uniform += su
                total_slide_pervertex += sp
                for lr in lrecs:
                    lr["part_key"] = key
                all_loop_records.extend(lrecs)
                if is_body:
                    body_depth_limits.update(dl)
            else:
                n_added = close_submesh(submeshes[key])
            if n_added > 0:
                closing_stats[key] = n_added

    total_closing = sum(closing_stats.values()) if closing_stats else 0
    total_out = sum(sm["face_count"] for sm in submeshes.values())
    total_source = sum(sm["face_count"] - closing_stats.get(key, 0)
                       for key, sm in submeshes.items())
    protrusion_extra = total_source - len(triangles)
    if protrusion_extra < 0:
        protrusion_extra = 0
    assert total_out == len(triangles) + total_closing + protrusion_extra, \
        f"Triangle count mismatch: {total_out} output vs " \
        f"{len(triangles)} source + {total_closing} closing + {protrusion_extra} split"

    for key, sm in submeshes.items():
        n_verts = len(sm["verts"])
        for v1, v2, v3 in sm["tris"]:
            assert v1 < n_verts and v2 < n_verts and v3 < n_verts, \
                f"OOB vertex index in {key}: {v1},{v2},{v3} >= {n_verts}"

    if not args.no_close:
        for key in sorted(submeshes):
            verify_watertight(submeshes[key], part_name(key, submeshes))

    assembly_order, assembly_edges = compute_assembly_order(
        submeshes, all_loop_records, default_extruder)

    global _part_labels
    _part_labels = compute_part_names(submeshes, default_extruder,
                                       protrusion_keys=protrusion_keys)

    build_transforms, orient_count = compute_orientations(
        submeshes, build_transform, no_orient=args.no_orient)

    bed_w, bed_d = args.bed_size
    plate_map, n_plates = assign_plates(submeshes, build_transforms,
                                         bed_w, bed_d, assembly_edges)

    write_output(args.input, submeshes, build_transforms, metadata_xml, output_path,
                 plate_map=plate_map)

    elapsed = time.monotonic() - t0

    print(f"\nCreated: {output_path}")
    print(f"Parts: {len(submeshes)}")
    for key in sorted(submeshes):
        sm = submeshes[key]
        name = part_name(key, submeshes)
        closed_info = f"  (+{closing_stats[key]:,} closing)" if key in closing_stats else ""
        print(f"  Ext {key[0]}: {sm['face_count']:>10,} triangles  ({len(sm['verts']):,} verts)  {name}{closed_info}")
    if split_info:
        print(f"\nComponent splits: {', '.join(f'Ext {e}: {n}' for e, n in sorted(split_info.items()))}")
    if protrusion_info:
        print(f"Protrusion splits: {', '.join(f'Ext {e}: {n} protrusion(s)' for e, n in sorted(protrusion_info.items()))}")
    if wraparound_splits > 0:
        print(f"Wraparound splits: {wraparound_splits} region(s) split for multi-axis insertion")
    if total_closing > 0:
        print(f"Closing triangles added: {total_closing:,} (across {len(closing_stats)} parts)")
    if use_depth and args.clearance > 0:
        print(f"Clearance: {args.clearance}mm  Snap: {snap_val}mm")
    if use_depth and peg_r > 0:
        print(f"Peg: radius={peg_r}mm  length={peg_l}mm")
    if smooth_n > 0:
        print(f"Boundary smoothing: {smooth_n} harmonics (FFT)")
    if use_depth and (total_slide_uniform + total_slide_pervertex) > 0:
        print(f"Slide direction: {total_slide_uniform} uniform, "
              f"{total_slide_pervertex} per-vertex (mode={args.slide_mode})")
    if orient_count > 0:
        print(f"Print orientation: {orient_count} part(s) rotated to reduce overhangs")
    if n_plates > 1:
        print(f"Build plates: {n_plates} (bed size {bed_w:.0f}x{bed_d:.0f}mm)")
    if boundary_count > 0:
        print(f"Boundary triangles demoted to default extruder: {boundary_count}", file=sys.stderr)
    if assembly_order:
        ordered_parts = sorted(assembly_order.keys(), key=lambda k: assembly_order[k])
        print(f"\nAssembly order:")
        for k in ordered_parts:
            name = part_name(k, submeshes)
            step = assembly_order[k]
            deps = assembly_edges.get(k, set())
            dep_str = ""
            if deps:
                dep_names = ", ".join(part_name(d, submeshes) for d in sorted(deps))
                dep_str = f"  (after {dep_names})"
            print(f"  {step}. {name}{dep_str}")
    print(f"Completed in {elapsed:.1f}s")


def cli():
    try:
        main()
    except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError, KeyError) as exc:
        die(str(exc))


if __name__ == "__main__":
    cli()
