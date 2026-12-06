"""Insert location keys without reshaping the existing motion path."""

from bisect import bisect_left
from ctypes import c_float
from math import isfinite

from . import path_handles
from .animation_edit import (
    FRAME_TOLERANCE, _LocationKeys, _capture_pose, _position_tolerance, _properties, _restore_curve,
    _restore_pose, _set_time, _unkeyed_values, _world_point,
)


NATIVE_KEY_SPACING = c_float(0.01).value


def _nearest_distance(frame, sorted_frames):
    index = bisect_left(sorted_frames, frame)
    neighbors = sorted_frames[max(0, index - 1):index + 1]
    return min((abs(time - frame) for time in neighbors), default=float('inf'))


def _validated_frames(access, frames):
    normalized = []
    try:
        for value in frames:
            frame = float(value)
            if not isfinite(frame) or not -1048574 <= frame <= 1048574:
                raise ValueError("关键帧超出 Blender 支持的帧范围")
            normalized.append(c_float(frame).value)
    except TypeError as error:
        raise ValueError("无法确定有效的关键帧") from error
    if not normalized:
        raise ValueError("请指定至少一个新增关键帧")

    ordered = sorted(normalized)
    if any(right - left <= NATIVE_KEY_SPACING for left, right in zip(ordered, ordered[1:])):
        raise ValueError("新增关键帧的间距过小，Blender 需要超过 0.01 帧")
    existing = sorted(access.bone_key_times())
    for frame in normalized:
        distance = _nearest_distance(frame, existing)
        if distance <= FRAME_TOLERANCE:
            raise ValueError("该骨骼在指定帧已有关键帧，请选择空白帧")
        if distance <= NATIVE_KEY_SPACING:
            raise ValueError("新增帧与已有关键帧的间距过小，Blender 需要超过 0.01 帧")
    return tuple(normalized)


def validate_insert_frames(bone, frames):
    """Return Blender-representable target times or raise on key collisions."""
    return _validated_frames(_LocationKeys(bone.id_data, bone), frames)


def _mix(a, b, factor):
    return tuple(x + (y - x) * factor for x, y in zip(a, b))


def _subdivide(a, b, c, d, factor):
    ab, bc, cd = _mix(a, b, factor), _mix(b, c, factor), _mix(c, d, factor)
    abc, bcd = _mix(ab, bc, factor), _mix(bc, cd, factor)
    return ab, abc, _mix(abc, bcd, factor), bcd, cd


def _effective_bezier(previous, following):
    a, d = previous["co"], following["co"]
    b, c = previous["handle_right"], following["handle_left"]
    width = d[0] - a[0]
    right_length, left_length = b[0] - a[0], d[0] - c[0]
    if right_length < 0 or left_length < 0:
        raise ValueError("位置曲线的手柄时间无效，无法保持原路径")

    # Blender clamps each outward handle to the span width and scales its Y by the same factor.
    if right_length > width:
        b = _mix(a, b, width / right_length)
    if left_length > width:
        c = _mix(d, c, width / left_length)
    return a, b, c, d


def _time_factor(controls, frame):
    a, b, c, d = (point[0] for point in controls)
    width = d - a
    first, second, target = (b - a) / width, (c - a) / width, (frame - a) / width
    low, high = 0.0, 1.0
    for _ in range(48):
        middle = (low + high) / 2
        remaining = 1 - middle
        time = middle * (3 * remaining * (remaining * first + middle * second) + middle * middle)
        if time < target:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def _value_tolerance(value):
    return max(1e-5, 2e-6 * abs(value))


def _hold_curve_controls(curve, fixed, original):
    points = curve.keyframe_points
    last = len(points) - 1
    ignored = {}
    for index, key in enumerate(points):
        extrapolates_by_handle = curve.extrapolation == 'LINEAR' and key.interpolation not in {'CONSTANT', 'LINEAR'}
        left_used = points[index - 1].interpolation == 'BEZIER' if index else extrapolates_by_handle
        right_used = key.interpolation == 'BEZIER' if index != last else extrapolates_by_handle
        for side, used in (('LEFT', left_used), ('RIGHT', right_used)):
            if not used and (index, side) not in fixed:
                ignored[index, side] = getattr(key, "handle_" + side.lower() + "_type")
    path_handles._apply_controls(curve, fixed, ignored, original)


class _CurveBatchInsertion:
    def __init__(self, curve, frames):
        self.curve = curve
        self.before = [_properties(key) for key in curve.keyframe_points]
        times = [key["co"][0] for key in self.before]
        if any(last <= first for first, last in zip(times, times[1:])):
            raise ValueError("该位置通道存在重复或未排序的关键帧")
        requested = {c_float(frame).value for frame in frames}
        cuts = sorted(frame for frame in requested if _nearest_distance(frame, times) > FRAME_TOLERANCE)
        self.values = {frame: curve.evaluate(frame) for frame in cuts}
        self.final_times = sorted(times + cuts)
        self.indices = {time: index for index, time in enumerate(self.final_times)}
        self.fixed = {}
        self.interpolations = {}
        self.samples = self.values.copy()
        grouped = {}
        for frame in cuts:
            index = self.indices[frame]
            neighbors = self.final_times[max(0, index - 1):index + 2]
            if any(0 < abs(frame - time) <= NATIVE_KEY_SPACING for time in neighbors):
                raise ValueError("位置通道的插帧间距过小，Blender 需要超过 0.01 帧")
            for side in ('LEFT', 'RIGHT'):
                self.fixed[index, side] = (frame, self.values[frame])
            grouped.setdefault(bisect_left(times, frame), []).append(frame)
        for index, span_frames in grouped.items():
            self._prepare_span(index, times, span_frames)

    def _prepare_span(self, index, times, cuts):
        if 0 < index < len(times):
            before, after = self.before[index - 1], self.before[index]
            interpolation = before["interpolation"]
            if interpolation == 'BEZIER':
                self._prepare_bezier(before, after, cuts)
            elif interpolation not in {'LINEAR', 'CONSTANT'}:
                raise ValueError("此位置通道的插值无法保形拆分，请先使用线性、恒定或贝塞尔插值")
            boundaries = [times[index - 1], *cuts, times[index]]
        else:
            endpoint = self.before[0 if index == 0 else -1]
            endpoint_time = endpoint["co"][0]
            constant = self.curve.extrapolation == 'CONSTANT' or endpoint["interpolation"] == 'CONSTANT'
            interpolation = 'CONSTANT' if constant else 'LINEAR'
            if index == len(times):
                if not constant and endpoint["interpolation"] == 'BEZIER':
                    start, end = endpoint["co"], (cuts[0], self.values[cuts[0]])
                    self.fixed[self.indices[endpoint_time], 'RIGHT'] = _mix(start, end, 1 / 3)
                    self.fixed[self.indices[cuts[0]], 'LEFT'] = _mix(start, end, 2 / 3)
                else:
                    if len(times) == 1 and not constant and endpoint["interpolation"] != 'LINEAR':
                        raise ValueError("无法保留此单关键帧位置通道两侧的外推形状")
                    self.interpolations[endpoint_time] = interpolation
            boundaries = sorted([endpoint_time, *cuts])
        for frame in cuts:
            self.interpolations[frame] = interpolation

        for start, end in zip(boundaries, boundaries[1:]):
            for factor in (0.15, 0.37, 0.59, 0.81):
                sample = start + (end - start) * factor
                self.samples[sample] = self.curve.evaluate(sample)

    def _prepare_bezier(self, before, after, cuts):
        controls = _effective_bezier(before, after)
        a, _, _, d = controls
        times = [a[0], *cuts, d[0]]
        factors = [0.0, *(_time_factor(controls, frame) for frame in cuts), 1.0]
        subdivided = [_subdivide(*controls, factor) for factor in factors]
        for frame, (_, _, center, _, _) in zip(cuts, subdivided[1:-1]):
            value = self.values[frame]
            if abs(value - center[1]) > _value_tolerance(value):
                raise ValueError("无法在此帧精确拆分贝塞尔位置曲线")
        for index, (start, end) in enumerate(zip(times, times[1:])):
            left, right = subdivided[index:index + 2]
            width = factors[index + 1] - factors[index]
            # De Casteljau gives the derivative as three times the distance between the inner points.
            outgoing = tuple(center + width * (high - low) for center, high, low in zip(left[2], left[3], left[1]))
            incoming = tuple(center - width * (high - low) for center, high, low in zip(right[2], right[3], right[1]))
            if any(not start <= c_float(point[0]).value <= end for point in (outgoing, incoming)):
                raise ValueError("此范围的贝塞尔手柄时间交叉，无法在保持原路径时插入关键帧")
            self.fixed[self.indices[start], 'RIGHT'] = outgoing
            self.fixed[self.indices[end], 'LEFT'] = incoming

    def apply(self):
        curve = self.curve
        points = curve.keyframe_points
        for frame, value in self.values.items():
            points.insert(frame, value, options={'FAST'})
        if tuple(key.co.x for key in points) != tuple(self.final_times):
            raise ValueError("Blender 未能在指定空白帧新增位置关键帧")
        for frame, interpolation in self.interpolations.items():
            points[self.indices[frame]].interpolation = interpolation
        original = iter(self.before)
        previous_controls = [_properties(key) if key.co.x in self.values else next(original) for key in points]
        _hold_curve_controls(curve, self.fixed, previous_controls)
        if any(abs(curve.evaluate(frame) - value) > _value_tolerance(value) for frame, value in self.samples.items()):
            raise ValueError("Blender 无法保持插帧后的原位置曲线，已取消新增")


class _CurveInsertion(_CurveBatchInsertion):
    def __init__(self, curve, frame):
        super().__init__(curve, (frame,))


def _constant_keys(curve, frames, value):
    curve.keyframe_points.add(len(frames))
    for key, frame in zip(curve.keyframe_points, frames):
        key.co = frame, value
        key.interpolation = 'LINEAR'
    curve.update()


def insert_on_path(context, bone, frame, head_tail=0.0):
    """Insert a position marker on the authored path and return its original world position."""
    return insert_many_on_path(context, bone, (frame,), head_tail)[0][1]


def insert_many_on_path(context, bone, frames, head_tail=0.0):
    """Insert markers without changing the path, returning (frame, world position) pairs."""
    armature = bone.id_data
    scene = context.scene
    if armature.library or not getattr(armature, "is_editable", True) or armature.name not in context.view_layer.objects:
        raise ValueError("当前视图层无法编辑该骨架")
    if bone.bone.use_connect or armature.data.pose_position != 'POSE':
        raise ValueError("该骨骼的位置无法独立设置，请选择可移动的姿态控制器")
    access = _LocationKeys(armature, bone)
    targets = _validated_frames(access, frames)
    axes = access.writable_axes()
    existing_frames = sorted(access.bone_key_times(include_muted=False))
    if not existing_frames:
        raise ValueError("该骨骼没有可保形插入的动作曲线，请先设置关键帧")
    frames = sorted(set(existing_frames).union(targets))
    # Pin the surrounding displayed markers even if their original Location axes were staggered.
    adjacent = set(targets)
    for frame in targets:
        index = bisect_left(existing_frames, frame)
        adjacent.update(existing_frames[max(0, index - 1):index + 1])
    cuts = sorted(adjacent)
    ordered_targets = sorted(targets)
    axis_plans = []
    for axis in axes:
        curve = access.fcurves.find(access.path, index=axis)
        plan = _CurveBatchInsertion(curve, cuts) if curve is not None and curve.keyframe_points else None
        axis_plans.append((axis, curve, plan))

    action = access.action
    marker_property = path_handles.MODE_PROPERTY
    old_modes = action.get(marker_property)
    original_frame = scene.frame_current + scene.frame_subframe
    snapshot = tuple(_capture_pose(scene))
    unkeyed = ()
    started = []
    created = []
    try:
        _set_time(scene, original_frame)
        unkeyed = tuple(_unkeyed_values(snapshot))
        original_positions = {}
        for frame in ordered_targets:
            _set_time(scene, frame)
            original_positions[frame] = _world_point(context, armature, bone.name, head_tail)
        location = tuple(bone.location)
        for axis, curve, plan in axis_plans:
            if curve is None:
                curve = access.fcurves.new(access.path, index=axis)
                created.append(curve)
                _constant_keys(curve, frames, location[axis])
                continue
            if not curve.keyframe_points:
                started.append((curve, []))
                _constant_keys(curve, frames, location[axis])
                continue
            if plan.values:
                started.append((curve, plan.before))
                plan.apply()
        action.update_tag()
        armature.update_tag(refresh={'OBJECT'})
        edited_positions = {}
        for frame in ordered_targets:
            _set_time(scene, frame)
            position = _world_point(context, armature, bone.name, head_tail)
            original_position = original_positions[frame]
            if (position - original_position).length > _position_tolerance(original_position):
                raise ValueError("写入后骨骼离开原路径，已恢复原有位置曲线")
            edited_positions[frame] = tuple(position)
        path_handles.mark_no_handles_many(bone, targets)
        return tuple((frame, edited_positions[frame]) for frame in targets)
    except Exception as error:
        for curve, keys in started:
            _restore_curve(curve, keys)
        for curve in created:
            access.fcurves.remove(curve)
        if old_modes is not None:
            action[marker_property] = old_modes
        elif marker_property in action:
            del action[marker_property]
        if isinstance(error, RuntimeError):
            raise ValueError("Blender 无法保形新增位置关键帧，已恢复原有位置曲线") from error
        raise
    finally:
        action.update_tag()
        armature.update_tag(refresh={'OBJECT'})
        _set_time(scene, original_frame)
        _restore_pose(unkeyed)
        context.view_layer.update()
