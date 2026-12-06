"""Resolve animation sources and copy evaluated geometry at timeline frames."""

from collections import defaultdict
from typing import NamedTuple

import bpy
import numpy as np

from .surface_color import resolve_style


_SURFACES = {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}


def _animation_owners(obj):
    yield obj
    if obj.data is not None:
        yield obj.data
        keys = getattr(obj.data, 'shape_keys', None)
        if keys is not None:
            yield keys
    for modifier in obj.modifiers:
        if modifier.type == 'NODES' and modifier.node_group:
            yield modifier.node_group


def _constraint_targets(constraints):
    for constraint in constraints:
        for name in ('target', 'pole_target', 'space_object'):
            target = getattr(constraint, name, None)
            if target is not None:
                yield target
        for item in getattr(constraint, 'targets', ()):
            if item.target:
                yield item.target


def _object_inputs(obj):
    if obj.parent:
        yield obj.parent
    yield from _constraint_targets(obj.constraints)
    if obj.pose is not None:
        for bone in obj.pose.bones:
            yield from _constraint_targets(bone.constraints)
    for modifier in obj.modifiers:
        if modifier.type in {'ARMATURE', 'MESH_DEFORM', 'LATTICE', 'HOOK', 'CURVE'}:
            if modifier.object:
                yield modifier.object
        elif modifier.type == 'SURFACE_DEFORM' and modifier.target:
            yield modifier.target
    for owner in _animation_owners(obj):
        animation = getattr(owner, 'animation_data', None)
        if animation:
            for fcurve in animation.drivers:
                for variable in fcurve.driver.variables:
                    for target in variable.targets:
                        if isinstance(target.id, bpy.types.Object):
                            yield target.id


def resolve_targets(context, source):
    """Find selectable surfaces driven by a rig, including a separate deform rig."""
    if source is None:
        return []
    if source.type in _SURFACES:
        return [source]

    dependents = defaultdict(set)
    widgets = set()
    for obj in context.scene.objects:
        for parent in set(_object_inputs(obj)):
            dependents[parent].add(obj)
        if obj.pose:
            widgets.update(b.custom_shape for b in obj.pose.bones if b.custom_shape)

    connected = {source}
    pending = [source]
    while pending:
        parent = pending.pop()
        children = dependents[parent] - connected
        connected.update(children)
        pending.extend(children)
    return [obj for obj in context.view_layer.objects
            if obj in connected and obj.type in _SURFACES and obj not in widgets]


def _has_action(owner):
    action = owner.action
    if action is None:
        return False
    if getattr(action, 'is_action_layered', False):
        slot = owner.action_slot
        if not slot:
            return False
        for layer in action.layers:
            for strip in layer.strips:
                if strip.type == 'KEYFRAME':
                    bag = strip.channelbag(slot)
                    if bag and len(bag.fcurves):
                        return True
        return False
    return bool(len(getattr(action, 'fcurves', ())))


def _has_strips(strips):
    for strip in strips:
        if not strip.mute:
            if strip.type == 'CLIP' and _has_action(strip):
                return True
            if strip.type == 'META' and _has_strips(strip.strips):
                return True
    return False


def _is_animated(owner):
    animation = getattr(owner, 'animation_data', None)
    if not animation:
        return False
    if _has_action(animation) or any(not f.mute for f in animation.drivers):
        return True
    return animation.use_nla and any(
        not track.mute and _has_strips(track.strips) for track in animation.nla_tracks
    )


def has_animation(source, targets):
    """Check the selected object, its geometry, and upstream animation inputs."""
    seen = set()
    pending = list(targets)
    if source is not None:
        pending.append(source)
    while pending:
        obj = pending.pop()
        if obj in seen:
            continue
        seen.add(obj)
        if any(_is_animated(owner) for owner in _animation_owners(obj)):
            return True
        pending.extend(set(_object_inputs(obj)) - seen)
    return False


def sample_frames(start, end, step):
    if end < start:
        raise ValueError("结束帧必须大于或等于起始帧")
    if step < 1:
        raise ValueError("帧间隔必须至少为 1")
    frames = list(range(start, end + 1, step))
    if frames[-1] != end:
        frames.append(end)
    return frames


def frame_opacity(frame, start, end, first, last):
    if start == end or frame == start:
        return first
    if frame == end:
        return last
    return first + (last - first) * ((frame - start) / (end - start))


class ColoredPart(NamedTuple):
    positions: np.ndarray
    triangles: np.ndarray
    style: object
    uvs: np.ndarray | None
    colors: np.ndarray | None


def _uv_coordinates(mesh, name):
    layers = mesh.uv_layers
    layer = layers.get(name) if name else next((uv for uv in layers if uv.active_render), layers.active)
    if layer is None:
        return None
    values = np.empty((len(mesh.loops), 2), dtype=np.float32)
    layer.uv.foreach_get('vector', values.ravel())
    return values


def _attribute_colors(mesh, name):
    attributes = mesh.color_attributes
    if name:
        attribute = attributes.get(name)
    else:
        index = attributes.render_color_index
        attribute = attributes[index] if 0 <= index < len(attributes) else attributes.active_color
    if attribute is None:
        return None
    values = np.empty((len(attribute.data), 4), dtype=np.float32)
    attribute.data.foreach_get('color', values.ravel())
    return attribute.domain, values


def _material_parts(obj, mesh, points, flip_winding):
    # Keep UVs and colors on face corners so islands and hard color boundaries
    # can share a mesh vertex without sharing its texture coordinates.
    tris = mesh.loop_triangles
    material_ids = np.empty(len(tris), dtype=np.int32)
    tris.foreach_get('material_index', material_ids)
    corners = np.empty((len(tris), 3), dtype=np.int32)
    tris.foreach_get('loops', corners.ravel())
    if flip_winding:
        corners = corners[:, ::-1]
    corner_vertices = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get('vertex_index', corner_vertices)

    uv_layers = {}
    color_layers = {}
    result = []
    slots = obj.material_slots
    for slot in np.unique(material_ids):
        material = slots[int(slot)].material if 0 <= slot < len(slots) else None
        style = resolve_style(obj, material)
        corners_in_slot = corners[material_ids == slot]
        uvs = colors = None
        if style.image is not None:
            if style.uv_name not in uv_layers:
                uv_layers[style.uv_name] = _uv_coordinates(mesh, style.uv_name)
            uvs = uv_layers[style.uv_name]
        if style.attribute_name is not None:
            if style.attribute_name not in color_layers:
                color_layers[style.attribute_name] = _attribute_colors(mesh, style.attribute_name)
            colors = color_layers[style.attribute_name]

        if uvs is not None or (colors is not None and colors[0] == 'CORNER'):
            used, indices = np.unique(corners_in_slot, return_inverse=True)
            vertex_ids = corner_vertices[used]
            if uvs is not None:
                uvs = uvs[used]
                transform = getattr(style, 'uv_transform', None)
                if transform is not None:
                    matrix = np.asarray(transform, dtype=np.float32)
                    uvs = uvs @ matrix[:2, :2].T + matrix[:2, 2]
        else:
            vertex_ids, indices = np.unique(corner_vertices[corners_in_slot], return_inverse=True)
        if colors is not None:
            domain, values = colors
            colors = values[used if domain == 'CORNER' else vertex_ids]
            if not getattr(style, 'use_attribute_alpha', False):
                colors[:, 3] = 1.0
        result.append(ColoredPart(points[vertex_ids], indices.reshape(-1, 3).astype(np.int32),
                                  style, uvs, colors))
    return result


def _copy_surface(evaluated, use_surface_color):
    # Mesh objects already expose the evaluated result, including all modifiers.
    temporary = evaluated.type != 'MESH'
    mesh = evaluated.to_mesh() if temporary else evaluated.data
    if mesh is None:
        return []
    try:
        mesh.calc_loop_triangles()
        if not mesh.loop_triangles:
            return []
        vertices = np.empty((len(mesh.vertices), 3), dtype=np.float32)
        mesh.vertices.foreach_get('co', vertices.ravel())
        matrix = np.asarray(evaluated.matrix_world, dtype=np.float32)
        points = vertices @ matrix[:3, :3].T
        points += matrix[:3, 3]
        flip_winding = np.linalg.det(matrix[:3, :3]) < 0.0
        if use_surface_color:
            return _material_parts(evaluated, mesh, points, flip_winding)
        triangles = np.empty((len(mesh.loop_triangles), 3), dtype=np.int32)
        mesh.loop_triangles.foreach_get('vertices', triangles.ravel())
        if flip_winding:
            triangles[:, [1, 2]] = triangles[:, [2, 1]]
        return [(points, triangles)]
    finally:
        if temporary:
            evaluated.to_mesh_clear()


def _capture_frame(context, targets, use_surface_color):
    depsgraph = context.evaluated_depsgraph_get()
    parts = []
    for original in targets:
        if original.visible_get(view_layer=context.view_layer):
            parts.extend(_copy_surface(original.evaluated_get(depsgraph), use_surface_color))
    return parts


def capture(context, targets, frames, on_frame, *, use_surface_color=False):
    """Stream one frame at a time. The callback receives independent NumPy arrays."""
    scene = context.scene
    frame, subframe = scene.frame_current, scene.frame_subframe
    # Blender exposes negative times with a negative fractional part, while
    # frame_set accepts only a nonnegative subframe.
    if subframe < 0.0:
        frame -= 1
        subframe += 1.0
    try:
        for number in frames:
            scene.frame_set(number)
            on_frame(number, _capture_frame(context, targets, use_surface_color))
    finally:
        scene.frame_set(frame, subframe=subframe)
