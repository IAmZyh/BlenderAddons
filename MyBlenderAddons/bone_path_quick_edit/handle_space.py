"""Map a pose bone's location handles to and from the 3D viewport."""

from dataclasses import dataclass, replace

from bpy_extras.view3d_utils import location_3d_to_region_2d
from mathutils import Matrix, Vector

from . import path_handles
from .animation_edit import _capture_pose, _restore_pose, _set_time, _unkeyed_values, _world_point


_reading = False


def is_reading():
    return _reading


@dataclass(frozen=True)
class HandleView:
    origin: tuple
    coordinates: tuple
    basis: Matrix
    inverse: Matrix

    @property
    def mode(self):
        return self.coordinates[0]

    def to_world(self, local):
        if local is None:
            return None
        delta = Vector(local) - Vector(self.coordinates[1])
        return tuple(Vector(self.origin) + self.basis @ delta)

    @property
    def left(self):
        return self.to_world(self.coordinates[2])

    @property
    def right(self):
        return self.to_world(self.coordinates[3])

    def to_local(self, world):
        delta = Vector(world) - Vector(self.origin)
        return tuple(Vector(self.coordinates[1]) + self.inverse @ delta)

    def preview(self, side, world):
        coordinates = path_handles.preview_handle(self.coordinates, side, self.to_local(world))
        return replace(self, coordinates=coordinates)


def location_basis(context, bone, frame, axes, head_tail):
    scene = context.scene
    current = scene.frame_current + scene.frame_subframe
    change_time = current != frame
    unkeyed = ()
    location = None
    columns = [Vector((0, 0, 0)) for _ in range(3)]

    def world_point():
        return _world_point(context, bone.id_data, bone.name, head_tail)

    try:
        if change_time:
            snapshot = tuple(_capture_pose(scene))
            _set_time(scene, current)
            unkeyed = tuple(_unkeyed_values(snapshot))
            _set_time(scene, frame)
        location = bone.location.copy()
        for axis in axes:
            step = 0.001 * max(1.0, abs(location[axis]))
            candidate = location.copy()
            candidate[axis] += step
            bone.location = candidate
            ahead = world_point()
            candidate[axis] = location[axis] - step
            bone.location = candidate
            columns[axis] = (ahead - world_point()) / (2 * step)
    finally:
        if location is not None:
            bone.location = location
        if change_time:
            _set_time(scene, current)
            _restore_pose(unkeyed)
        context.view_layer.update()

    scale = max(column.length_squared for column in columns)
    if scale < 1e-16:
        raise ValueError("该骨骼受约束，位置控制柄无法影响路径")
    basis = Matrix(columns).transposed()
    transpose = basis.transposed()
    # The regularized inverse also supports bones with locked position axes.
    gram = basis @ transpose
    for axis in range(3):
        gram[axis][axis] += scale * 1e-7
    return basis, transpose @ gram.inverted()


def build_handle_view(context, bone, path, frame, info=None):
    global _reading
    origin = next((point for time, point in path.markers if time == frame), None)
    if origin is None:
        raise ValueError("请刷新路径后重新选择关键帧")
    coordinates = info if info is not None else path_handles.read_handles(bone, frame)
    axes = path_handles.writable_handle_axes(bone, frame)
    if coordinates[2] is None and coordinates[3] is None:
        raise ValueError("需要至少一个相邻的位置关键帧")
    _reading = True
    try:
        basis, inverse = location_basis(context, bone, frame, axes, float(path.request[2] == 'TAIL'))
    finally:
        _reading = False
    return HandleView(origin, coordinates, basis, inverse)


def handle_screen_points(context, view):
    region = context.region
    region_data = context.region_data
    if region is None or region_data is None:
        return None, None, None

    def project(point):
        if point is not None:
            return location_3d_to_region_2d(region, region_data, Vector(point))
        return None

    center = project(view.origin)
    if center is None:
        return None, None, None
    left, right = project(view.left), project(view.right)
    spacing = 17.0 * context.preferences.system.ui_scale
    if left is not None and (left - center).length < spacing:
        left = center - Vector((spacing, 0))
    if right is not None and (right - center).length < spacing:
        right = center + Vector((spacing, 0))
    if left is not None and right is not None and (left - right).length < spacing * 0.6:
        right += Vector((0, spacing * 0.6))
    return center, left, right
