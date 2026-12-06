"""Write linear pose-bone location keys for world-space path edits."""

from math import floor, isfinite

import bpy
from mathutils import Matrix, Vector


TRANSFORMS = ("location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale")
KEY_PROPERTIES = (
    "co", "handle_left", "handle_right", "handle_left_type", "handle_right_type", "interpolation",
    "easing", "amplitude", "back", "period", "type", "select_control_point", "select_left_handle",
    "select_right_handle",
)
FRAME_TOLERANCE = 1e-4


def _capture_pose(scene):
    """Save current pose channels before changing scene time for the edit."""
    for obj in scene.objects:
        owners = (obj, *obj.pose.bones) if obj.pose else (obj,)
        for owner in owners:
            for name in TRANSFORMS:
                yield owner, name, False, tuple(getattr(owner, name))
            for name in owner.keys():
                value = owner[name]
                if isinstance(value, (bool, int, float)):
                    yield owner, name, True, value
                elif hasattr(value, "to_list"):
                    yield owner, name, True, tuple(value.to_list())
            for constraint in owner.constraints:
                yield constraint, "influence", False, constraint.influence


def _unkeyed_values(snapshot):
    for owner, name, custom, original in snapshot:
        current = owner[name] if custom else getattr(owner, name)
        if isinstance(original, tuple):
            changed = tuple(index for index, value in enumerate(current) if value != original[index])
            if changed:
                yield owner, name, custom, original, changed
        elif current != original:
            yield owner, name, custom, original, ()


def _restore_pose(values, edited_bone=None, edited_axes=()):
    for owner, name, custom, original, changed in values:
        if not changed:
            if custom:
                owner[name] = original
                owner.id_data.update_tag(refresh={'OBJECT'})
            else:
                setattr(owner, name, original)
            continue
        current = owner[name] if custom else getattr(owner, name)
        for index in changed:
            if name == "location" and owner == edited_bone and index in edited_axes:
                continue
            current[index] = original[index]
        if custom:
            owner.id_data.update_tag(refresh={'OBJECT'})


def _set_time(scene, frame):
    whole = floor(frame)
    scene.frame_set(whole, subframe=frame - whole)


def _world_point(context, armature, name, head_tail):
    context.view_layer.update()
    evaluated = armature.evaluated_get(context.evaluated_depsgraph_get())
    bone = evaluated.pose.bones[name]
    return evaluated.matrix_world @ bone.head.lerp(bone.tail, head_tail)


def _position_tolerance(point):
    return max(1e-5, 2e-7 * point.length)


def _solve_location(bone, point_at_location, target, axes):
    """Find a change in unlocked location axes through the evaluated rig."""
    location = bone.location.copy()
    point = point_at_location()
    tolerance = _position_tolerance(target)
    for _ in range(8):
        residual = target - point
        if residual.length <= tolerance:
            return point
        columns = [Vector((0, 0, 0)) for _ in range(3)]
        for index in axes:
            candidate = location.copy()
            step = 1e-3 * max(1.0, abs(location[index]))
            candidate[index] += step
            bone.location = candidate
            ahead = point_at_location()
            candidate[index] = location[index] - step
            bone.location = candidate
            columns[index] = (ahead - point_at_location()) / (2 * step)
        jacobian = Matrix(columns).transposed()
        transpose = jacobian.transposed()
        gram = jacobian @ transpose
        damping = max(1e-12, 1e-6 * max(column.length_squared for column in columns))
        for index in range(3):
            gram[index][index] += damping
        delta = transpose @ (gram.inverted_safe() @ residual)
        if delta.length <= 1e-8:
            break
        for factor in (1.0, 0.5, 0.25, 0.125):
            candidate = location + delta * factor
            if not all(isfinite(component) for component in candidate):
                break
            bone.location = candidate
            candidate_point = point_at_location()
            if (target - candidate_point).length < residual.length:
                location, point = candidate, candidate_point
                break
        else:
            break
    if (target - point).length <= tolerance:
        bone.location = location
        return point
    raise ValueError("目标位置超出当前骨骼约束和未锁定坐标轴的可移动范围")


def _properties(key):
    return {
        name: tuple(getattr(key, name)) if name in {"co", "handle_left", "handle_right"} else getattr(key, name)
        for name in KEY_PROPERTIES
    }


def _restore_curve(curve, previous_keys):
    points = curve.keyframe_points
    points.clear()
    if previous_keys:
        points.add(len(previous_keys))
        for key, previous in zip(points, previous_keys):
            for name, value in previous.items():
                setattr(key, name, value)
        curve.update()


class _LocationKeys:
    def __init__(self, armature, bone):
        self.armature = armature
        self.bone = bone
        self.path = bone.path_from_id("location")
        self.animation = armature.animation_data
        self.action = self.animation.action if self.animation else None
        self.slot = getattr(self.animation, "action_slot", None)
        self.layer = None
        self.strip = None
        self.bag = None
        self.fcurves = None
        self.groups = None
        self.old_keys = {}
        self.original_groups = set()
        self.axes = ()

        if self.animation:
            animation = self.animation
            if animation.use_tweak_mode or (
                animation.use_nla and any(
                    not strip.mute for track in animation.nla_tracks if not track.mute for strip in track.strips
                )
            ):
                raise ValueError("当前骨架受 NLA 片段影响，请在可直接编辑的动作中移动路径点")
            if any(driver.data_path == self.path and not driver.mute for driver in animation.drivers):
                raise ValueError("该骨骼的位置由驱动器控制，无法直接写入位置关键帧")

        if self.action:
            self._inspect_action()

    def _inspect_action(self):
        action = self.action
        if action.library or not getattr(action, "is_editable", True):
            raise ValueError("当前动作是只读的，无法写入关键帧")
        if getattr(action, "is_action_layered", False):
            if action.slots and not self.slot:
                raise ValueError("当前骨架未分配动作槽，无法确定要编辑的通道")
            if self.slot and hasattr(self.slot, "users") and len(self.slot.users()) > 1:
                raise ValueError("当前动作槽被多个对象共用，请先为骨架建立独立的动作槽")
            if len(action.layers) > 1 or (action.layers and len(action.layers[0].strips) > 1):
                raise ValueError("当前动作包含多个动画层或片段，无法确定要编辑的通道")
            self.layer = action.layers[0] if action.layers else None
            self.strip = self.layer.strips[0] if self.layer and self.layer.strips else None
            if self.strip and self.strip.type != 'KEYFRAME':
                raise ValueError("当前动作片段无法直接写入关键帧")
            self.bag = self.strip.channelbag(self.slot) if self.strip and self.slot else None
            if self.bag:
                self.fcurves, self.groups = self.bag.fcurves, self.bag.groups
        else:
            if action.users - int(action.use_fake_user) > 1:
                raise ValueError("当前动作被多个数据块共用，请先为骨架建立独立的动作")
            self.fcurves, self.groups = action.fcurves, action.groups

    def writable_axes(self):
        axes = []
        for index, locked in enumerate(self.bone.lock_location):
            curve = self.fcurves.find(self.path, index=index) if self.fcurves is not None else None
            if locked or (curve is not None and curve.lock):
                continue
            if curve is not None and (
                curve.mute or (curve.group and curve.group.mute) or curve.sampled_points
                or any(not modifier.mute for modifier in curve.modifiers)
            ):
                raise ValueError("该骨骼的位置通道受静音、采样曲线或曲线修改器影响，无法安全写入关键帧")
            axes.append(index)
        if not axes:
            raise ValueError("该骨骼的位置坐标轴均已锁定")
        return tuple(axes)

    def bone_key_times(self, *, include_muted=True):
        if self.fcurves is None:
            return set()
        bone_path = self.bone.path_from_id()
        return {
            key.co.x
            for curve in self.fcurves
            if (include_muted or not (curve.mute or (curve.group and curve.group.mute)))
            and curve.data_path.startswith((bone_path + ".", bone_path + "["))
            for key in curve.keyframe_points
        }

    def require_empty_frame(self, frame):
        if any(abs(time - frame) <= FRAME_TOLERANCE for time in self.bone_key_times()):
            raise ValueError("该骨骼在指定帧已有关键帧，请选择空白帧")

    def _current_collections(self):
        animation = self.armature.animation_data
        action = animation.action
        if not getattr(action, "is_action_layered", False):
            return action.fcurves, action.groups
        bag = action.layers[0].strips[0].channelbag(animation.action_slot)
        return bag.fcurves, bag.groups

    def insert(self, frame, axes, *, preserve_interpolation=False, static_axis_values=None):
        self.original_groups = {group.name for group in self.groups} if self.groups is not None else set()
        for index in axes:
            curve = self.fcurves.find(self.path, index=index) if self.fcurves is not None else None
            self.old_keys[index] = None if curve is None else [_properties(key) for key in curve.keyframe_points]
        self.axes = axes
        marker_times = self.bone_key_times() if static_axis_values is not None or preserve_interpolation else set()
        moved = set()
        for index in axes:
            if preserve_interpolation and self.fcurves is not None:
                curve = self.fcurves.find(self.path, index=index)
                if curve is not None and curve.keyframe_points:
                    _move_curve_point(curve, frame, self.bone.location[index], marker_times)
                    moved.add(index)
                    continue
            try:
                inserted = self.bone.keyframe_insert(data_path="location", index=index, frame=frame, group=self.bone.name)
            except RuntimeError as error:
                raise ValueError("Blender 无法在当前动作写入位置关键帧") from error
            if not inserted:
                raise ValueError("Blender 无法在当前动作写入位置关键帧")

        curves, _groups = self._current_collections()
        for index in axes:
            curve = curves.find(self.path, index=index)
            key = min(curve.keyframe_points, key=lambda value: abs(value.co.x - frame))
            if abs(key.co.x - frame) > FRAME_TOLERANCE:
                raise ValueError("Blender 未在指定帧写入位置关键帧")
            if index not in moved:
                key.interpolation = 'LINEAR'
                if not self.old_keys[index] and static_axis_values is not None:
                    for time in sorted(marker_times):
                        if abs(time - frame) > FRAME_TOLERANCE:
                            point = curve.keyframe_points.insert(time, static_axis_values[index], options={'FAST'})
                            point.interpolation = 'LINEAR'
            curve.update()
        if moved:
            self.armature.animation_data.action.update_tag()
            self.armature.update_tag(refresh={'OBJECT'})

    def rollback(self):
        if not self.axes:
            return
        animation = self.armature.animation_data
        action = animation.action if animation else None
        if self.action is None:
            if self.animation is None:
                self.armature.animation_data_clear()
            elif action is not None:
                animation.action = None
            if action is not None and action.users == 0:
                bpy.data.actions.remove(action)
            return
        if action is None:
            return
        if self.fcurves is not None:
            for index, previous in self.old_keys.items():
                curve = self.fcurves.find(self.path, index=index)
                if curve is not None:
                    if previous is None:
                        self.fcurves.remove(curve)
                    else:
                        _restore_curve(curve, previous)
            for group in tuple(self.groups):
                if group.name not in self.original_groups:
                    self.groups.remove(group)
        elif getattr(action, "is_action_layered", False):
            if self.layer is None:
                for layer in tuple(action.layers):
                    action.layers.remove(layer)
            elif self.strip is None:
                for strip in tuple(self.layer.strips):
                    self.layer.strips.remove(strip)
            elif animation.action_slot:
                bag = self.strip.channelbag(animation.action_slot)
                if bag:
                    self.strip.channelbags.remove(bag)
            if self.slot is None and animation.action_slot:
                action.slots.remove(animation.action_slot)


def _move_curve_point(curve, frame, value, marker_times):
    from .curve_insert import _CurveInsertion, _hold_curve_controls

    # A channel may skip times keyed on another channel. Pin the adjacent path points first.
    before = max((time for time in marker_times if time < frame - FRAME_TOLERANCE), default=None)
    after = min((time for time in marker_times if time > frame + FRAME_TOLERANCE), default=None)
    for time in (before, frame, after):
        if time is not None and not any(abs(key.co.x - time) <= FRAME_TOLERANCE for key in curve.keyframe_points):
            _CurveInsertion(curve, time).apply()

    existing = min(range(len(curve.keyframe_points)), key=lambda index: abs(curve.keyframe_points[index].co.x - frame))
    original = [_properties(key) for key in curve.keyframe_points]
    key = curve.keyframe_points[existing]
    # Translating the saved controls with the point retains the local interpolation.
    key.co_ui = (key.co.x, value)
    fixed = {(existing, 'LEFT'): tuple(key.handle_left), (existing, 'RIGHT'): tuple(key.handle_right)}
    _hold_curve_controls(curve, fixed, original)


def write_location_key(context, bone, frame, target=None, head_tail=0.0, *, ensure_key=False, preserve_interpolation=False):
    """Return the keyed world position, optionally adding a new point without exposed handles."""
    armature = bone.id_data
    scene = context.scene
    if armature.library or not getattr(armature, "is_editable", True) or armature.name not in context.view_layer.objects:
        raise ValueError("当前视图层无法编辑该骨架")
    if bone.bone.use_connect or armature.data.pose_position != 'POSE':
        raise ValueError("该骨骼的位置无法独立设置，请选择可移动的姿态控制器")
    frame = float(frame)
    if not isfinite(frame) or not -1048574 <= frame <= 1048574:
        raise ValueError("关键帧超出 Blender 支持的帧范围")
    if target is not None:
        target = Vector(target)
        if len(target) != 3 or not all(isfinite(component) for component in target):
            raise ValueError("无法确定有效的目标位置")

    keys = _LocationKeys(armature, bone)
    if ensure_key:
        keys.require_empty_frame(frame)
    axes = keys.writable_axes()
    original_frame = scene.frame_current + scene.frame_subframe
    same_frame = abs(original_frame - frame) <= FRAME_TOLERANCE
    snapshot = tuple(_capture_pose(scene))
    unkeyed = ()
    edited_axes = ()
    success = False

    def point():
        return _world_point(context, armature, bone.name, head_tail)

    try:
        _set_time(scene, original_frame)
        unkeyed = tuple(_unkeyed_values(snapshot))
        if same_frame:
            _restore_pose(unkeyed)
        else:
            _set_time(scene, frame)
        location = bone.location.copy()
        requested_point = point() if target is None else _solve_location(bone, point, target, axes)
        if target is None or ensure_key:
            edited_axes = axes
        else:
            edited_axes = tuple(index for index in axes if bone.location[index] != location[index])

        if edited_axes:
            keys.insert(
                frame, edited_axes, preserve_interpolation=preserve_interpolation,
                static_axis_values=location if ensure_key or preserve_interpolation else None,
            )
            _set_time(scene, frame)
            if same_frame:
                _restore_pose(unkeyed, bone, edited_axes)
        actual = point()
        if (actual - requested_point).length > _position_tolerance(requested_point):
            raise ValueError("写入后骨骼无法到达目标位置，已恢复原有动画")
        if ensure_key:
            from .path_handles import mark_no_handles

            mark_no_handles(bone, frame)
        success = True
        return tuple(actual)
    finally:
        try:
            if not success:
                keys.rollback()
        finally:
            _set_time(scene, original_frame)
            if success and same_frame:
                _restore_pose(unkeyed, bone, edited_axes)
            else:
                _restore_pose(unkeyed)
            context.view_layer.update()
