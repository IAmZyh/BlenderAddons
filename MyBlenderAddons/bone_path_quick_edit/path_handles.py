"""Edit the spatial control points of a pose bone's Location FCurves."""

import json
from math import isfinite

import bpy
from mathutils import Vector

from .animation_edit import (
    FRAME_TOLERANCE, _LocationKeys, _capture_pose, _properties, _restore_curve, _restore_pose, _unkeyed_values,
)


MODES = ('AUTO', 'VECTOR', 'ALIGNED', 'FREE', 'NONE')
SIDES = ('LEFT', 'RIGHT')
MODE_PROPERTY = "bone_path_quick_edit_handle_modes"
POSITION_TOLERANCE = 1e-5


def _mode_data(action):
    try:
        values = json.loads(action.get(MODE_PROPERTY, "{}"))
    except (ValueError, TypeError):
        return {}
    return values if isinstance(values, dict) else {}


def _store_modes(action, modes):
    if modes:
        action[MODE_PROPERTY] = json.dumps(modes, ensure_ascii=False, separators=(",", ":"))
    elif MODE_PROPERTY in action:
        del action[MODE_PROPERTY]


def _mode_key(bone, slot, frame):
    return json.dumps((getattr(slot, "handle", 0), bone.name, float(frame)), ensure_ascii=False, separators=(",", ":"))


def _no_handle_key(bone, slot, frame):
    # Path marker times use this precision, even when Blender stores a subframe as a float.
    return _mode_key(bone, slot, round(float(frame), 5))


def point_mode(bone, frame):
    animation = bone.id_data.animation_data
    if animation is None or animation.action is None:
        return None
    key = _no_handle_key(bone, getattr(animation, "action_slot", None), frame)
    return 'NONE' if _mode_data(animation.action).get(key) == 'NONE' else None


def mark_no_handles(bone, frame):
    mark_no_handles_many(bone, (frame,))


def mark_no_handles_many(bone, frames):
    frames = tuple(frames)
    if not all(isfinite(frame) for frame in frames):
        raise ValueError("无法确定有效的关键帧")
    access = _LocationKeys(bone.id_data, bone)
    if access.action is None:
        raise ValueError("当前骨骼没有可编辑的动作")
    modes = _mode_data(access.action)
    for frame in frames:
        modes[_no_handle_key(bone, access.slot, frame)] = 'NONE'
    _store_modes(access.action, modes)


def _get_handle(key, side):
    return getattr(key, "handle_" + side.lower())


def _handle_to_one_third(key, neighbor, side):
    width = (neighbor.co.x - key.co.x) / 3
    handle = _get_handle(key, side)
    length = handle.x - key.co.x
    if length * width > 0:
        return key.co.y + (handle.y - key.co.y) * (width / length)
    return (2 * key.co.y + neighbor.co.y) / 3


class _PathKeys:
    def __init__(self, bone, frame):
        if not isfinite(frame):
            raise ValueError("无法确定有效的关键帧")
        armature = bone.id_data
        if armature.library or not getattr(armature, "is_editable", True):
            raise ValueError("当前骨架是只读的，无法编辑路径手柄")
        if bone.bone.use_connect or armature.data.pose_position != 'POSE':
            raise ValueError("该骨骼的位置无法独立设置，请选择可移动的姿态控制器")

        self.access = _LocationKeys(armature, bone)
        self.axes = self.access.writable_axes()
        if self.access.fcurves is None:
            raise ValueError("请先为该骨骼设置相邻的位置关键帧")
        self.curves = [self.access.fcurves.find(self.access.path, index=index) for index in range(3)]
        self.points = [curve.keyframe_points if curve is not None else () for curve in self.curves]
        self.frames = next((tuple(key.co.x for key in points) for points in self.points if points), ())
        if len(self.frames) < 2:
            raise ValueError("请先为该骨骼设置至少两个位置关键帧")
        if any(last <= first for first, last in zip(self.frames, self.frames[1:])):
            raise ValueError("该骨骼的位置通道包含重复或未排序的关键帧")
        for axis, points in enumerate(self.points):
            if points and tuple(key.co.x for key in points) != self.frames:
                raise ValueError("该骨骼的 XYZ 位置关键帧未对齐，请先统一各位置通道的关键帧")
            if points and axis not in self.axes:
                raise ValueError("该骨骼有已锁定的位置动画通道，请先解锁再编辑路径手柄")
        self.index = min(range(len(self.frames)), key=lambda index: abs(self.frames[index] - frame))
        if abs(self.frames[self.index] - frame) > FRAME_TOLERANCE:
            raise ValueError("所选帧缺少位置关键帧，请先为该帧插入位置关键帧")
        self.center = self.position(self.index)
        self.mode_key = _mode_key(bone, self.access.slot, self.frames[self.index])
        self.no_handle_key = _no_handle_key(bone, self.access.slot, self.frames[self.index])

    def position(self, index):
        return Vector(tuple(
            points[index].co.y if points else self.access.bone.location[axis]
            for axis, points in enumerate(self.points)
        ))

    def neighbor(self, side):
        index = self.index + (-1 if side == 'LEFT' else 1)
        return index if 0 <= index < len(self.frames) else None

    def control(self, index, neighbor, side):
        first = min(index, neighbor)
        return Vector(tuple(
            _handle_to_one_third(points[index], points[neighbor], side)
            if points and points[first].interpolation == 'BEZIER'
            else (2 * points[index].co.y + points[neighbor].co.y) / 3
            if points else self.access.bone.location[axis]
            for axis, points in enumerate(self.points)
        ))

    def info(self, *, include_hidden=False):
        modes = _mode_data(self.access.action)
        hidden = modes.get(self.no_handle_key) == 'NONE'
        if hidden and not include_hidden:
            return 'NONE', tuple(self.center), None, None
        controls = []
        types = set()
        is_prepared = True
        for side in SIDES:
            neighbor = self.neighbor(side)
            if neighbor is None:
                controls.append(None)
                continue
            controls.append(tuple(self.control(self.index, neighbor, side)))
            for points in self.points:
                if not points:
                    continue
                selected = points[self.index]
                if points[min(self.index, neighbor)].interpolation == 'BEZIER':
                    handle_type = getattr(selected, "handle_" + side.lower() + "_type")
                    types.add(handle_type)
                    width = (self.frames[neighbor] - self.frames[self.index]) / 3
                    is_prepared &= handle_type == 'FREE' and abs(
                        _get_handle(selected, side).x - selected.co.x - width
                    ) <= max(1e-5, abs(selected.co.x) * 1e-7)
                else:
                    types.add('VECTOR')
                    is_prepared = False

        mode = modes.get(self.mode_key) if is_prepared and not hidden else None
        if mode not in {'AUTO', 'VECTOR', 'ALIGNED', 'FREE'}:
            if types <= {'AUTO', 'AUTO_CLAMPED'}:
                mode = 'AUTO'
            elif types == {'VECTOR'}:
                mode = 'VECTOR'
            elif types == {'ALIGNED'}:
                mode = 'ALIGNED'
            else:
                mode = 'FREE'
        return mode, tuple(self.center), *controls

    def _check_spans(self, sides):
        bone_path = self.access.bone.path_from_id()
        other_frames = {
            key.co.x
            for curve in self.access.fcurves
            if curve.data_path != self.access.path and curve.data_path.startswith((bone_path + ".", bone_path + "["))
            for key in curve.keyframe_points
        }
        for side in sides:
            start, end = sorted((self.frames[self.index], self.frames[self.neighbor(side)]))
            if any(start + FRAME_TOLERANCE < frame < end - FRAME_TOLERANCE for frame in other_frames):
                raise ValueError("相邻路径段内还有该骨骼的其他关键帧，请先为这些帧补齐位置关键帧")

    def _make_static_curve(self, axis):
        curve = self.curves[axis]
        if curve is None:
            curve = self.access.fcurves.new(self.access.path, index=axis)
            self.curves[axis] = curve
        curve.keyframe_points.add(len(self.frames))
        for key, frame in zip(curve.keyframe_points, self.frames):
            key.co = frame, self.center[axis]
            key.interpolation = 'LINEAR'
        return curve

    def write(self, mode, controls, sides):
        self._check_spans(sides)
        context = bpy.context
        scene = context.scene
        if self.access.armature.name not in context.view_layer.objects:
            raise ValueError("当前视图层无法编辑该骨架")
        before_curves = tuple(self.curves)
        before_keys = [[_properties(key) for key in self.points[axis]] for axis in range(3)]
        action = self.access.action
        original_modes = action.get(MODE_PROPERTY)
        planned = []
        for side in sides:
            neighbor = self.neighbor(side)
            opposite = 'RIGHT' if side == 'LEFT' else 'LEFT'
            control = controls[SIDES.index(side)]
            if mode == 'VECTOR':
                # Match the span slope at its other end for Blender's continuous acceleration smoothing.
                other = self.position(neighbor).lerp(self.center, 1 / 3)
            else:
                other = self.control(neighbor, self.index, opposite)
            planned.append((side, neighbor, control, opposite, other))

        time = scene.frame_current, scene.frame_subframe
        snapshot = tuple(_capture_pose(scene))
        scene.frame_set(time[0], subframe=time[1])
        unkeyed = tuple(_unkeyed_values(snapshot))
        try:
            native = {(self.index, side): mode for side in SIDES} if mode in {'AUTO', 'VECTOR'} else {}
            for axis in self.axes:
                curve = self.curves[axis] if self.points[axis] else self._make_static_curve(axis)
                fixed = {}
                changed_segments = set()
                for side, neighbor, control, opposite, other in planned:
                    here, there = self.frames[self.index], self.frames[neighbor]
                    if not native:
                        fixed[self.index, side] = here + (there - here) / 3, control[axis]
                    fixed[neighbor, opposite] = there + (here - there) / 3, other[axis]
                    changed_segments.add(min(neighbor, self.index))
                for index in changed_segments:
                    curve.keyframe_points[index].interpolation = 'BEZIER'
                _apply_controls(curve, fixed, native, before_keys[axis])

            modes = _mode_data(action)
            if modes.get(self.no_handle_key) == 'NONE':
                del modes[self.no_handle_key]
            if native:
                modes.pop(self.mode_key, None)
            else:
                modes[self.mode_key] = mode
            _store_modes(action, modes)
        except Exception:
            for axis in self.axes:
                if before_curves[axis] is not None:
                    _restore_curve(before_curves[axis], before_keys[axis])
                elif self.curves[axis] is not None:
                    self.access.fcurves.remove(self.curves[axis])
            if original_modes is not None:
                action[MODE_PROPERTY] = original_modes
            elif MODE_PROPERTY in action:
                del action[MODE_PROPERTY]
            raise
        finally:
            action.update_tag()
            self.access.armature.update_tag(refresh={'OBJECT'})
            scene.frame_set(time[0], subframe=time[1])
            _restore_pose(unkeyed)
            context.view_layer.update()


def _apply_controls(curve, fixed, native, original):
    points = curve.keyframe_points
    protected = {
        (index, side): key["handle_" + side.lower()]
        for index, key in enumerate(original)
        for side in SIDES
        if (index, side) not in fixed and (index, side) not in native
    }
    # Recalculation may move automatic handles beyond the edited spans. Freeze only displaced ones.
    while True:
        for (index, side), mode in native.items():
            setattr(points[index], "handle_" + side.lower() + "_type", mode)
        for index, side in fixed:
            setattr(points[index], "handle_" + side.lower() + "_type", 'FREE')
        for (index, side), point in fixed.items():
            setattr(points[index], "handle_" + side.lower(), point)
        curve.update()
        changed = {
            (index, side): point for (index, side), point in protected.items()
            if tuple(_get_handle(points[index], side)) != point
        }
        if not changed:
            return
        if changed.keys() <= fixed.keys():
            raise ValueError("Blender 无法保持其他路径段的手柄位置，已取消修改")
        fixed.update(changed)


def _aligned(center, left, right):
    if left is None or right is None:
        return left, right
    left_delta, right_delta = center - left, right - center
    direction = right_delta + left_delta
    if not direction.length:
        direction = right_delta if right_delta.length else left_delta
    direction.normalize()
    return center - direction * left_delta.length, center + direction * right_delta.length


def read_handles(bone, frame):
    """Return (mode, center, left, right) in absolute pose-bone Location coordinates."""
    if point_mode(bone, frame) == 'NONE':
        access = _LocationKeys(bone.id_data, bone)
        center = list(bone.location)
        if access.fcurves is not None:
            for axis in range(3):
                curve = access.fcurves.find(access.path, index=axis)
                if curve is not None and curve.keyframe_points:
                    center[axis] = curve.evaluate(frame)
        return 'NONE', tuple(center), None, None
    return _PathKeys(bone, frame).info()


def writable_handle_axes(bone, frame):
    return _PathKeys(bone, frame).axes


def set_handle_mode(bone, frame, mode):
    if mode not in MODES:
        raise ValueError("未知的路径手柄类型")
    if mode == 'NONE':
        mark_no_handles(bone, frame)
        return read_handles(bone, frame)
    path = _PathKeys(bone, frame)
    _old_mode, local_center, local_left, local_right = path.info(include_hidden=True)
    neighbors = [path.neighbor(side) for side in SIDES]
    left = Vector(local_left) if local_left is not None else None
    right = Vector(local_right) if local_right is not None else None
    controls = _aligned(Vector(local_center), left, right) if mode == 'ALIGNED' else (left, right)
    path.write(mode, controls, tuple(side for side, index in zip(SIDES, neighbors) if index is not None))
    return read_handles(bone, frame)


def preview_handle(info, side, local_xyz):
    """Return a drag preview without modifying Blender data."""
    mode, local_center, left, right = info
    if mode not in {'ALIGNED', 'FREE'}:
        raise ValueError("请先将手柄类型切换为对齐或自由")
    if side not in SIDES:
        raise ValueError("未知的路径手柄方向")
    control = Vector(local_xyz)
    if len(control) != 3 or not all(isfinite(component) for component in control):
        raise ValueError("无法确定有效的手柄位置")
    controls = [left, right]
    index = SIDES.index(side)
    if controls[index] is None:
        raise ValueError("该路径端点没有此侧手柄")
    controls[index] = tuple(control)
    opposite = controls[1 - index]
    center = Vector(local_center)
    delta = control - center
    if mode == 'ALIGNED' and opposite is not None and delta.length:
        controls[1 - index] = tuple(center - delta.normalized() * (Vector(opposite) - center).length)
    return mode, local_center, *controls


def move_handle(bone, frame, side, local_xyz):
    path = _PathKeys(bone, frame)
    info = path.info()
    mode, center, left, right = preview_handle(info, side, local_xyz)
    controls = [left, right]
    for control in controls:
        if control is not None and any(index not in path.axes and abs(value - center[index]) > POSITION_TOLERANCE
                                       for index, value in enumerate(control)):
            raise ValueError("手柄目标超出未锁定坐标轴的可移动范围")
    sides = tuple(name for name, control in zip(SIDES, controls) if control is not None) if mode == 'ALIGNED' else (side,)
    path.write(mode, controls, sides)
    return read_handles(bone, frame)
