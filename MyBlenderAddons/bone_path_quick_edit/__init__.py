"""Show motion paths and authored keyframes for selected pose bones."""

import traceback
from collections import defaultdict
from ctypes import c_float
from dataclasses import dataclass
from importlib import reload
from math import ceil, cos, floor, isfinite, sin, tau
from time import monotonic

import blf
import bpy
import gpu
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty
from bpy_extras.view3d_utils import location_3d_to_region_2d
from gpu_extras.batch import batch_for_shader
from mathutils import Vector


bl_info = {
    "name": "骨骼路径快速编辑",
    "version": (1, 9, 0),
    "blender": (4, 0, 0),
    "location": "3D 视图 > N 侧栏 > 骨骼路径",
    "description": "显示所选姿态骨骼的运动路径、关键帧点和帧号",
    "category": "Animation",
}

MIN_FRAME = -1048574
MAX_FRAME = 1048574
POLL_INTERVAL = 0.15
EDIT_DELAY = 0.20
REFRESH_INTERVAL = 0.50
PATH_COLOR = (0.24, 0.84, 1.0, 1.0)
KEY_COLOR = (1.0, 0.72, 0.20, 1.0)
EDIT_COLOR = (1.0, 0.39, 0.14, 1.0)
HANDLE_COLOR = (0.40, 1.0, 0.69, 1.0)
AUTO_HANDLE_COLOR = (0.72, 0.81, 0.86, 1.0)
OUTLINE_COLOR = (0.06, 0.09, 0.12, 1.0)
CIRCLE = tuple((cos(tau * i / 12), sin(tau * i / 12)) for i in range(12))


def action_keyframes(action, slot, bone_path):
    if action is None:
        return set()

    if getattr(action, "is_action_layered", False):
        curves = []
        if slot is not None:
            for layer in action.layers:
                for strip in layer.strips:
                    if strip.type == 'KEYFRAME':
                        bag = strip.channelbag(slot)
                        if bag is not None:
                            curves.extend(bag.fcurves)
    else:
        curves = action.fcurves

    return {
        float(key.co.x)
        for curve in curves
        if not curve.mute
        and not (curve.group and curve.group.mute)
        and curve.data_path.startswith((bone_path + ".", bone_path + "["))
        for key in curve.keyframe_points
    }


def nla_keyframes(strips, bone_path, start, end, tweak_strip):
    for strip in strips:
        if strip.mute or strip.frame_end < start or strip.frame_start > end:
            continue
        if strip.type == 'META':
            yield from nla_keyframes(strip.strips, bone_path, start, end, tweak_strip)
            continue
        if strip.type != 'CLIP' or strip.use_animated_time or strip == tweak_strip:
            continue

        action_start, action_end = strip.action_frame_start, strip.action_frame_end
        cycle = (action_end - action_start) * strip.scale
        low, high = max(start, strip.frame_start), min(end, strip.frame_end)
        for frame in action_keyframes(strip.action, getattr(strip, "action_slot", None), bone_path):
            if not action_start <= frame <= action_end:
                continue
            offset = action_end - frame if strip.use_reverse else frame - action_start
            first = strip.frame_start + offset * strip.scale
            if cycle <= 0:
                if low <= first <= high:
                    yield first
                continue
            begin = max(0, ceil((low - first - 1e-5) / cycle))
            stop = min(ceil(strip.repeat) - 1, floor((high - first + 1e-5) / cycle))
            for repeat in range(begin, stop + 1):
                yield first + repeat * cycle


def bone_keyframes(armature, pose_bone, start, end):
    """Return scene-time keys authored on this bone's enabled animation channels."""
    animation = armature.animation_data
    if animation is None:
        return set()

    bone_path = pose_bone.path_from_id()
    tracks = [track for track in animation.nla_tracks if not track.mute] if animation.use_nla else []
    solo = any(track.is_solo for track in tracks)
    tweak_strip = next((strip for track in tracks for strip in track.strips if strip.active), None)
    tweak_strip = tweak_strip if animation.use_tweak_mode else None
    frames = set()
    if not solo or animation.use_tweak_mode:
        frames = action_keyframes(animation.action, getattr(animation, "action_slot", None), bone_path)
        if animation.use_tweak_mode:
            frames = {animation.nla_tweak_strip_time_to_scene(frame) for frame in frames}
    for track in tracks:
        if not solo or track.is_solo:
            frames.update(nla_keyframes(track.strips, bone_path, start, end, tweak_strip))

    return {round(min(end, max(start, frame)), 5) for frame in frames if start - 1e-5 <= frame <= end + 1e-5}


def sample_paths(scene, depsgraph, bones, start, end, head_tail=0.0):
    """Bake temporary probes together, using one animation evaluation per frame."""
    keyframes = [bone_keyframes(bone.id_data, bone, start, end) for bone in bones]
    subframe = scene.frame_subframe
    bake_start = max(MIN_FRAME, start - 1) if subframe else start
    # One extra frame also covers Blender versions with an exclusive bake end.
    bake_end = end + 1

    probes = []
    try:
        for bone in bones:
            probe = bpy.data.objects.new("Bone Path Quick Edit (temporary)", None)
            probes.append(probe)
            scene.collection.objects.link(probe)
            follow = probe.constraints.new('COPY_LOCATION')
            follow.target = bone.id_data
            follow.subtarget = bone.name
            follow.head_tail = head_tail
            motion = probe.animation_visualization.motion_path
            motion.frame_start = bake_start
            motion.frame_end = bake_end
        with bpy.context.temp_override(
            scene=scene, view_layer=depsgraph.view_layer,
            active_object=probes[0], selected_editable_objects=probes,
        ):
            bpy.ops.object.paths_calculate('EXEC_DEFAULT', False, range='MANUAL')
        return [read_motion_path(probe.motion_path, frames, start, end, subframe)
                for probe, frames in zip(probes, keyframes)]
    finally:
        for probe in probes:
            bpy.data.objects.remove(probe, do_unlink=True)
        depsgraph.view_layer.update()


def sample_path(scene, depsgraph, armature, bone_name, start, end, head_tail=0.0):
    sampled, = sample_paths(scene, depsgraph, (armature.pose.bones[bone_name],), start, end, head_tail)
    if sampled is None:
        raise RuntimeError("Blender 未能计算骨骼路径")
    return sampled


def read_motion_path(path, frames, start, end, subframe):
    if path is None or not path.points:
        return None
    origin = path.frame_start + subframe
    samples = [vertex.co.copy() for vertex in path.points]

    def position_at(frame):
        index = min(max(frame - origin, 0.0), len(samples) - 1)
        left = floor(index)
        return tuple(samples[left].lerp(samples[min(left + 1, len(samples) - 1)], index - left))

    points = tuple(position_at(frame) for frame in range(start, end + 1))
    # Fractional keys sit on the drawn line between its integer samples.
    markers = []
    for frame in sorted(frames):
        left = floor(frame)
        position = Vector(points[left - start]).lerp(Vector(points[ceil(frame) - start]), frame - left)
        markers.append((frame, tuple(position)))
    return points, tuple(markers)


@dataclass
class CachedPath:
    request: tuple
    revision: float
    finished: float
    points: tuple = ()
    markers: tuple = ()
    error: bool = False
    duration: float = 0.0
    line_batch: object = None
    stationary: bool = False


_paths = {}
_last_frames = {}
_revisions = {}
_manual_refresh = set()
_draw_handles = []
_shaders = {}
_sampling = False


def active_bone(context):
    armature = context.view_layer.objects.active
    if armature is None or armature.type != 'ARMATURE' or armature.mode != 'POSE':
        return None
    bone = armature.data.bones.active
    if bone is None or not bone.select:
        return None
    return armature.pose.bones.get(bone.name)


def displayed_bones(context, settings):
    if settings.show_all_selected and context.mode == 'POSE':
        return context.selected_pose_bones or ()
    bone = active_bone(context)
    return (bone,) if bone is not None else ()


def scope(context):
    return context.scene.as_pointer(), context.view_layer.as_pointer()


def bone_cache_key(scope_key, bone):
    return (*scope_key, bone.id_data.as_pointer(), bone.name)


def path_request(settings):
    return settings.frame_start, settings.frame_end, settings.anchor


def get_start(settings):
    scene = settings.id_data
    return settings.get("frame_start", scene.frame_preview_start if scene.use_preview_range else scene.frame_start)


def get_end(settings):
    scene = settings.id_data
    return settings.get("frame_end", scene.frame_preview_end if scene.use_preview_range else scene.frame_end)


def redraw_viewports():
    manager = bpy.context.window_manager
    if manager is not None:
        for window in manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()


def request_path_refresh(context):
    _manual_refresh.add(scope(context))
    redraw_viewports()


def settings_changed(settings, _context):
    scene_id = settings.id_data.as_pointer()
    for key in tuple(_paths):
        if key[0] == scene_id:
            del _paths[key]
    redraw_viewports()


def refresh_mode_changed(settings, _context):
    if settings.auto_refresh:
        _revisions[settings.id_data.as_pointer()] = monotonic()


class BonePathSettings(bpy.types.PropertyGroup):
    # Store these display options without tagging the scene for animation evaluation.
    def set_show_keyframe_numbers(self, value):
        self["show_keyframe_numbers"] = value
        redraw_viewports()

    def set_merge_distance(self, value):
        self["merge_distance"] = value
        redraw_viewports()

    def set_path_width(self, value):
        self["path_width"] = value
        redraw_viewports()

    def set_key_dot_size(self, value):
        self["key_dot_size"] = value
        redraw_viewports()

    def set_show_all_selected(self, value):
        self["show_all_selected"] = value
        redraw_viewports()

    def set_edit_mode(self, value):
        self["edit_mode"] = value
        path_edit_ui.clear_state()
        redraw_viewports()

    enabled: BoolProperty(name="显示骨骼路径", default=True, update=settings_changed)
    auto_refresh: BoolProperty(
        name="自动实时刷新", default=False, update=refresh_mode_changed,
        description="编辑动画后自动重算路径。播放时暂停重算",
    )
    frame_start: IntProperty(
        name="起始帧", min=MIN_FRAME, max=MAX_FRAME,
        get=get_start, set=lambda self, value: self.__setitem__("frame_start", value),
        update=settings_changed,
    )
    frame_end: IntProperty(
        name="结束帧", min=MIN_FRAME, max=MAX_FRAME,
        get=get_end, set=lambda self, value: self.__setitem__("frame_end", value),
        update=settings_changed,
    )
    anchor: EnumProperty(
        name="跟踪位置", items=(('HEAD', "头端", "跟踪骨骼根部"), ('TAIL', "尾端", "跟踪骨骼末端")),
        default='HEAD', update=settings_changed,
    )
    show_all_selected: BoolProperty(
        name="显示所有选中骨骼", default=False, options=set(),
        description="在姿态模式下同时显示所有所选骨骼的路径。默认只显示活动骨骼",
        get=lambda self: self.get("show_all_selected", False), set=set_show_all_selected,
    )
    edit_mode: BoolProperty(
        name="编辑路径", default=False, options=set(),
        description="拖动关键帧点移动骨骼，右键路径段插帧，或从首尾关键帧继续延伸路径",
        get=lambda self: self.get("edit_mode", False), set=set_edit_mode,
    )
    show_keyframe_numbers: BoolProperty(
        name="显示关键帧编号", default=True, options=set(),
        get=lambda self: self.get("show_keyframe_numbers", True), set=set_show_keyframe_numbers,
    )
    path_width: FloatProperty(
        name="路径曲线宽度", default=2.5, min=1.0, soft_max=16.0, precision=1, options=set(),
        description="视口中路径线条的宽度，单位为屏幕像素",
        get=lambda self: self.get("path_width", 2.5), set=set_path_width,
    )
    key_dot_size: FloatProperty(
        name="关键帧圆点大小", default=8.0, min=2.0, soft_max=32.0, precision=1, options=set(),
        description="关键帧圆点的直径，单位为屏幕像素",
        get=lambda self: self.get("key_dot_size", 8.0), set=set_key_dot_size,
    )
    merge_distance: IntProperty(
        name="合并距离（像素）", default=0, min=0, soft_max=100, options=set(),
        description="隐藏离上一个已显示关键帧过近的小点和编号。设为 0 时关闭合并",
        get=lambda self: self.get("merge_distance", 0), set=set_merge_distance,
    )


class BONE_PATH_QUICK_EDIT_OT_refresh(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.refresh"
    bl_label = "刷新路径"
    bl_description = "重新计算当前显示的骨骼路径"

    @classmethod
    def poll(cls, context):
        settings = context.scene.bone_path_quick_edit
        return bool(settings.enabled and settings.frame_start <= settings.frame_end and displayed_bones(context, settings))

    def execute(self, context):
        request_path_refresh(context)
        return {'FINISHED'}


class VIEW3D_PT_bone_path_quick_edit(bpy.types.Panel):
    bl_label = "骨骼路径快速编辑"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "骨骼路径"

    def draw(self, context):
        settings = context.scene.bone_path_quick_edit
        layout = self.layout
        layout.prop(settings, "enabled")
        controls = layout.column(align=True)
        controls.active = settings.enabled
        controls.prop(settings, "frame_start")
        controls.prop(settings, "frame_end")
        controls.prop(settings, "anchor")
        controls.prop(settings, "show_all_selected")
        controls.prop(settings, "edit_mode")
        controls.prop(settings, "path_width")
        controls.prop(settings, "key_dot_size")
        controls.prop(settings, "show_keyframe_numbers")
        controls.prop(settings, "merge_distance")
        controls.prop(settings, "auto_refresh")
        controls.operator(BONE_PATH_QUICK_EDIT_OT_refresh.bl_idname, icon='FILE_REFRESH')
        if not settings.enabled:
            return
        bones = displayed_bones(context, settings)
        if settings.frame_start > settings.frame_end:
            layout.label(text="起始帧须小于或等于结束帧", icon='ERROR')
        elif not bones:
            layout.label(text="请在姿态模式下选择骨骼", icon='BONE_DATA')
        elif not context.space_data.overlay.show_overlays:
            layout.label(text="请打开视图叠加层", icon='OVERLAY')
        else:
            label = f"已选 {len(bones)} 根骨骼" if settings.show_all_selected else bones[0].name
            layout.label(text=label, icon='BONE_DATA')
            request = path_request(settings)
            scope_key = scope(context)
            cached = [_paths.get(bone_cache_key(scope_key, bone)) for bone in bones]
            if any(path is None or path.request != request for path in cached):
                layout.label(text="等待计算路径…")
            elif any(path.error for path in cached):
                layout.label(text="路径计算失败，请尝试刷新", icon='ERROR')
            elif settings.edit_mode:
                layout.label(text="右键关键帧点切换路径点模式")
                layout.label(text="G 移动 · 连按两次 G 沿路径滑移")
                layout.label(text="选中端点后按 E 延伸")


@persistent
def on_depsgraph_update(scene, depsgraph):
    scene_id = scene.as_pointer()
    frame = scene.frame_current, scene.frame_subframe
    previous = _last_frames.setdefault(scene_id, frame)
    _last_frames[scene_id] = frame
    settings = scene.bone_path_quick_edit
    if _sampling or handle_space.is_reading() or not settings.enabled or not settings.auto_refresh or previous != frame:
        return
    # Ignore updates attributable only to shading, like material preview activity.
    for update in depsgraph.updates:
        if update.is_updated_transform or update.is_updated_geometry or not update.is_updated_shading:
            _revisions[scene_id] = monotonic()
            break


@persistent
def clear_cache(*_args):
    _paths.clear()
    _last_frames.clear()
    _revisions.clear()
    _manual_refresh.clear()
    path_edit_ui.clear_state()


def refresh_paths():
    global _sampling
    manager = bpy.context.window_manager
    if manager is None or manager.is_interface_locked:
        return POLL_INTERVAL

    visited_scopes = set()
    selected_keys = set()
    redraw = False
    for window in manager.windows:
        if not any(area.type == 'VIEW_3D' and area.spaces.active.overlay.show_overlays
                   for area in window.screen.areas):
            continue
        # Collect selection for the view layer. Local-view visibility is checked while drawing.
        with bpy.context.temp_override(window=window, area=None):
            context = bpy.context
            settings = context.scene.bone_path_quick_edit
            if not settings.enabled or settings.frame_start > settings.frame_end:
                continue
            scope_key = scope(context)
            if scope_key in visited_scopes:
                continue
            visited_scopes.add(scope_key)
            selected = {bone_cache_key(scope_key, bone): bone for bone in displayed_bones(context, settings)}
            selected_keys.update(selected)
            if window.screen.is_animation_playing or path_edit_ui.is_dragging(window) or any(
                operator.bl_idname.startswith(('TRANSFORM_OT_', 'ANIM_OT_'))
                for operator in getattr(window, "modal_operators", ())
            ):
                continue

            request = path_request(settings)
            revision = _revisions.get(scope_key[0], 0.0)
            manual = scope_key in _manual_refresh
            now = monotonic()
            pending = {}
            for key, bone in selected.items():
                cached = _paths.get(key)
                if manual or cached is None or cached.request != request:
                    pending[key] = bone
                elif (settings.auto_refresh and cached.revision < revision and now - revision >= EDIT_DELAY
                      and now - cached.finished >= max(REFRESH_INTERVAL, cached.duration * 2)):
                    pending[key] = bone

            _manual_refresh.discard(scope_key)
            if not pending:
                continue

            _sampling = True
            try:
                depsgraph = context.evaluated_depsgraph_get()
                start, end, anchor = request
                sampled = sample_paths(
                    context.scene, depsgraph, tuple(pending.values()), start, end,
                    head_tail=float(anchor == 'TAIL'),
                )
            except Exception:
                traceback.print_exc()
                sampled = (None,) * len(pending)
            finally:
                _sampling = False
            finished = monotonic()
            for key, samples in zip(pending, sampled):
                points, markers = samples if samples is not None else ((), ())
                stationary = bool(points and points[0] == points[-1] and all(point == points[0] for point in points))
                _paths[key] = CachedPath(
                    request, revision, finished, points, markers, error=samples is None,
                    duration=finished - now, stationary=stationary,
                )
            _sampling = True
            try:
                for key, bone in pending.items():
                    try:
                        path_edit_ui.refresh_pending_handles(context, key, bone, _paths[key])
                    except Exception:
                        traceback.print_exc()
            finally:
                _sampling = False
            redraw = True

    for key in _paths.keys() - selected_keys:
        del _paths[key]
        redraw = True
    _manual_refresh.intersection_update(visited_scopes)
    if redraw:
        redraw_viewports()
    return POLL_INTERVAL


def visible_bone_paths(context):
    if not context.space_data.overlay.show_overlays:
        return
    settings = context.scene.bone_path_quick_edit
    if not settings.enabled:
        return
    request = path_request(settings)
    scope_key = scope(context)
    for bone in displayed_bones(context, settings):
        cached = _paths.get(bone_cache_key(scope_key, bone))
        if (cached is not None and cached.request == request and not cached.error
                and bone.id_data.visible_get(view_layer=context.view_layer, viewport=context.space_data)):
            yield bone, cached


def key_segment(path, start_marker, end_marker):
    start, first = start_marker
    end, last = end_marker
    offset = path.request[0]
    return (first, *path.points[floor(start) + 1 - offset:ceil(end) - offset], last)


def evenly_spaced_frames(first, last, count):
    """Divide an authored interval into count + 1 equal time steps."""
    if count < 1:
        raise ValueError("插入数量至少为 1")
    if not (isfinite(first) and isfinite(last) and MIN_FRAME <= first < last <= MAX_FRAME):
        raise ValueError("所选路径段的帧范围无效")
    interval = (last - first) / (count + 1)
    minimum = curve_insert.NATIVE_KEY_SPACING
    error = "关键帧间隔过小，请减少插入数量或选择更长的路径段"
    if interval <= minimum:
        raise ValueError(error)

    previous = c_float(first).value
    frames = []
    for index in range(1, count + 1):
        frame = c_float(first + index * interval).value
        if frame - previous <= minimum:
            raise ValueError(error)
        frames.append(frame)
        previous = frame
    if c_float(last).value - previous <= minimum:
        raise ValueError(error)
    return tuple(frames)


def edit_preview_line(path, start, end, preview):
    for index, marker in enumerate(path.markers):
        if marker[0] == start:
            break
    else:
        return ()
    if end is not None:
        if index + 1 < len(path.markers) and path.markers[index + 1][0] == end:
            return key_segment(path, marker, path.markers[index + 1])
        return ()
    if preview is None:
        return ()

    first = path.markers[index - 1] if index else (path.request[0], path.points[0])
    last = path.markers[index + 1] if index + 1 < len(path.markers) else (path.request[1], path.points[-1])
    delta = Vector(preview) - Vector(marker[1])
    line = []
    for left, right in ((first, marker), (marker, last)):
        if left[0] == right[0]:
            continue
        times = (left[0], *range(floor(left[0]) + 1, ceil(right[0])), right[0])
        for frame, point in zip(times, key_segment(path, left, right)):
            weight = 1.0 - abs(frame - start) / (right[0] - left[0])
            line.append(Vector(point) + delta * weight)
    return line


def handle_preview_lines(path, frame, original, moved):
    for index, marker in enumerate(path.markers):
        if marker[0] == frame:
            break
    else:
        return

    for side, offset in (("left", -1), ("right", 1)):
        other = index + offset
        if not 0 <= other < len(path.markers):
            continue
        first, last = sorted((marker, path.markers[other]))
        start, end = first[0], last[0]
        before, after = getattr(original, side), getattr(moved, side)
        if before is None or after is None or before == after:
            continue
        delta = Vector(after) - Vector(before)
        times = (start, *range(floor(start) + 1, ceil(end)), end)
        points = []
        for time, point in zip(times, key_segment(path, first, last)):
            t = (time - start) / (end - start)
            if offset > 0:
                t = 1.0 - t
            points.append(Vector(point) + 3 * (1.0 - t) * t * t * delta)
        yield points


def shader(name):
    if name not in _shaders:
        _shaders[name] = gpu.shader.from_builtin(name)
    return _shaders[name]


def draw_path():
    context = bpy.context
    path_width = context.scene.bone_path_quick_edit.path_width
    selected = path_edit_ui.draw_state(context)
    extension = path_edit_ui.extension_preview(context)
    handles = path_edit_ui.handle_drag_overlay(context)
    sliding = path_edit_ui.slide_preview(context)
    paths = []
    highlights = []
    scope_key = scope(context)
    for bone, path in visible_bone_paths(context):
        if not path.stationary:
            paths.append(path)
        key = bone_cache_key(scope_key, bone)
        if extension is not None and key == extension[0]:
            _, frame, target = extension
            origin = next((point for number, point in path.markers if number == frame), None)
            if origin is not None and tuple(origin) != tuple(target):
                highlights.append((origin, target))
        elif selected is not None and key == selected[0]:
            if handles is not None:
                highlights.extend(handle_preview_lines(path, selected[1], *handles))
            elif not sliding:
                highlight = edit_preview_line(path, *selected[1:])
                if highlight:
                    highlights.append(highlight)
    if not paths and not highlights:
        return
    line = shader('POLYLINE_UNIFORM_COLOR')
    for path in paths:
        if path.line_batch is None:
            path.line_batch = batch_for_shader(line, 'LINE_STRIP', {"pos": path.points})
    depth = gpu.state.depth_test_get()
    gpu.state.depth_test_set('NONE')
    try:
        line.bind()
        line.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
        for width, color in ((path_width + 2.5, OUTLINE_COLOR), (path_width, PATH_COLOR)):
            line.uniform_float("lineWidth", width)
            line.uniform_float("color", color)
            for path in paths:
                path.line_batch.draw(line)
        if highlights:
            line.uniform_float("lineWidth", path_width + 1.0)
            line.uniform_float("color", EDIT_COLOR)
            for highlight in highlights:
                batch_for_shader(line, 'LINE_STRIP', {"pos": highlight}).draw(line)
    finally:
        gpu.state.depth_test_set(depth)


def draw_dots(positions, radius, color):
    dot_shader = shader('UNIFORM_COLOR')
    vertices = []
    for x, y in positions:
        ring = [(x + u * radius, y + v * radius) for u, v in CIRCLE]
        for i in range(len(ring)):
            vertices.extend(((x, y), ring[i - 1], ring[i]))
    batch = batch_for_shader(dot_shader, 'TRIS', {"pos": vertices})
    dot_shader.bind()
    dot_shader.uniform_float("color", color)
    batch.draw(dot_shader)


def draw_handle_controls(context):
    view = path_edit_ui.handle_overlay(context)
    if view is None:
        return
    origin, left, right = handle_space.handle_screen_points(context, view)
    tips = [point for point in (left, right) if point is not None]
    if not tips:
        return
    color = HANDLE_COLOR if view.mode in {'FREE', 'ALIGNED'} else AUTO_HANDLE_COLOR
    line = shader('POLYLINE_UNIFORM_COLOR')
    positions = [(point.x, point.y, 0.0) for tip in tips for point in (origin, tip)]
    line.bind()
    line.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    line.uniform_float("lineWidth", 2.0)
    line.uniform_float("color", color)
    batch_for_shader(line, 'LINES', {"pos": positions}).draw(line)
    draw_dots(tips, 6.0, OUTLINE_COLOR)
    draw_dots(tips, 4.0, color)


def projected_markers(markers, region, region_data, merge_distance):
    """Keep the first visible key in each run of nearby markers, in frame order."""
    previous = None
    threshold_squared = merge_distance ** 2
    for frame, position in markers:
        point = location_3d_to_region_2d(region, region_data, Vector(position))
        if point is None or not (0 <= point.x < region.width and 0 <= point.y < region.height):
            continue
        if threshold_squared and previous is not None and (point - previous).length_squared < threshold_squared:
            continue
        previous = point
        yield frame, (round(point.x), round(point.y))


def draw_markers():
    context = bpy.context
    region_data = context.region_data
    if region_data is None:
        return
    region = context.region
    settings = context.scene.bone_path_quick_edit
    radius = settings.key_dot_size / 2
    selected = path_edit_ui.draw_state(context)
    scope_key = scope(context)
    markers = []
    stationary_dots = set()
    selected_dot = None
    for bone, path in visible_bone_paths(context):
        path_markers = list(projected_markers(path.markers, region, region_data, settings.merge_distance))
        if selected is not None and selected[2] is None and bone_cache_key(scope_key, bone) == selected[0]:
            frame, preview = selected[1], selected[3]
            if preview is None:
                selected_dot = next((pixel for frame_number, pixel in path_markers if frame_number == frame), None)
            else:
                path_markers = [(number, pixel) for number, pixel in path_markers if number != frame]
                moved = list(projected_markers(((frame, preview),), region, region_data, 0))
                if moved:
                    selected_dot = moved[0][1]
                    path_markers.extend(moved)
        markers.extend(path_markers)
        # A one-frame or stationary path still needs a visible location.
        if path.stationary and not path_markers:
            point = location_3d_to_region_2d(region, region_data, Vector(path.points[0]))
            if point is not None and 0 <= point.x < region.width and 0 <= point.y < region.height:
                stationary_dots.add((point.x, point.y))
    if stationary_dots:
        draw_dots(stationary_dots, settings.path_width / 2 + 1.75, PATH_COLOR)
    if markers:
        dots = {pixel for _, pixel in markers}
        draw_dots(dots, radius + 2.0, OUTLINE_COLOR)
        draw_dots(dots, radius, KEY_COLOR)
    if selected_dot is not None:
        draw_dots([selected_dot], radius + 4.0, OUTLINE_COLOR)
        draw_dots([selected_dot], radius + 2.0, EDIT_COLOR)
    extension = path_edit_ui.extension_preview(context)
    if extension is not None:
        for _, pixel in projected_markers(((extension[1], extension[2]),), region, region_data, 0):
            draw_dots([pixel], radius + 4.0, OUTLINE_COLOR)
            draw_dots([pixel], radius + 2.0, EDIT_COLOR)
    draw_handle_controls(context)
    if not markers or not settings.show_keyframe_numbers:
        return

    labels = defaultdict(list)
    for frame, pixel in markers:
        labels[(pixel[0] // 12, pixel[1] // 12)].append((pixel, f"{frame:.5f}".rstrip('0').rstrip('.')))
    blf.size(0, round(13 * context.preferences.system.ui_scale))
    blf.color(0, 1.0, 0.90, 0.65, 1.0)
    blf.enable(0, blf.SHADOW)
    blf.shadow(0, 3, 0.0, 0.0, 0.0, 0.95)
    blf.shadow_offset(0, 1, -1)
    placed = []
    try:
        for group in labels.values():
            (x, y), _label = group[0]
            for index in range(0, len(group), 6):
                label = "  ".join(item[1] for item in group[index:index + 6])
                width, height = blf.dimensions(0, label)
                left = max(2, min(x + radius + 5, region.width - width - 2))
                row = height + 5
                highest = region.height - height - 2
                preferred = min(y + radius + 2, highest)
                rows = [preferred]
                for step in range(1, ceil(region.height / row) + 1):
                    rows.extend((preferred - step * row, preferred + step * row))
                baseline = next((candidate for candidate in rows if 2 <= candidate <= highest and not any(
                    left < right and left + width + 5 > other_left
                    and candidate < top and candidate + row > bottom
                    for other_left, right, bottom, top in placed
                )), None)
                if baseline is None:
                    continue
                placed.append((left, left + width + 5, baseline, baseline + row))
                blf.position(0, left, baseline, 0)
                blf.draw(0, label)
    finally:
        blf.disable(0, blf.SHADOW)


if "path_edit_ui" in globals():
    # Blender reloads the package on an in-session upgrade. Refresh its submodules too.
    from . import animation_edit

    reload(animation_edit)
    if "path_handles" in globals():
        reload(path_handles)
    if "handle_space" in globals():
        reload(handle_space)
    if "curve_insert" in globals():
        reload(curve_insert)
    reload(path_edit_ui)
else:
    from . import path_edit_ui

from . import curve_insert, handle_space, path_handles


CLASSES = (BonePathSettings, BONE_PATH_QUICK_EDIT_OT_refresh, VIEW3D_PT_bone_path_quick_edit, *path_edit_ui.CLASSES)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bone_path_quick_edit = PointerProperty(type=BonePathSettings)
    if not bpy.app.background:
        path_edit_ui.register_keymaps()
        _draw_handles.append(bpy.types.SpaceView3D.draw_handler_add(draw_path, (), 'WINDOW', 'POST_VIEW'))
        _draw_handles.append(bpy.types.SpaceView3D.draw_handler_add(draw_markers, (), 'WINDOW', 'POST_PIXEL'))
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)
        for handlers in (bpy.app.handlers.load_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
            handlers.append(clear_cache)
        bpy.app.timers.register(refresh_paths, first_interval=POLL_INTERVAL, persistent=True)


def unregister():
    path_edit_ui.unregister_keymaps()
    if bpy.app.timers.is_registered(refresh_paths):
        bpy.app.timers.unregister(refresh_paths)
    if on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph_update)
    for handlers in (bpy.app.handlers.load_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if clear_cache in handlers:
            handlers.remove(clear_cache)
    for handle in _draw_handles:
        bpy.types.SpaceView3D.draw_handler_remove(handle, 'WINDOW')
    _draw_handles.clear()
    _shaders.clear()
    clear_cache()
    del bpy.types.Scene.bone_path_quick_edit
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    redraw_viewports()
