"""Viewport picking and editing for the bone path overlay."""

from math import ceil, floor, isfinite

import bpy
from bpy.props import EnumProperty, FloatVectorProperty, IntProperty
from bpy_extras.view3d_utils import location_3d_to_region_2d, region_2d_to_location_3d
from mathutils import Vector

from . import path_handles
from . import (MAX_FRAME, MIN_FRAME, bone_cache_key, bone_keyframes, key_segment, projected_markers,
               redraw_viewports, request_path_refresh, scope, visible_bone_paths)
from .animation_edit import write_location_key
from .handle_space import build_handle_view, handle_screen_points


HANDLE_MODES = (
    ('AUTO', "自动", "Blender 自动计算平滑手柄，可切换到对齐或自由后拖动"),
    ('VECTOR', "矢量", "Blender 自动将手柄指向相邻关键帧，可切换到对齐或自由后拖动"),
    ('ALIGNED', "对齐", "拖动手柄时保持两侧方向对齐"),
    ('FREE', "自由", "分别拖动和调整两侧手柄"),
    ('NONE', "无控制柄", "隐藏此关键帧的控制柄并保留原有路径插值"),
)
EDITABLE_HANDLE_MODES = {'ALIGNED', 'FREE'}


_selected_view = None
_selection = None
_drag_window = None
_slide_active = False
_extension = None
_handle_view = None
_handle_mode = None
_handle_request = None
_handle_preview = None
_pending_handles = None
_keymaps = []


def clear_state(*_args):
    global _selected_view, _selection, _drag_window, _slide_active, _extension
    _selected_view = None
    _selection = None
    _drag_window = None
    _slide_active = False
    _extension = None
    clear_handles()


def clear_handles():
    global _handle_view, _handle_mode, _handle_request, _handle_preview, _pending_handles
    _handle_view = None
    _handle_mode = None
    _handle_request = None
    _handle_preview = None
    _pending_handles = None


def is_dragging(window):
    return window is not None and _drag_window == window.as_pointer()


def view_key(context):
    return (*scope(context), context.area.as_pointer())


def select_item(context, bone_key, first, second=None):
    global _selected_view, _selection, _extension
    selected_view = view_key(context)
    if _selected_view != selected_view or _selection is None or _selection[:3] != (bone_key, first, second):
        clear_handles()
    _selected_view = selected_view
    _selection = (bone_key, first, second, None)
    _extension = None
    redraw_viewports()


def draw_state(context):
    if context.area is None or not context.scene.bone_path_quick_edit.edit_mode:
        return None
    return _selection if _selected_view == view_key(context) else None


def slide_preview(context):
    return _slide_active and draw_state(context) is not None


def handle_selection_visible(context):
    selection = draw_state(context)
    if (selection is None or selection[2] is not None or selection[3] is not None
            or context.mode != 'POSE' or context.area.type != 'VIEW_3D'):
        return False
    settings = context.scene.bone_path_quick_edit
    return (settings.enabled and context.space_data.overlay.show_overlays
            and _handle_request == (settings.frame_start, settings.frame_end, settings.anchor)
            and selected_path(context, selection[0]) is not None)


def handle_overlay(context):
    if _handle_view is None or not handle_selection_visible(context):
        return None
    return _handle_preview or _handle_view


def handle_drag_overlay(context):
    if _handle_preview is not None and handle_overlay(context) is _handle_preview:
        return _handle_view, _handle_preview
    return None


def selected_handle_mode(context):
    return _handle_mode if _handle_mode is not None and handle_selection_visible(context) else None


def update_handles(context, bone, path, frame, info=None):
    global _handle_view, _handle_mode, _handle_request, _handle_preview, _pending_handles
    _handle_view = None
    _handle_request = path.request
    _handle_preview = None
    _pending_handles = None
    _handle_mode = path_handles.point_mode(bone, frame)
    if _handle_mode == 'NONE':
        return
    try:
        _handle_view = build_handle_view(context, bone, path, frame, info)
    except ValueError:
        return
    _handle_mode = _handle_view.mode


def queue_selected_handles():
    global _pending_handles
    clear_handles()
    _pending_handles = _selection[:3]


def refresh_pending_handles(context, bone_key, bone, path):
    if (_drag_window is not None or _selection is None or _selection[0] != bone_key
            or _selection[2] is not None or (_pending_handles != _selection[:3] and _handle_request is None)):
        return
    frame = _selection[1]
    if any(time == frame for time, _ in path.markers):
        update_handles(context, bone, path, frame)
    else:
        clear_handles()


def extension_preview(context):
    return _extension if _extension is not None and draw_state(context) is not None else None


def clear_extension():
    global _extension
    if _extension is not None:
        _extension = None
        redraw_viewports()


def edit_view(context):
    if context.mode != 'POSE' or context.area is None or context.area.type != 'VIEW_3D':
        return False
    settings = context.scene.bone_path_quick_edit
    return (settings.enabled and settings.edit_mode and context.space_data.overlay.show_overlays
            and not context.screen.is_animation_playing)


def mouse_in_view(context, event):
    region = context.region
    return (region is not None and region.type == 'WINDOW' and context.region_data is not None
            and 0 <= event.mouse_region_x < region.width and 0 <= event.mouse_region_y < region.height)


def pick_key(context, paths, mouse):
    nearest = None
    nearest_selected = False
    settings = context.scene.bone_path_quick_edit
    scale = context.preferences.system.ui_scale
    distance = max(9 * scale, settings.key_dot_size / 2 + 2 + 2 * scale) ** 2
    selection = draw_state(context)
    scope_key = scope(context)
    for bone, path in paths:
        selected_bone = selection is not None and bone_cache_key(scope_key, bone) == selection[0] and selection[2] is None
        for frame, pixel in projected_markers(path.markers, context.region, context.region_data, settings.merge_distance):
            candidate = (mouse - Vector(pixel)).length_squared
            selected = selected_bone and frame == selection[1]
            if candidate < distance or (candidate == distance and nearest is not None and selected and not nearest_selected):
                nearest = (bone, path, frame)
                nearest_selected = selected
                distance = candidate
    return nearest


def pick_handle(context, model, mouse):
    if model is None:
        return None
    center, left, right = handle_screen_points(context, model)
    if center is None:
        return None
    distance = min((8 * context.preferences.system.ui_scale) ** 2, (mouse - Vector(center)).length_squared)
    selected = None
    for side, pixel in (('LEFT', left), ('RIGHT', right)):
        if pixel is not None:
            candidate = (mouse - Vector(pixel)).length_squared
            if candidate < distance:
                selected = side
                distance = candidate
    return selected


def edge_distance_squared(point, start, end):
    delta = end - start
    length = delta.length_squared
    if not length:
        return (point - start).length_squared
    fraction = max(0.0, min(1.0, (point - start).dot(delta) / length))
    return (point - (start + fraction * delta)).length_squared


def pick_segment(context, paths, mouse):
    nearest = None
    settings = context.scene.bone_path_quick_edit
    scale = context.preferences.system.ui_scale
    distance = max(7 * scale, (settings.path_width + 2.5) / 2 + 3 * scale) ** 2
    region = context.region
    region_data = context.region_data
    for bone, path in paths:
        for first, second in zip(path.markers, path.markers[1:]):
            previous = None
            for position in key_segment(path, first, second):
                point = location_3d_to_region_2d(region, region_data, Vector(position))
                if previous is not None and point is not None:
                    candidate = edge_distance_squared(mouse, previous, point)
                    if candidate < distance:
                        nearest = (bone, first[0], second[0])
                        distance = candidate
                previous = point
    return nearest


def project_slide_edges(matrix, width, height, points):
    """Project a frozen path, keeping the original sample index and clip depth."""
    if not points:
        return ()
    current = Vector(points[0])
    current_clip = matrix @ Vector((*current, 1.0))
    edges = []
    tail = points[1:] if len(points) > 1 else points
    for index, point in enumerate(tail):
        start, start_clip = current, current_clip
        current = Vector(point)
        current_clip = matrix @ Vector((*current, 1.0))
        end, end_clip = current, current_clip
        start_progress, end_progress = float(index), float(index + 1)
        start_near = start_clip.z + start_clip.w
        end_near = end_clip.z + end_clip.w
        if start_near < 0 and end_near < 0:
            continue
        if start_near < 0 or end_near < 0:
            fraction = start_near / (start_near - end_near)
            intersection = start.lerp(end, fraction)
            intersection_clip = start_clip.lerp(end_clip, fraction)
            if start_near < 0:
                start, start_clip = intersection, intersection_clip
                start_progress += fraction
            else:
                end, end_clip = intersection, intersection_clip
                end_progress = index + fraction
        if start_clip.w <= 0 or end_clip.w <= 0:
            continue
        x = (1 + start_clip.x / start_clip.w) * width / 2
        y = (1 + start_clip.y / start_clip.w) * height / 2
        dx = (1 + end_clip.x / end_clip.w) * width / 2 - x
        dy = (1 + end_clip.y / end_clip.w) * height / 2 - y
        if all(isfinite(value) for value in (x, y, dx, dy)):
            edges.append((start, end, start_progress, end_progress, start_clip.w, end_clip.w,
                          x, y, dx, dy, dx * dx + dy * dy))
    return tuple(edges)


def closest_slide_point(edges, mouse, progress):
    """Find the closest screen position and resolve crossings near the last path parameter."""
    mouse_x, mouse_y = mouse
    best = None
    best_distance = float('inf')
    best_progress_delta = float('inf')
    for start, end, first, last, start_w, end_w, x, y, dx, dy, length in edges:
        offset_x, offset_y = mouse_x - x, mouse_y - y
        if length > 1e-12:
            screen_fraction = max(0.0, min(1.0, (offset_x * dx + offset_y * dy) / length))
            numerator = screen_fraction * start_w
            fraction = numerator / (numerator + (1 - screen_fraction) * end_w)
        else:
            screen_fraction = 0.0
            fraction = max(0.0, min(1.0, (progress - first) / (last - first))) if last > first else 0.0
        distance = (offset_x - screen_fraction * dx) ** 2 + (offset_y - screen_fraction * dy) ** 2
        candidate_progress = first + (last - first) * fraction
        progress_delta = abs(candidate_progress - progress)
        if (distance < best_distance - 1e-6
                or (abs(distance - best_distance) <= 1e-6 and progress_delta < best_progress_delta)):
            best = start, end, fraction, candidate_progress
            best_distance = distance
            best_progress_delta = progress_delta
    if best is None:
        return None
    start, end, fraction, candidate_progress = best
    return tuple(start.lerp(end, fraction)), candidate_progress


def selected_path(context, bone_key):
    scope_key = scope(context)
    for bone, path in visible_bone_paths(context):
        if bone_cache_key(scope_key, bone) == bone_key:
            return bone, path
    return None


def current_path(context, selection):
    bone_key, first, second = selection[:3]
    current = selected_path(context, bone_key)
    if current is not None:
        bone, path = current
        frames = sorted(bone_keyframes(bone.id_data, bone, *path.request[:2]))
        if first in frames:
            index = frames.index(first)
            if second is None or frames[index + 1:index + 2] == [second]:
                return current
    return None


def integer_gap(first, second):
    return floor(first) + 1, ceil(second) - 1


def endpoint_info(context, selection):
    if selection is None or selection[2] is not None:
        return None
    current = selected_path(context, selection[0])
    if current is None:
        return None
    bone, path = current
    source = selection[1]
    position = next((point for frame, point in path.markers if frame == source), None)
    if position is None:
        return None
    frames = bone_keyframes(bone.id_data, bone, *path.request[:2])
    if not frames or source not in (min(frames), max(frames)):
        return None
    previous, following = ceil(source) - 1, floor(source) + 1
    before = previous if source == min(frames) and previous >= MIN_FRAME else None
    after = following if source == max(frames) and following <= MAX_FRAME else None
    return bone, path, position, before, after


def extension_default_frame(bone, source, before, after):
    choices = [(frame, step) for frame, step in ((after, 1), (before, -1)) if frame is not None]
    for frame, _ in sorted(choices, key=lambda choice: abs(choice[0] - source)):
        if not bone_keyframes(bone.id_data, bone, frame, frame):
            return frame
    if choices:
        occupied = bone_keyframes(bone.id_data, bone, MIN_FRAME, MAX_FRAME)
        free = []
        for frame, step in choices:
            while frame in occupied:
                frame += step
            if MIN_FRAME <= frame <= MAX_FRAME:
                free.append(frame)
        return min(free, key=lambda frame: abs(frame - source), default=None)
    return None


class BONE_PATH_QUICK_EDIT_OT_pick(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.pick"
    bl_label = "选择或拖动路径关键帧与手柄"
    bl_options = {'INTERNAL', 'UNDO', 'BLOCKING'}

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, event):
        if _drag_window is not None or not mouse_in_view(context, event):
            return {'CANCELLED', 'PASS_THROUGH'}
        mouse = Vector((event.mouse_region_x, event.mouse_region_y))
        self._keyboard_move = event.type == 'G'
        if self._keyboard_move:
            return self.move_selected_key(context, mouse)

        self._model = handle_overlay(context)
        self._side = pick_handle(context, self._model, mouse)
        if self._side is not None:
            current = current_path(context, _selection)
            if current is None:
                clear_handles()
                return {'CANCELLED'}
            if self._model.mode not in EDITABLE_HANDLE_MODES:
                self.report({'INFO'}, "切换到对齐或自由模式后可拖动手柄")
                return {'CANCELLED'}
            _bone, path = current
            self._origin = Vector(self._model.left if self._side == 'LEFT' else self._model.right)
        else:
            paths = tuple(visible_bone_paths(context))
            key = pick_key(context, paths, mouse)
            if key is None:
                segment = pick_segment(context, paths, mouse)
                if segment is None:
                    if draw_state(context) is not None:
                        clear_state()
                        redraw_viewports()
                    return {'CANCELLED', 'PASS_THROUGH'}
                bone, first, second = segment
                select_item(context, bone_cache_key(scope(context), bone), first, second)
                # Segment selection changes only the overlay, so it needs no undo step.
                return {'CANCELLED'}

            bone, path, frame = key
            self._origin = Vector(dict(path.markers)[frame])
            select_item(context, bone_cache_key(scope(context), bone), frame)
        return self.begin_move(context, path, mouse)

    def move_selected_key(self, context, mouse):
        selection = draw_state(context)
        if selection is None or selection[2] is not None or selection[3] is not None:
            return {'CANCELLED', 'PASS_THROUGH'}
        current = current_path(context, selection)
        if current is None:
            return {'CANCELLED', 'PASS_THROUGH'}
        _bone, path = current
        position = next((point for frame, point in path.markers if frame == selection[1]), None)
        if position is None:
            return {'CANCELLED', 'PASS_THROUGH'}
        self._model = None
        self._side = None
        self._origin = Vector(position)
        return self.begin_move(context, path, mouse)

    def begin_move(self, context, path, mouse):
        global _drag_window
        self._request = path.request
        self._region = context.region.as_pointer()
        self._window = context.window.as_pointer()
        self._view = view_key(context)
        self._mouse = mouse
        self._threshold = context.preferences.system.ui_scale ** 2
        self._start_location = region_2d_to_location_3d(context.region, context.region_data, mouse, self._origin)
        self._selected = _selection[:3]
        self._slide = False
        self._g_released = False
        if self._keyboard_move:
            self._slide_path = path.points
        context.window_manager.modal_handler_add(self)
        _drag_window = self._window
        return {'RUNNING_MODAL'}

    def begin_slide(self, context, event):
        global _slide_active
        region, view = context.region, context.region_data
        self._slide_origin = location_3d_to_region_2d(region, view, self._origin)
        self._slide_edges = project_slide_edges(view.perspective_matrix, region.width, region.height, self._slide_path)
        self._slide_progress = self._selected[1] - self._request[0]
        self._slide = _slide_active = True
        self.update_preview(context, event)

    def update_preview(self, context, event):
        global _selection, _handle_preview
        mouse = Vector((event.mouse_region_x, event.mouse_region_y))
        motion = mouse - self._mouse
        preview = None
        if motion.length_squared >= self._threshold:
            if self._slide:
                if self._slide_origin is not None:
                    result = closest_slide_point(self._slide_edges, self._slide_origin + motion, self._slide_progress)
                    if result is not None:
                        point, self._slide_progress = result
                        if (Vector(point) - self._origin).length_squared > 1e-12:
                            preview = point
            else:
                location = region_2d_to_location_3d(context.region, context.region_data, mouse, self._origin)
                preview = tuple(self._origin + (location - self._start_location))
        if self._side is None:
            _selection = (*self._selected, preview)
        else:
            _handle_preview = self._model.preview(self._side, preview) if preview is not None else None
        context.area.tag_redraw()
        return preview

    def cancel(self, context):
        global _selection, _drag_window, _slide_active, _handle_preview
        if _drag_window == self._window:
            _drag_window = None
            _slide_active = False
        if _selected_view == self._view and _selection is not None and _selection[:3] == self._selected:
            _selection = (*self._selected, None)
            _handle_preview = None
        redraw_viewports()

    def modal(self, context, event):
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}
                or not edit_view(context) or view_key(context) != self._view
                or context.region is None or context.region.as_pointer() != self._region
                or context.region_data is None or _selection is None or _selection[:3] != self._selected):
            self.cancel(context)
            return {'CANCELLED'}
        if self._keyboard_move and event.type == 'G':
            if event.value == 'RELEASE':
                self._g_released = True
            elif (event.value == 'PRESS' and self._g_released and not self._slide
                  and not getattr(event, 'is_repeat', False)):
                self.begin_slide(context, event)
        elif event.type == 'MOUSEMOVE':
            self.update_preview(context, event)
        elif ((event.type == 'LEFTMOUSE' and event.value == 'RELEASE')
              or (self._keyboard_move and event.type in {'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS')):
            target = self.update_preview(context, event)
            self.cancel(context)
            current = current_path(context, self._selected)
            if current is None or current[1].request != self._request:
                return {'CANCELLED'}
            bone, path = current
            frame = self._selected[1]
            if target is None:
                if self._side is None and not self._keyboard_move:
                    update_handles(context, bone, path, frame)
                    context.area.tag_redraw()
                return {'CANCELLED'}
            try:
                if self._side is None:
                    write_location_key(context, bone, frame, target=target, head_tail=float(path.request[2] == 'TAIL'),
                                       preserve_interpolation=path_handles.point_mode(bone, frame) == 'NONE')
                    queue_selected_handles()
                else:
                    info = path_handles.move_handle(bone, frame, self._side, self._model.to_local(target))
                    update_handles(context, bone, path, frame, info)
            except ValueError as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            request_path_refresh(context)
            return {'FINISHED'}
        return {'RUNNING_MODAL'}


class BONE_PATH_QUICK_EDIT_OT_segment_menu(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.segment_menu"
    bl_label = "骨骼路径菜单"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, event):
        if not mouse_in_view(context, event):
            return {'CANCELLED', 'PASS_THROUGH'}
        mouse = Vector((event.mouse_region_x, event.mouse_region_y))
        paths = tuple(visible_bone_paths(context))
        key = pick_key(context, paths, mouse)
        if key is not None:
            bone, path, frame = key
            select_item(context, bone_cache_key(scope(context), bone), frame)
            update_handles(context, bone, path, frame)
            bpy.ops.wm.call_menu(name=BONE_PATH_QUICK_EDIT_MT_key.bl_idname)
            return {'FINISHED'}
        segment = pick_segment(context, paths, mouse)
        if segment is None:
            return {'CANCELLED', 'PASS_THROUGH'}
        bone, first, second = segment
        select_item(context, bone_cache_key(scope(context), bone), first, second)
        bpy.ops.wm.call_menu(name=BONE_PATH_QUICK_EDIT_MT_segment.bl_idname)
        return {'FINISHED'}


class BONE_PATH_QUICK_EDIT_MT_segment(bpy.types.Menu):
    bl_idname = "BONE_PATH_QUICK_EDIT_MT_segment"
    bl_label = "骨骼路径段"

    def draw(self, context):
        layout = self.layout
        selection = draw_state(context)
        if selection is None or selection[2] is None:
            return
        first, last = integer_gap(selection[1], selection[2])
        row = layout.row()
        row.operator_context = 'INVOKE_REGION_WIN'
        row.enabled = first <= last
        row.operator(BONE_PATH_QUICK_EDIT_OT_insert_key.bl_idname, icon='KEY_HLT')
        batch = layout.row()
        batch.operator_context = 'INVOKE_REGION_WIN'
        batch.enabled = selection[1] < selection[2]
        batch.operator(BONE_PATH_QUICK_EDIT_OT_insert_many_keys.bl_idname, icon='KEY_HLT')
        if first > last:
            layout.label(text="单帧插入需要可用的整数帧")


class BONE_PATH_QUICK_EDIT_OT_insert_key(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.insert_key"
    bl_label = "在路径段插入关键帧"
    bl_description = "输入两端关键帧之间的整数帧，在该帧的路径位置插入位置关键帧"
    bl_options = {'INTERNAL', 'UNDO'}

    frame: IntProperty(name="插入帧")

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, _event):
        selection = draw_state(context)
        if selection is None or selection[2] is None or current_path(context, selection) is None:
            return {'CANCELLED'}
        first, last = integer_gap(selection[1], selection[2])
        if first > last:
            self.report({'WARNING'}, "区间内没有可用的整数帧")
            return {'CANCELLED'}
        self._selected = selection[:3]
        self.frame = (first + last) // 2
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, _context):
        self.layout.prop(self, "frame")
        first, last = integer_gap(self._selected[1], self._selected[2])
        label = f"可用帧：{first} – {last}" if first != last else f"可用帧：{first}"
        self.layout.label(text=label, icon='INFO')

    def execute(self, context):
        from .curve_insert import insert_on_path

        selection = draw_state(context)
        if selection is None or selection[2] is None or selection[:3] != getattr(self, "_selected", selection[:3]):
            return {'CANCELLED'}
        if not selection[1] < self.frame < selection[2]:
            self.report({'WARNING'}, "插入帧必须在路径段两端的关键帧之间")
            return {'CANCELLED'}
        current = current_path(context, selection)
        if current is None:
            return {'CANCELLED'}
        bone, path = current
        try:
            insert_on_path(context, bone, self.frame, head_tail=float(path.request[2] == 'TAIL'))
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        select_item(context, selection[0], self.frame)
        queue_selected_handles()
        request_path_refresh(context)
        return {'FINISHED'}


class BONE_PATH_QUICK_EDIT_OT_insert_many_keys(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.insert_many_keys"
    bl_label = "批量插入关键帧"
    bl_description = "按等时间间隔在路径段内插入多个关键帧，保持原有轨迹"
    bl_options = {'INTERNAL', 'UNDO'}

    count: IntProperty(name="插入数量", default=3, min=1, soft_max=100, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, _event):
        selection = draw_state(context)
        if selection is None or selection[2] is None or selection[1] >= selection[2]:
            return {'CANCELLED'}
        current = current_path(context, selection)
        if current is None:
            return {'CANCELLED'}
        self._selected = selection[:3]
        self._request = current[1].request
        return context.window_manager.invoke_props_dialog(self)

    def check(self, _context):
        return True

    def draw(self, _context):
        self.layout.prop(self, "count")
        first, last = self._selected[1:3]
        spacing = (last - first) / (self.count + 1)
        self.layout.label(text=f"等分间隔约 {spacing:.6g} 帧，可使用小数帧", icon='INFO')

    def execute(self, context):
        from . import evenly_spaced_frames
        from .curve_insert import insert_many_on_path

        selection = draw_state(context)
        if (selection is None or selection[2] is None or selection[1] >= selection[2]
                or selection[:3] != getattr(self, "_selected", selection[:3])):
            return {'CANCELLED'}
        current = current_path(context, selection)
        if current is None or current[1].request != getattr(self, "_request", current[1].request):
            self.report({'WARNING'}, "路径段已变化，请重新选择路径段")
            return {'CANCELLED'}
        bone, path = current
        now = context.scene.frame_current + context.scene.frame_subframe
        try:
            frames = evenly_spaced_frames(selection[1], selection[2], self.count)
            inserted = insert_many_on_path(context, bone, frames, head_tail=float(path.request[2] == 'TAIL'))
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        selected_frame = min((frame for frame, _point in inserted), key=lambda frame: (abs(frame - now), frame))
        select_item(context, selection[0], round(selected_frame, 5))
        queue_selected_handles()
        request_path_refresh(context)
        return {'FINISHED'}


class BONE_PATH_QUICK_EDIT_OT_extend_endpoint(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.extend_endpoint"
    bl_label = "拖出路径新端点"
    bl_options = {'INTERNAL', 'BLOCKING'}

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, event):
        global _extension, _drag_window
        if _drag_window is not None or not mouse_in_view(context, event):
            return {'CANCELLED', 'PASS_THROUGH'}
        selection = draw_state(context)
        endpoint = endpoint_info(context, selection)
        if endpoint is None:
            return {'CANCELLED', 'PASS_THROUGH'}
        _bone, path, position, before, after = endpoint
        if before is None and after is None:
            self.report({'WARNING'}, "端点外没有 Blender 支持的整数帧")
            return {'CANCELLED'}

        self._selected = selection[:3]
        self._request = path.request
        self._region = context.region.as_pointer()
        self._window = context.window.as_pointer()
        self._view = view_key(context)
        self._origin = Vector(position)
        mouse = (event.mouse_region_x, event.mouse_region_y)
        self._start_location = region_2d_to_location_3d(context.region, context.region_data, mouse, self._origin)
        _extension = (*self._selected[:2], position)
        context.window_manager.modal_handler_add(self)
        _drag_window = self._window
        context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def update_preview(self, context, event):
        global _extension
        mouse = (event.mouse_region_x, event.mouse_region_y)
        location = region_2d_to_location_3d(context.region, context.region_data, mouse, self._origin)
        target = tuple(self._origin + (location - self._start_location))
        _extension = (*self._selected[:2], target)
        context.area.tag_redraw()
        return target

    def cancel(self, _context):
        global _drag_window
        if _drag_window == self._window:
            _drag_window = None
        if _selected_view == self._view:
            clear_extension()

    def modal(self, context, event):
        global _drag_window
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}
                or not edit_view(context) or view_key(context) != self._view
                or context.region is None or context.region.as_pointer() != self._region
                or context.region_data is None or _selection is None or _selection[:3] != self._selected):
            self.cancel(context)
            return {'CANCELLED'}
        if event.type == 'MOUSEMOVE':
            self.update_preview(context, event)
        elif event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            endpoint = endpoint_info(context, _selection)
            if endpoint is None or endpoint[1].request != self._request:
                self.cancel(context)
                return {'CANCELLED'}
            target = self.update_preview(context, event)
            _drag_window = None
            result = bpy.ops.bone_path_quick_edit.add_endpoint_key('INVOKE_DEFAULT', world_position=target)
            if 'RUNNING_MODAL' not in result:
                clear_extension()
                return {'CANCELLED'}
            return {'FINISHED'}
        return {'RUNNING_MODAL'}


class BONE_PATH_QUICK_EDIT_MT_key(bpy.types.Menu):
    bl_idname = "BONE_PATH_QUICK_EDIT_MT_key"
    bl_label = "骨骼路径关键帧"

    def draw(self, context):
        selection = draw_state(context)
        if selection is None or selection[2] is not None:
            return
        endpoint = endpoint_info(context, selection)
        if endpoint is not None:
            before, after = endpoint[-2:]
            row = self.layout.row()
            row.operator_context = 'INVOKE_REGION_WIN'
            row.enabled = before is not None or after is not None
            row.operator(BONE_PATH_QUICK_EDIT_OT_add_endpoint_key.bl_idname, icon='KEY_HLT')
            if not row.enabled:
                self.layout.label(text="端点外没有 Blender 支持的整数帧")
        self.layout.menu(BONE_PATH_QUICK_EDIT_MT_point_mode.bl_idname)


class BONE_PATH_QUICK_EDIT_MT_point_mode(bpy.types.Menu):
    bl_idname = "BONE_PATH_QUICK_EDIT_MT_point_mode"
    bl_label = "路径点模式"

    def draw(self, context):
        active = selected_handle_mode(context)
        self.layout.operator_context = 'EXEC_REGION_WIN'
        for mode, label, _description in HANDLE_MODES:
            icon = 'RADIOBUT_ON' if mode == active else 'RADIOBUT_OFF'
            self.layout.operator(BONE_PATH_QUICK_EDIT_OT_set_handle_mode.bl_idname, text=label, icon=icon).mode = mode


class BONE_PATH_QUICK_EDIT_OT_set_handle_mode(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.set_handle_mode"
    bl_label = "切换路径点模式"
    bl_options = {'INTERNAL', 'UNDO'}

    mode: EnumProperty(name="路径点模式", items=HANDLE_MODES)

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    @classmethod
    def description(cls, _context, properties):
        return next(description for mode, _label, description in HANDLE_MODES if mode == properties.mode)

    def execute(self, context):
        selection = draw_state(context)
        if selection is None or selection[2] is not None:
            return {'CANCELLED'}
        current = current_path(context, selection)
        if current is None:
            return {'CANCELLED'}
        bone, path = current
        frame = selection[1]
        try:
            if self.mode == 'NONE':
                path_handles.mark_no_handles(bone, frame)
                info = None
            else:
                info = path_handles.set_handle_mode(bone, frame, self.mode)
            update_handles(context, bone, path, frame, info)
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        if self.mode == 'NONE':
            redraw_viewports()
        else:
            request_path_refresh(context)
        return {'FINISHED'}


class BONE_PATH_QUICK_EDIT_OT_add_endpoint_key(bpy.types.Operator):
    bl_idname = "bone_path_quick_edit.add_endpoint_key"
    bl_label = "新增端点关键帧"
    bl_description = "在路径端点外的空白整数帧新增位置关键帧"
    bl_options = {'INTERNAL', 'UNDO'}

    frame: IntProperty(name="新增帧", min=MIN_FRAME, max=MAX_FRAME, options={'SKIP_SAVE'})
    world_position: FloatVectorProperty(size=3, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return edit_view(context)

    def invoke(self, context, _event):
        selection = draw_state(context)
        endpoint = endpoint_info(context, selection)
        if endpoint is None:
            return {'CANCELLED'}
        bone, path, position, before, after = endpoint
        suggested = extension_default_frame(bone, selection[1], before, after)
        if suggested is None:
            self.report({'WARNING'}, "端点外没有可用的空白整数帧")
            return {'CANCELLED'}
        self._selected = selection[:3]
        self._request = path.request
        self._target = tuple(self.world_position) if self.properties.is_property_set("world_position") else position
        self._limits = before, after
        self.frame = suggested
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, _context):
        self.layout.prop(self, "frame")
        before, after = self._limits
        if before is not None and after is not None:
            label = f"可选帧 ≤ {before} 或 ≥ {after}"
        elif before is not None:
            label = f"可选帧 ≤ {before}"
        else:
            label = f"可选帧 ≥ {after}"
        self.layout.label(text=label, icon='INFO')

    def cancel(self, _context):
        clear_extension()

    def execute(self, context):
        try:
            return self.commit(context)
        finally:
            clear_extension()

    def commit(self, context):
        selection = draw_state(context)
        endpoint = endpoint_info(context, selection)
        if endpoint is None or selection[:3] != getattr(self, "_selected", selection[:3]):
            return {'CANCELLED'}
        bone, path, position, before, after = endpoint
        if path.request != getattr(self, "_request", path.request):
            return {'CANCELLED'}
        if not ((before is not None and self.frame <= before) or (after is not None and self.frame >= after)):
            self.report({'WARNING'}, "新增帧必须在所选端点外侧")
            return {'CANCELLED'}
        if bone_keyframes(bone.id_data, bone, self.frame, self.frame):
            self.report({'WARNING'}, "该骨骼在指定帧已有关键帧，请选择空白帧")
            return {'CANCELLED'}
        target = getattr(self, "_target", position)
        try:
            write_location_key(context, bone, self.frame, target=target,
                               head_tail=float(path.request[2] == 'TAIL'), ensure_key=True)
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}

        settings = context.scene.bone_path_quick_edit
        if self.frame < settings.frame_start:
            settings.frame_start = self.frame
        elif self.frame > settings.frame_end:
            settings.frame_end = self.frame
        select_item(context, selection[0], self.frame)
        queue_selected_handles()
        request_path_refresh(context)
        return {'FINISHED'}


CLASSES = (
    BONE_PATH_QUICK_EDIT_OT_pick,
    BONE_PATH_QUICK_EDIT_OT_segment_menu,
    BONE_PATH_QUICK_EDIT_MT_segment,
    BONE_PATH_QUICK_EDIT_OT_insert_key,
    BONE_PATH_QUICK_EDIT_OT_insert_many_keys,
    BONE_PATH_QUICK_EDIT_OT_extend_endpoint,
    BONE_PATH_QUICK_EDIT_MT_key,
    BONE_PATH_QUICK_EDIT_MT_point_mode,
    BONE_PATH_QUICK_EDIT_OT_set_handle_mode,
    BONE_PATH_QUICK_EDIT_OT_add_endpoint_key,
)


def register_keymaps():
    keyconfig = bpy.context.window_manager.keyconfigs.addon
    if keyconfig is None:
        return
    keymap = keyconfig.keymaps.new(name="Pose")
    for button, operator in (
        ('LEFTMOUSE', BONE_PATH_QUICK_EDIT_OT_pick),
        ('G', BONE_PATH_QUICK_EDIT_OT_pick),
        ('RIGHTMOUSE', BONE_PATH_QUICK_EDIT_OT_segment_menu),
        ('E', BONE_PATH_QUICK_EDIT_OT_extend_endpoint),
    ):
        item = keymap.keymap_items.new(operator.bl_idname, button, 'PRESS', head=True)
        _keymaps.append((keymap, item))


def unregister_keymaps():
    for keymap, item in _keymaps:
        keymap.keymap_items.remove(item)
    _keymaps.clear()
    clear_state()
