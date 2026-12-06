"""Project Rouge's face effects from manually chosen facial landmarks."""

import numpy as np
from mathutils import Vector

from .detect import (
    _face_name, _non_skin_name, _points, _project_corners, _skin_layers, _unit,
    _vertices, _with_upper_eye_details,
)


_CHEEK_V = 0.42
_BRIDGE_V = 0.50
_LANDMARK_WARNING = "检测到鼻梁可能没有位于两颊之间并与两颊分开，可能会导致插入的形态键显示异常；不过检测不一定准确，请以实际效果为准"
_FOREHEAD_WARNING = "检测到额头点可能没有指向合适的皮肤区域，阴影方向或范围可能异常，请以实际效果为准"


def _front_alignment(normal, front, up):
    if front is None or up is None:
        return 0.0
    horizontal = normal - (normal @ up) * up
    length = np.linalg.norm(horizontal)
    return float(horizontal @ front / length) if length >= 0.3 else 0.0


def _frontal_landmarks(matrix, chord, offset, normals, forward, view_rotation):
    """Assess position in the front plane so cheek depth cannot skew the width test."""
    cheek_normals = [normal for normal in normals[:2] if normal is not None]
    front = _unit(np.sum(cheek_normals, axis=0)) if cheek_normals else None
    if front is None:
        front = forward
    model_up = _unit(matrix[:3, 2])
    model_front = _unit(-matrix[:3, 1])
    view_front = view_up = None
    if view_rotation is not None:
        view_front = np.asarray(view_rotation @ Vector((0, 0, 1)))
        view_up = np.asarray(view_rotation @ Vector((0, 1, 0)))
    model_alignment = _front_alignment(front, model_front, model_up)
    view_matches_face = _front_alignment(front, view_front, view_up) >= 0.85
    model_matches_face = abs(model_alignment) >= 0.75
    use_view = view_matches_face and (
        not model_matches_face or (view_front @ model_front < 0.85 and view_up @ model_up < 0.65)
    )
    # Cheek normals can slope up steeply. Use a compatible model or viewport axis
    # to keep that slope from projecting a protruding nose below the cheeks.
    if use_view:
        front = view_front
    elif model_matches_face:
        front = model_front if model_alignment >= 0 else -model_front

    screen_chord = chord - (chord @ front) * front
    width = float(np.linalg.norm(screen_chord))
    if width <= 1e-10 or width < 0.2 * np.linalg.norm(chord):
        return None
    across = screen_chord / width
    up = np.cross(front, across)
    up_hint = view_up if use_view else model_up
    if up_hint is None or abs(up_hint @ up) < 0.25:
        up_hint = offset
    if up @ up_hint < 0:
        up = -up

    lateral = float(offset @ across)
    rise = float(offset @ up)
    suspect = _nose_is_suspect(chord, offset, front, width, lateral, rise)
    return across, front, up, width, lateral, rise, suspect


def _nose_is_suspect(chord, offset, front, width, lateral, rise):
    # Compare with the depth of the cheek line at the same horizontal position.
    depth = float((offset - chord * (lateral / width)) @ front)
    gap = np.hypot(max(rise, 0), max(depth, 0))
    return abs(lateral) > 0.52 * width or rise < -0.07 * width or gap <= 0.035 * width


def _shade_frame(coords, indices, shade_vertices, matrix, normal_matrix, normals, view_rotation, warn):
    left, right, nose, forehead = coords[list(indices)]
    middle = (left + right) * 0.5
    chord = right - left
    relative_nose = nose - middle
    direction = forehead - nose
    usable = [normal for normal in normals if normal is not None]
    front = _unit(np.sum(usable, axis=0)) if usable else None
    if front is None:
        front = _unit(-matrix[:3, 1])
    if front is None:
        front = np.array((0.0, -1.0, 0.0))

    frontal = _frontal_landmarks(matrix, chord, relative_nose, normals, front, view_rotation)
    if frontal is None:
        # Coincident cheeks or a chord running into the face leave no usable screen width.
        up = _unit(direction - (direction @ front) * front)
        if up is None:
            up = np.asarray(Vector(front).orthogonal().normalized())
        across = np.cross(front, up)
        width = max(float(np.linalg.norm(chord)), float(np.linalg.norm(direction)),
                    float(np.linalg.norm(relative_nose)), 1e-8)
    else:
        across, front, up, width, _lateral, _rise, _suspect = frontal

    # The forehead point chooses the sign of the face's vertical axis, even for
    # baked rotations. Its horizontal position and depth do not tilt the gradient.
    direction_height = float(direction @ up)
    flip = direction_height < -0.01 * width
    if flip:
        up = -up
    nose_rise = float(relative_nose @ up)
    nose_suspect = frontal is None or _nose_is_suspect(
        chord, relative_nose, front, width, float(relative_nose @ across), nose_rise,
    )
    forehead_suspect = (
        frontal is None or indices[3] not in shade_vertices
        or abs(direction_height) <= 0.07 * width
        or (flip and nose_rise < -0.02 * width)
    )

    depth = (coords - middle) @ front
    horizontal = (coords - middle) @ across
    height_above_nose = (coords - nose) @ up
    gate = float(depth[list(indices[:3])].min()) - 0.47 * width
    half_width = 1.25 * width
    skin = np.asarray(shade_vertices, dtype=np.intp)
    upper_skin = skin[(np.abs(horizontal[skin]) <= half_width) & (depth[skin] >= gate)]
    height = float(height_above_nose[upper_skin].max()) if len(upper_skin) else 0.0
    forehead_suspect |= height <= 0.07 * width
    if warn is not None:
        if forehead_suspect:
            warn(_FOREHEAD_WARNING)
        elif nose_suspect:
            warn(_LANDMARK_WARNING)
    uv = np.empty((len(coords), 2), dtype=np.float32)
    uv[:, 0] = 0.5 + 0.5 / half_width * horizontal
    uv[:, 1] = height_above_nose / max(height, 0.07 * width)
    return uv, depth, gate, front, normal_matrix, nose_suspect or forehead_suspect


def _face_frame(obj, coords, indices, shade_vertices=None, *, view_rotation=None, warn=None):
    matrix = np.asarray(obj.matrix_world)
    normal_matrix = np.linalg.pinv(matrix[:3, :3]).T
    normals = [_unit(normal_matrix @ np.asarray(obj.data.vertices[index].normal)) for index in indices[:3]]
    if shade_vertices is not None:
        return _shade_frame(coords, indices, shade_vertices, matrix, normal_matrix, normals, view_rotation, warn)

    left, right, nose = coords[list(indices)]
    middle = (left + right) * 0.5
    horizontal = _unit(right - left)
    if horizontal is None:
        raise ValueError("左右脸颊的顶点不能重合")
    span = float(np.linalg.norm(right - left))

    usable = [normal for normal in normals if normal is not None]
    if not usable:
        raise ValueError("无法从选点确定脸部朝向")
    average = np.sum(usable, axis=0)
    forward = _unit(average - (average @ horizontal) * horizontal)
    if forward is None:
        raise ValueError("无法从选点确定脸部朝向，请选皮肤表面的顶点")

    relative_nose = nose - middle
    nose_x = relative_nose @ horizontal
    nose_up = relative_nose - nose_x * horizontal - (relative_nose @ forward) * forward
    nose_height = float(np.linalg.norm(nose_up))
    model_up = matrix[:3, 2]
    reference_up = _unit(model_up - (model_up @ horizontal) * horizontal)
    if reference_up is None or abs(reference_up @ forward) >= 0.85:
        reference_up = np.cross(forward, horizontal)
        if reference_up @ nose_up < 0:
            reference_up = -reference_up
    upright_height = float(relative_nose @ reference_up)
    # Keep the upright projection fallback independent of the advisory warning.
    outside = abs(nose_x) > 0.5 * span
    use_upright = (
        outside or upright_height <= 0.035 * span
        or nose_height <= 0.075 * span or nose_up @ reference_up <= 0
    )
    frontal = _frontal_landmarks(matrix, right - left, relative_nose, normals, forward, view_rotation)
    suspect = True if frontal is None else frontal[-1]
    if frontal is not None and (frontal[2] @ reference_up < 0 or (outside and not suspect)):
        horizontal, forward, vertical, span, nose_x, nose_height, _suspect = frontal
    elif use_upright:
        # A steep nose normal can tilt the selection plane enough to point it down the face.
        vertical = reference_up
        candidate = np.cross(horizontal, vertical)
        forward = candidate if candidate @ forward >= 0 else -candidate
        nose_height = upright_height
    else:
        vertical = nose_up / nose_height

    plane = (coords - middle) @ np.column_stack((horizontal, forward, vertical))
    uv = np.empty((len(coords), 2), dtype=np.float32)
    gate = float(plane[list(indices), 1].min()) - 0.35 * span
    # Collinear anchors cannot map to three distinct UV positions. Keep the cheeks in place.
    if abs(nose_height) > 0.035 * span:
        height, shear = nose_height, nose_x / nose_height
    else:
        height, shear = 0.075 * span, 0.0
    uv[:, 0] = 0.5 + 0.5 / span * (plane[:, 0] - shear * plane[:, 2])
    uv[:, 1] = _CHEEK_V + (_BRIDGE_V - _CHEEK_V) / height * plane[:, 2]
    return uv, plane[:, 1], gate, forward, normal_matrix, suspect


def _skin_slots(obj, indices, *, allow_partial=False):
    by_slot = {}
    hits = {}
    landmarks = set(indices)
    for poly in obj.data.polygons:
        slot = poly.material_index
        by_slot.setdefault(slot, []).append(poly)
        hits.setdefault(slot, set()).update(landmarks.intersection(poly.vertices))

    names = {i: slot.material.name for i, slot in enumerate(obj.material_slots)
             if slot.material is not None and i in by_slot}
    eligible = {i for i, name in names.items() if not _non_skin_name(name)}
    detected = {i for i in eligible if _face_name(names[i])}
    slots = set()
    missing = False
    for index in indices:
        incident = {i for i in names if index in hits[i]}
        candidates = (incident & eligible) or incident
        if not candidates:
            if allow_partial:
                missing = True
                continue
            raise ValueError("选中的三个顶点都需要位于有材质的面上")
        slot = max(candidates, key=lambda i: (i in detected, len(hits[i]), len(by_slot[i]), -i))
        slots.add(slot)
    if not slots or slots & detected:
        slots.update(detected)
    if not slots:
        raise ValueError("脸部网格没有可用于投影的材质")
    slots.update(_skin_layers(obj, by_slot, names, slots))
    return by_slot, slots, missing


def find_custom_face_targets(obj, indices, shade=False, objects=None, *, clear_existing=None,
                             warn=None, view_rotation=None):
    """Return projection targets for the cheeks, bridge, and optional shade direction point."""
    count = 4 if shade else 3
    if len(indices) != count or len(set(indices)) != count or any(
        i < 0 or i >= len(obj.data.vertices) for i in indices
    ):
        if shade:
            raise ValueError("请依次点选左颊、右颊、鼻梁和额头的四个不同顶点")
        raise ValueError("请依次点选三个不同的顶点")
    by_slot, skin_slots, missing = _skin_slots(obj, indices[:3], allow_partial=shade)
    warnings = []
    shade_vertices = _vertices(poly for slot in skin_slots for poly in by_slot[slot]) if shade else None
    uv, depth, gate, forward, normal_matrix, suspect = _face_frame(
        obj, _points(obj), indices, shade_vertices, view_rotation=view_rotation, warn=warnings.append,
    )
    active_slots, corners = _project_corners(
        obj, by_slot, skin_slots, uv, depth, gate, forward, normal_matrix, shade
    )
    if not active_slots:
        if shade:
            warnings = [_FOREHEAD_WARNING]
        elif not suspect:
            raise ValueError("这三个点未覆盖可染色的脸部区域")
        active_slots = sorted(skin_slots)
    if not warnings and (missing or suspect and not shade):
        warnings.append(_LANDMARK_WARNING)
    if warnings and warn is not None:
        warn(warnings[0])
    targets = [(obj, active_slots, corners)]
    if shade:
        return _with_upper_eye_details(
            objects if objects is not None else [obj], targets, clear_existing=clear_existing
        )[0]
    return targets
