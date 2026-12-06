"""Edit the active Blender selection's rotation in any native mode."""

from math import atan2, cos, hypot, isfinite, sin, tau

import bpy
from bpy.app.handlers import persistent
from mathutils import Euler, Quaternion


bl_info = {
    "name": "自动换算旋转",
    "version": (1, 1, 1),
    "blender": (4, 0, 0),
    "location": "3D 视图 > N 侧栏 > 旋转换算",
    "description": "以任意 Blender 旋转模式查看和编辑所选物体或姿态骨骼的局部旋转",
    "category": "3D View",
}

ROTATION_MODES = tuple(
    (item.identifier, item.name, item.description, item.value)
    for item in bpy.types.Object.bl_rna.properties["rotation_mode"].enum_items
)
MODE_NAMES = {identifier: name for identifier, name, _, _ in ROTATION_MODES}
ROTATION_CHANNELS = {
    "QUATERNION": "rotation_quaternion",
    "AXIS_ANGLE": "rotation_axis_angle",
}
AXES = ("X", "Y", "Z")
EDIT_FIELDS = {
    mode: ((f"auto_rotation_{mode.lower()}", AXES, "EULER"),)
    for mode in MODE_NAMES
    if mode not in ROTATION_CHANNELS
}
EDIT_FIELDS["QUATERNION"] = (("auto_rotation_quaternion", ("W", *AXES), "NONE"),)
EDIT_FIELDS["AXIS_ANGLE"] = (
    ("auto_rotation_angle", ("角度",), "ANGLE"),
    ("auto_rotation_axis", AXES, "NONE"),
)
EDITABLE_TYPES = (bpy.types.Object, bpy.types.PoseBone)
EDIT_RESET_HANDLERS = (
    bpy.app.handlers.load_pre,
    bpy.app.handlers.frame_change_pre,
    bpy.app.handlers.undo_post,
    bpy.app.handlers.redo_post,
)
_last_edit = None


def selected_target(context):
    """Return the active selected item, or the first remaining selection."""
    if context.mode == "POSE":
        active = context.active_pose_bone
        selected = context.selected_pose_bones
        if selected and active in selected:
            return active
        return next(iter(selected), None) if selected else None

    if context.mode == "OBJECT":
        active = context.active_object
        if active is not None and active.select_get(view_layer=context.view_layer):
            return active
        return next(iter(context.selected_objects), None)

    return None


def rotation_channel(mode):
    return ROTATION_CHANNELS.get(mode, "rotation_euler")


def rotation_state(target):
    mode = target.rotation_mode
    return mode, tuple(getattr(target, rotation_channel(mode)))


def rotation_as_quaternion(mode, values):
    if mode == "QUATERNION":
        length = hypot(*values)
        if length == 0:
            # This is Blender's normalized form for an all-zero quaternion.
            return Quaternion((0.0, 1.0, 0.0, 0.0))
        return Quaternion(tuple(component / length for component in values))
    if mode == "AXIS_ANGLE":
        angle, *axis = values
        length = hypot(*axis)
        if length == 0:
            return Quaternion()
        half_angle = angle / 2
        factor = sin(half_angle) / length
        return Quaternion((cos(half_angle), *(component * factor for component in axis)))
    return Euler(values, mode).to_quaternion()


def quaternion_as_rotation(quaternion, mode, reference=None):
    if mode == "QUATERNION":
        if reference is not None and quaternion.dot(Quaternion(reference)) < 0:
            quaternion = -quaternion
        return tuple(quaternion)
    if mode == "AXIS_ANGLE":
        # atan2 retains small angles even when the stored scalar rounds to ±1.
        scalar, *axis = quaternion
        length = hypot(*axis)
        angle = 2 * atan2(length, scalar)
        axis = tuple(component / length for component in axis) if length else (0.0, 1.0, 0.0)
        if reference is not None:
            ref_angle, *ref_axis = reference
            if length == 0 and any(ref_axis):
                axis = tuple(ref_axis)
            elif sum(a * b for a, b in zip(axis, ref_axis)) < 0:
                angle = -angle
                axis = tuple(-component for component in axis)
            angle += tau * round((ref_angle - angle) / tau)
        return (angle, *axis)
    if reference is not None:
        return tuple(quaternion.to_euler(mode, Euler(reference, mode)))
    return tuple(quaternion.to_euler(mode))


def convert_rotation(target, target_mode):
    source_mode, values = rotation_state(target)
    if source_mode == target_mode:
        return values
    return quaternion_as_rotation(rotation_as_quaternion(source_mode, values), target_mode)


def apply_rotation(target, input_mode, values):
    """Write to the item's existing local rotation channel."""
    if not all(isfinite(value) for value in values):
        return False
    mode, current = rotation_state(target)
    if input_mode != mode:
        values = quaternion_as_rotation(rotation_as_quaternion(input_mode, values), mode, current)
    setattr(target, rotation_channel(mode), values)
    return True


def display_rotation(target, mode):
    global _last_edit
    if _last_edit is not None:
        key, stored_rotation, values = _last_edit
        if key == (target.as_pointer(), mode):
            if stored_rotation == rotation_state(target):
                return values
            _last_edit = None
    return convert_rotation(target, mode)


@persistent
def clear_last_edit(*_args):
    global _last_edit
    _last_edit = None


def rotation_field(mode, start, size, subtype):
    def get(target):
        values = display_rotation(target, mode)
        return values[start] if size == 1 else values[start:start + size]

    def set(target, components):
        global _last_edit
        current = display_rotation(target, mode)
        updated = (components,) if size == 1 else tuple(components)
        if current[start:start + size] == updated:
            return
        values = current[:start] + updated + current[start + size:]
        if not apply_rotation(target, mode, values):
            return

        # Keep entered components stable while dragging or editing another field.
        # Different representations can describe the same local rotation.
        state = rotation_state(target)
        if mode != state[0]:
            _last_edit = ((target.as_pointer(), mode), state, values)
        else:
            clear_last_edit()

    kwargs = {
        "description": "编辑此值以更新所选项的局部旋转",
        "precision": 6,
        "subtype": subtype,
        "options": {"SKIP_SAVE"},
        "override": {"LIBRARY_OVERRIDABLE"},
        "get": get,
        "set": set,
    }
    if size == 1:
        return bpy.props.FloatProperty(**kwargs)
    return bpy.props.FloatVectorProperty(size=size, **kwargs)


def draw_values(box, target, mode):
    column = box.column(align=True)
    column.use_property_decorate = False
    for name, labels, _subtype in EDIT_FIELDS[mode]:
        for index, label in enumerate(labels):
            row = column.split(factor=0.32, align=True)
            row.label(text=label)
            row.prop(target, name, index=index if len(labels) > 1 else -1, text="")


class VIEW3D_PT_auto_rotation_converter(bpy.types.Panel):
    bl_label = "自动换算旋转"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "旋转换算"

    def draw(self, context):
        layout = self.layout
        settings = context.window_manager
        layout.label(text="目标旋转模式")
        layout.prop(settings, "auto_rotation_target_mode", text="")

        result = layout.box()
        target = selected_target(context)
        if target is None:
            if context.mode == "POSE":
                result.label(text="请选择姿态骨骼")
            else:
                result.label(text="请在物体模式或姿态模式选择目标")
            return

        icon = "BONE_DATA" if context.mode == "POSE" else "OBJECT_DATA"
        result.label(text=target.name, icon=icon)
        source_mode = bpy.app.translations.pgettext_iface(MODE_NAMES[target.rotation_mode])
        result.label(text=f"当前模式  {source_mode}", translate=False)
        target_mode = settings.auto_rotation_target_mode
        draw_values(result, target, target_mode)


def register():
    bpy.types.WindowManager.auto_rotation_target_mode = bpy.props.EnumProperty(
        name="目标旋转模式",
        description="选择用于显示换算结果的旋转模式",
        items=ROTATION_MODES,
        default="XYZ",
        options={"SKIP_SAVE"},
    )
    for target_type in EDITABLE_TYPES:
        for mode, fields in EDIT_FIELDS.items():
            start = 0
            for name, labels, subtype in fields:
                size = len(labels)
                setattr(target_type, name, rotation_field(mode, start, size, subtype))
                start += size
    for handlers in EDIT_RESET_HANDLERS:
        handlers.append(clear_last_edit)
    bpy.utils.register_class(VIEW3D_PT_auto_rotation_converter)


def unregister():
    bpy.utils.unregister_class(VIEW3D_PT_auto_rotation_converter)
    for handlers in EDIT_RESET_HANDLERS:
        handlers.remove(clear_last_edit)
    clear_last_edit()
    for target_type in EDITABLE_TYPES:
        for fields in EDIT_FIELDS.values():
            for name, _labels, _subtype in fields:
                delattr(target_type, name)
    del bpy.types.WindowManager.auto_rotation_target_mode
