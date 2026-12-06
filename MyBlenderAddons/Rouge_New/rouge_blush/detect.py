"""Find skin surfaces and generate rest-space blush projection coordinates."""

import re
import unicodedata

import numpy as np
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from .shader import SHADE_ATTRIBUTE


def _words(name):
    normalized = unicodedata.normalize("NFKC", re.sub(r"\.\d+$", "", name))
    normalized = re.sub(r"([a-z])([A-Z])", r"\1 \2", normalized)
    return re.findall(r"[a-z]+", normalized.casefold())


def _non_skin_name(name):
    words = _words(name)
    excluded_text = "睫眉眼瞳齿歯牙口舌髪髮发髮饰飾罩"
    excluded_words = {
        "eye", "eyes", "iris", "pupil", "lash", "lashes", "eyelash", "eyelashes",
        "brow", "brows", "eyebrow", "eyebrows", "mouth", "lip", "lips", "tooth",
        "teeth", "tongue", "hair", "scalp", "mask", "helmet", "crown", "outline",
        "edge", "headband", "accessory", "shadow", "beard", "facialhair",
        "visor", "glasses", "lens", "sclera", "eyeball",
    }
    return bool(excluded_words.intersection(words) or any(ch in name for ch in excluded_text)
                or re.fullmatch(r"(?:白?目|虹膜)\d*(?:\.\d+)?", name))


def _face_name(name):
    if _non_skin_name(name):
        return False
    return bool(
        {"face", "faceskin", "facial", "head", "headskin"}.intersection(_words(name))
        or re.search(r"脸|臉|顔|颜|头部|頭部|面部|얼굴", name)
    )


def _iris_name(name):
    words = _words(name)
    simple = re.sub(r"\.\d+$", "", unicodedata.normalize("NFKC", name))
    return bool({"eye", "eyes", "iris", "pupil"}.intersection(words)
                or re.fullmatch(r"(?:目|瞳|虹膜)\d*", simple))


def _mouth_name(name):
    return bool({"mouth", "tongue", "lips"}.intersection(_words(name))
                or re.search(r"口舌|嘴唇|嘴巴", name))


def _upper_eye_detail_name(name):
    parts = _words(name)
    words = set(parts)
    compact = "".join(parts)
    if words & {"edge", "outline", "reflection", "highlight", "shadow", "mask"}:
        return False
    if (any(word in compact for word in ("eyebrow", "browmesh"))
        or words & {"brow", "brows"} or re.search(r"眉|まゆ|マユ", name)):
        return True
    if re.search(r"下(?:眼)?(?:睫|まつげ|マツゲ)|아래.*속눈썹", name) or (
        words & {"lower", "bottom"}
        or any(word in compact for word in ("lowerlash", "lowereyelash", "lashlower"))
    ):
        return False
    return bool("eyelash" in compact or "upperlash" in compact
                or words & {"lash", "lashes"} or re.search(r"睫|まつげ|マツゲ|눈썹", name))


def _upper_eye_detail_slots(obj):
    named_object = _upper_eye_detail_name(obj.name)
    named_data = _upper_eye_detail_name(obj.data.name)
    other_part = {"hair", "scalp", "bang", "bangs", "accessory", "accessories", "headpiece", "helmet", "crown"}
    for name, named in ((obj.name, named_object), (obj.data.name, named_data)):
        if not named_object and not named and (
            other_part.intersection(_words(name))
            or re.search(r"头发|頭髮|頭髪|刘海|瀏海|发饰|髮飾|頭飾|头饰|髪飾|饰品|飾品", name)
        ):
            return set()
    named_mesh = named_object or named_data
    return {
        index for index, slot in enumerate(obj.material_slots)
        if slot.material is not None and (
            _upper_eye_detail_name(slot.material.name)
            or (named_mesh and not _non_skin_name(slot.material.name)
                and not _iris_name(slot.material.name))
        )
    }


def _points(obj):
    coords = np.empty(len(obj.data.vertices) * 3, dtype=np.float64)
    obj.data.vertices.foreach_get("co", coords)
    matrix = np.asarray(obj.matrix_world)
    return coords.reshape(-1, 3) @ matrix[:3, :3].T + matrix[:3, 3]


def _vertices(polygons):
    return sorted({index for poly in polygons for index in poly.vertices})


def _material_groups(material):
    tree = material.node_tree
    return {node.node_tree for node in tree.nodes if node.type == "GROUP" and node.node_tree} if tree else set()


def _skin_layers(obj, by_slot, material_names, base_slots):
    """Include duplicated skin surfaces that would otherwise cover the blush."""
    groups = set().union(*(_material_groups(obj.material_slots[slot].material) for slot in base_slots))
    candidates = []
    for index, name in material_names.items():
        if index in base_slots or _non_skin_name(name):
            continue
        named_overlay = bool({"blush", "rouge", "makeup", "overlay"}.intersection(_words(name))
                             or re.search(r"照れ|腮红|臉紅|脸红|チーク", name))
        if named_overlay or groups.intersection(_material_groups(obj.material_slots[index].material)):
            candidates.append(index)
    if not candidates:
        return set()

    mesh = obj.data
    skin_vertices = _vertices(poly for slot in base_slots for poly in by_slot[slot])
    points = np.asarray([mesh.vertices[index].co for index in skin_vertices])
    tolerance = float(np.ptp(points, axis=0).max()) * 0.012
    if tolerance <= 0.0:
        return set()
    search = KDTree(len(skin_vertices))
    for index in skin_vertices:
        search.insert(mesh.vertices[index].co, index)
    search.balance()

    layers = set()
    for slot in candidates:
        vertices = _vertices(by_slot[slot])
        matching = sum(search.find(mesh.vertices[index].co)[2] <= tolerance for index in vertices)
        if matching >= 0.90 * len(vertices):
            layers.add(slot)
    return layers


def _unit(direction):
    length = float(np.linalg.norm(direction))
    return direction / length if length > 1e-10 else None


def _eye_bones(objects):
    arms = {arm for obj in objects if (arm := obj.find_armature())}
    for arm in sorted(arms, key=lambda obj: obj.name):
        best = {}
        for bone in arm.data.bones:
            name = bone.name.casefold()
            if "dummy" in name or "shadow" in name or "target" in name:
                continue
            if not (
                re.search(r"(?:^|[.:_ -])(?:eye|eyeball)(?:[.:_ -]|$)", name)
                or re.search(r"(?:left|right)eye|eye(?:left|right)|目(?!先|標|标)|眼(?:球)?", name)
            ):
                continue
            left = re.search(r"left|左|[._ -]l$", name)
            right = re.search(r"right|右|[._ -]r$", name)
            if bool(left) == bool(right):
                continue
            side = "L" if left else "R"
            rank = (not bone.use_deform, len(name))
            if side not in best or rank < best[side][0]:
                best[side] = rank, bone
        if len(best) == 2:
            bones = [best[side][1] for side in ("L", "R")]
            heads = np.array([arm.matrix_world @ bone.head_local for bone in bones])
            directions = np.array([arm.matrix_world.to_3x3() @ (bone.tail_local - bone.head_local)
                                   for bone in bones])
            return heads, directions.mean(axis=0)
    return None, None


def _frame(reference, eye_heads, eye_direction, iris):
    local = np.asarray(reference.matrix_world)[:3, :3]
    right = _unit(local[:, 0])
    up = _unit(local[:, 2])
    forward = _unit(-local[:, 1])
    if right is None or up is None or forward is None:
        return None
    if eye_heads is not None:
        eye_axis = _unit(eye_heads[0] - eye_heads[1])
        if eye_axis is not None:
            right = eye_axis if eye_axis @ right >= 0 else -eye_axis
        aim = _unit(eye_direction)
        if aim is not None and abs(aim @ up) < 0.65 and abs(aim @ right) < 0.75:
            spacing = np.linalg.norm(eye_heads[0] - eye_heads[1])
            iris_offset = np.median(iris, axis=0) - eye_heads.mean(axis=0) if len(iris) else None
            if (iris_offset is not None and np.linalg.norm(iris_offset) < spacing * 1.4
                and abs(iris_offset @ aim) > spacing * 0.08):
                forward = aim if iris_offset @ aim >= 0 else -aim
            else:
                forward = -aim if aim @ forward < -0.65 else aim
    forward = _unit(forward - right * (right @ forward))
    if forward is None:
        return None
    head_up = np.cross(forward, right)
    if head_up @ up < 0:
        head_up = -head_up
    return np.column_stack((right, forward, head_up))


def _candidate_slots(obj, by_slot, has_eyes):
    if obj.library or obj.data.library:
        return set(), False
    material_names = {i: slot.material.name for i, slot in enumerate(obj.material_slots)
                      if slot.material is not None and i in by_slot}
    slots = {i for i, name in material_names.items() if _face_name(name)}
    if slots:
        return slots | _skin_layers(obj, by_slot, material_names, slots), True
    dedicated = _face_name(obj.name) or _face_name(obj.data.name)
    if not dedicated and (not has_eyes or _non_skin_name(obj.name) or _non_skin_name(obj.data.name)):
        return set(), False
    neutral = {i: name for i, name in material_names.items() if not _non_skin_name(name)}
    skin = {i for i, name in neutral.items() if "skin" in _words(name) or re.search(r"肤|膚", name)}
    if skin or len(material_names) == 1:
        return skin or set(neutral), dedicated
    return set(), False


def _projected_candidates(objects):
    entries = []
    eye_heads, eye_direction = _eye_bones(objects)
    for obj in objects:
        if obj.type != "MESH" or not obj.data.polygons:
            continue
        by_slot = {}
        for poly in obj.data.polygons:
            by_slot.setdefault(poly.material_index, []).append(poly)
        slots, explicit = _candidate_slots(obj, by_slot, eye_heads is not None)
        entries.append((obj, by_slot, slots, explicit, _points(obj)))
    selected = [entry for entry in entries if entry[2]]
    if not selected:
        return None
    recognized = {entry[0] for entry in selected if entry[3]}
    if recognized:
        # A known face surface takes precedence over guesswork on neighboring meshes.
        entries = [(obj, by_slot, slots if obj in recognized else set(), explicit, coords)
                   for obj, by_slot, slots, explicit, coords in entries]
        selected = [entry for entry in entries if entry[2]]
    # Prefer the principal face surface to a smaller accessory or another part of a split head.
    primary = max(selected, key=lambda entry: (
        entry[3], max(len(entry[1][slot]) for slot in entry[2])
    ))
    basis = _frame(primary[0], eye_heads, eye_direction, _landmark_vertices(entries, _iris_name))
    if basis is None:
        return None
    for index, (obj, by_slot, slots, explicit, coords) in enumerate(entries):
        entries[index] = obj, by_slot, slots, explicit, coords @ basis
    primary_obj = primary[0]
    primary = next(entry for entry in entries if entry[0] == primary_obj)
    return entries, primary, basis, eye_heads @ basis if eye_heads is not None else None


def _landmark_vertices(entries, predicate):
    matches = []
    for obj, by_slot, _slots, _explicit, coords in entries:
        for index, polys in by_slot.items():
            if index < len(obj.material_slots) and predicate(obj.material_slots[index].name):
                matches.append(coords[_vertices(polys)])
    return np.concatenate(matches, axis=0) if matches else np.empty((0, 3))


def _placement(entries, primary, eye_heads, shade=False):
    obj, by_slot, slots, explicit, coords = primary
    main_slot = max(slots, key=lambda slot: (_face_name(obj.material_slots[slot].name), len(by_slot[slot])))
    points = coords[_vertices(by_slot[main_slot])]
    if eye_heads is not None:
        eye_center = eye_heads.mean(axis=0)
        eye_spacing = abs(eye_heads[0, 0] - eye_heads[1, 0])
        if not explicit:
            # Estimate a local head envelope when the same material covers the whole model.
            close = ((abs(points[:, 0] - eye_center[0]) < eye_spacing * 1.55)
                     & (abs(points[:, 2] - eye_center[2]) < eye_spacing * 1.38)
                     & (points[:, 1] > eye_center[1] - eye_spacing * 1.15)
                     & (points[:, 1] < eye_center[1] + eye_spacing * 2.0))
            points = points[close]
    if len(points) < 3:
        return None
    low, high = points.min(axis=0), points.max(axis=0)
    width, depth, height = high - low
    if min(width, height) <= 1e-7:
        return None
    center_x = (low[0] + high[0]) * 0.5
    eyes = _landmark_vertices(entries, _iris_name)
    eyes = eyes[(abs(eyes[:, 0] - center_x) < width * 0.55)
                & (eyes[:, 2] > low[2] + height * 0.15)
                & (eyes[:, 2] < high[2] - height * 0.12)]
    if eye_heads is not None and (
        0.13 * width < eye_spacing < 0.84 * width
        and low[2] < eye_center[2] < high[2]
        and abs(center_x - eye_center[0]) < width * 0.3
    ):
        eye_z = eye_center[2]
        center_x = eye_center[0]
        cheek_x = eye_spacing * 0.63
        gate = eye_center[1] - width * 0.12
    elif len(eyes) >= 8:
        left = eyes[eyes[:, 0] < center_x - width * 0.04]
        right = eyes[eyes[:, 0] > center_x + width * 0.04]
        if min(len(left), len(right)) < 4:
            eye_z, cheek_x = low[2] + height * 0.48, width * 0.255
        else:
            left_center = np.median(left, axis=0)
            right_center = np.median(right, axis=0)
            center_x = (left_center[0] + right_center[0]) * 0.5
            eye_z = (left_center[2] + right_center[2]) * 0.5
            cheek_x = (right_center[0] - left_center[0]) * 0.65
        gate = float(np.median(eyes[:, 1])) - width * 0.20
    else:
        eye_z, cheek_x = low[2] + height * 0.48, width * 0.255
        gate = low[1] + depth * (0.46 if depth > width * 0.72 else 0.05)
    if shade:
        bridge_z = eye_z - height * 0.02
        return center_x, bridge_z, 0.90 / width, 1.0 / (high[2] - bridge_z), gate - width * 0.08
    if cheek_x < width * 0.12:
        cheek_x = width * 0.22
    mouth = _landmark_vertices(entries, _mouth_name)
    mouth = mouth[(abs(mouth[:, 0] - center_x) < width * 0.3)
                  & (mouth[:, 2] > low[2] + height * 0.03)
                  & (mouth[:, 2] < eye_z - height * 0.07)]
    if len(mouth):
        cheek_z = eye_z - (eye_z - np.median(mouth[:, 2])) * 0.46
    else:
        cheek_z = eye_z - (eye_z - low[2]) * 0.28
    v_span = min(height * 0.96, max(height * 0.54, (eye_z - low[2]) * 1.7))
    return center_x, cheek_z, 0.27 / cheek_x, 1.0 / v_span, gate


def _project_corners(obj, by_slot, slots, uv, depth, gate, forward, normal_matrix, shade):
    corners = np.full((len(obj.data.loops), 3), -2.0, dtype=np.float32)
    vertices = np.empty(len(corners), dtype=np.int32)
    obj.data.loops.foreach_get("vertex_index", vertices)
    active_slots = []
    for slot in sorted(slots):
        active = False
        for poly in by_slot[slot]:
            loops = slice(poly.loop_start, poly.loop_start + poly.loop_total)
            indices = vertices[loops]
            projected = uv[indices]
            if (depth[indices].mean() < gate
                or np.any(projected.max(axis=0) < 0)
                or np.any(projected.min(axis=0) > 1)):
                continue
            if shade and projected[:, 1].max() <= 0:
                continue
            normal = _unit(normal_matrix @ np.asarray(poly.normal))
            if normal is not None and normal @ forward < -0.30:
                continue
            corners[loops, :2] = projected
            corners[loops, 2] = 0.0
            active = True
        if active:
            active_slots.append(slot)
    return active_slots, corners.reshape(-1)


def _stored_projection_corners(obj, attribute_name):
    attribute = obj.data.attributes.get(attribute_name)
    if attribute is None or attribute.domain != "CORNER" or attribute.data_type != "FLOAT_VECTOR":
        return None
    corners = np.empty((len(obj.data.loops), 3), dtype=np.float32)
    attribute.data.foreach_get("vector", corners.reshape(-1))
    return corners


def stored_projection_targets(objects, attribute_name):
    targets = []
    for obj in objects:
        if obj.type != "MESH" or (corners := _stored_projection_corners(obj, attribute_name)) is None:
            continue
        slots = {
            poly.material_index for poly in obj.data.polygons
            if poly.material_index < len(obj.material_slots)
            and obj.material_slots[poly.material_index].material is not None
            and corners[poly.loop_start, 2] > -0.5
        }
        if slots:
            targets.append((obj, sorted(slots), corners.reshape(-1)))
    return targets


def _shade_projection_surface(targets):
    """Fit the stored front-skin UV plane and collect the shaded skin surface."""
    points = []
    values = []
    faces = []
    offset = 0
    for obj, slots, corners in targets:
        skin_slots = set(slots) - _upper_eye_detail_slots(obj)
        if not skin_slots:
            continue
        corners = corners.reshape(-1, 3)
        vertices = np.empty(len(corners), dtype=np.int32)
        obj.data.loops.foreach_get("vertex_index", vertices)
        polygons = [
            poly for poly in obj.data.polygons
            if poly.material_index in skin_slots and corners[poly.loop_start, 2] > -0.5
        ]
        if not polygons:
            continue
        face_loops = np.concatenate([np.arange(p.loop_start, p.loop_start + p.loop_total) for p in polygons])
        indices, unique, remapped = np.unique(vertices[face_loops], return_index=True, return_inverse=True)
        points.append(_points(obj)[indices])
        values.append(corners[face_loops[unique], :2])
        start = 0
        for poly in polygons:
            faces.append(tuple(int(i + offset) for i in remapped[start:start + poly.loop_total]))
            start += poly.loop_total
        offset += len(indices)
    if not points:
        return None

    points = np.concatenate(points)
    values = np.concatenate(values)
    origin = points.mean(axis=0)
    uv_center = values.mean(axis=0)
    matrix, _error, rank, _singular_values = np.linalg.lstsq(points - origin, values - uv_center, rcond=None)
    width_scale = np.linalg.norm(matrix[:, 0])
    if (rank < 2 or width_scale <= 1e-10
        or np.max(np.abs((points - origin) @ matrix + uv_center - values)) > 0.04):
        return None
    surface = BVHTree.FromPolygons(points.tolist(), faces)
    return origin, uv_center, matrix, surface, 0.15 / width_scale


def _with_upper_eye_details(objects, targets, clear_existing=None):
    projected = {obj: (slots, corners) for obj, slots, corners in targets}
    candidates = {obj: _upper_eye_detail_slots(obj) for obj in objects
                  if obj.type == "MESH" and not obj.library and not obj.data.library}
    if not any(candidates.values()):
        return targets, False
    surface_data = _shade_projection_surface(targets)
    if surface_data is None:
        return targets, False
    origin, uv_center, matrix, surface, max_distance = surface_data
    changed = False
    for obj, detail_slots in candidates.items():
        if not detail_slots:
            continue
        points = _points(obj)
        uv = (points - origin) @ matrix + uv_center
        old_slots, old_corners = projected.get(obj, ([], None))
        bound = set()
        if old_corners is not None:
            corners = old_corners.reshape(-1, 3).copy()
        else:
            corners = _stored_projection_corners(obj, SHADE_ATTRIBUTE) if clear_existing is not None else None
            if corners is not None:
                bound = {i for i in detail_slots if clear_existing(obj.material_slots[i].material)}
            if not bound:
                corners = np.full((len(obj.data.loops), 3), -2.0, dtype=np.float32)
        added = set()
        cleared = set()
        for poly in obj.data.polygons:
            slot = poly.material_index
            if slot not in detail_slots:
                continue
            loops = slice(poly.loop_start, poly.loop_start + poly.loop_total)
            if slot in bound and corners[poly.loop_start, 2] > -0.5:
                corners[loops] = -2.0
                cleared.add(slot)
            if corners[poly.loop_start, 2] > -0.5:
                continue
            indices = list(poly.vertices)
            values = uv[indices]
            u, v = values.mean(axis=0)
            if not (0.0 <= u <= 1.0 and 0.0 < v <= 1.0):
                continue
            if surface.find_nearest(points[indices].mean(axis=0), max_distance)[0] is None:
                continue
            corners[loops, :2] = values
            corners[loops, 2] = 0.0
            added.add(slot)
        if added or cleared:
            projected[obj] = sorted(set(old_slots) | added | cleared), corners.reshape(-1)
            changed = True
    return [(obj, slots, corners) for obj, (slots, corners) in projected.items()], changed


def extend_shade_targets(objects):
    """Expand an earlier face shade while keeping all its existing corner values."""
    targets, changed = _with_upper_eye_details(objects, stored_projection_targets(objects, SHADE_ATTRIBUTE))
    return targets if changed else []


def find_face_targets(objects, shade=False):
    """Return candidate meshes, skin slot indices and flat per-corner mask vectors."""
    candidates = _projected_candidates(objects)
    if candidates is None:
        return []
    entries, primary, basis, eye_heads = candidates
    placement = _placement(entries, primary, eye_heads, shade=shade)
    if placement is None:
        return []
    center_x, center_z, u_scale, v_scale, front_gate = placement
    results = []
    for obj, by_slot, slots, _explicit, coords in entries:
        if not slots:
            continue
        normal_matrix = np.linalg.pinv(np.asarray(obj.matrix_world)[:3, :3]).T
        uv = np.empty((len(coords), 2), dtype=np.float32)
        uv[:, 0] = 0.5 + (coords[:, 0] - center_x) * u_scale
        uv[:, 1] = (0.0 if shade else 0.42) + (coords[:, 2] - center_z) * v_scale
        active_slots, corners = _project_corners(
            obj, by_slot, slots, uv, coords[:, 1], front_gate, basis[:, 1], normal_matrix, shade
        )
        if active_slots:
            results.append((obj, active_slots, corners))
    if not shade:
        return results
    results.sort(key=lambda target: target[0] != primary[0])
    return _with_upper_eye_details(objects, results)[0]
