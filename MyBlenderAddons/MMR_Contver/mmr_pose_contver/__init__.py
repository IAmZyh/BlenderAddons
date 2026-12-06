bl_info = {
    "name": "MMR_PoseContver",
    "version": (1, 1, 0),
    "blender": (4, 0, 0),
    "location": "3D View > Sidebar > MMR > MMR_PoseContver",
    "description": "在同一套 MMR 骨架的手臂、腿部和手指控制器之间转换姿势",
    "category": "Rigging",
}

import json
from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, PointerProperty
from bpy.types import Operator, Panel, PropertyGroup

from .checker_matcher import check_rig
from .fingers import snap_fingers
from .keyframes import insert_pose_keys, transform_channels
from .snap import LIMBS, SnapError, snap_pose


with Path(__file__).with_name("checker_reference.json").open(encoding="utf-8") as file:
    CHECKER_REFERENCE = json.load(file)

LIMB_ITEMS = (
    ("ARM_L", "左手臂", "左侧肩、肘和手部控制链"),
    ("ARM_R", "右手臂", "右侧肩、肘和手部控制链"),
    ("LEG_L", "左腿", "左侧髋、膝和脚部控制链"),
    ("LEG_R", "右腿", "右侧髋、膝和脚部控制链"),
)
DIRECTION_ITEMS = (
    ("IK_TO_FK", "IK → FK", "读取 IK 姿势并对齐 FK 控制器"),
    ("FK_TO_IK", "FK → IK", "读取 FK 姿势并对齐 IK 控制器"),
)
HAND_ITEMS = (
    ("L", "左手", "转换左手手指"),
    ("R", "右手", "转换右手手指"),
)
DIGIT_ITEMS = (
    ("ALL", "全部手指", "转换所选手的五根手指"),
    ("THUMB", "拇指", "仅转换拇指"),
    ("INDEX", "食指", "仅转换食指"),
    ("MIDDLE", "中指", "仅转换中指"),
    ("RING", "无名指", "仅转换无名指"),
    ("PINKY", "小指", "仅转换小指"),
)
FINGER_MODES = (
    ("MASTER", "Fingers", "用每根手指的总控表示姿势"),
    ("DETAIL", "Fingers (Detail)", "用逐节控制器表示姿势"),
    ("IK", "Fingers (IK)", "用指尖 IK 目标表示姿势"),
)


def selected_armature(context):
    obj = context.active_object
    if obj and obj.type == "ARMATURE" and obj.mode in {"OBJECT", "POSE"} and obj.select_get():
        return obj
    return None


def passes_rig_checker(obj):
    bones = {
        bone.name: bone.parent.name if bone.parent else None
        for bone in obj.data.bones
    }
    groups = CHECKER_REFERENCE["collections"]
    result = check_rig(CHECKER_REFERENCE["bones"], groups, bones, groups)
    return result.status == "match"


def is_editable(data):
    return getattr(data, "is_editable", data.library is None or data.override_library is not None)


def conversion_error(obj, insert_keys):
    if not is_editable(obj):
        return "当前骨架对象不可编辑"
    if not passes_rig_checker(obj):
        return "当前骨架未通过 MMR_RigChecker 的默认结构检测"
    animation = obj.animation_data
    action = animation.action if animation else None
    if insert_keys and action and not is_editable(action):
        return "当前动作不可编辑，无法插入关键帧"
    return None


class MMR_POSECONTVER_PG_Settings(PropertyGroup):
    limb: EnumProperty(name="肢体", items=LIMB_ITEMS, default="ARM_L")
    switch_mode: BoolProperty(
        name="同时切换 IK/FK",
        description="对齐后切换到目标模式",
        default=True,
    )
    insert_keys: BoolProperty(
        name="插入当前帧关键帧",
        description="给目标控制器打线性关键帧，同时切换时也记录 IK/FK 属性",
        default=False,
    )
    finger_side: EnumProperty(name="手", items=HAND_ITEMS, default="L")
    finger_digit: EnumProperty(name="手指", items=DIGIT_ITEMS, default="ALL")
    finger_source: EnumProperty(name="来源", items=FINGER_MODES, default="MASTER")
    finger_target: EnumProperty(name="目标", items=FINGER_MODES, default="DETAIL")
    finger_switch: BoolProperty(
        name="同时切换手指 IK/FK",
        description="对齐后使用目标组对应的手指 IK 或 FK 模式",
        default=True,
    )
    finger_keys: BoolProperty(
        name="插入当前帧关键帧",
        description="为本次转换涉及的手指控制通道插入线性关键帧",
        default=False,
    )


class MMR_POSECONTVER_OT_Snap(Operator):
    bl_idname = "mmr_pose_contver.snap"
    bl_label = "对齐 IK/FK 姿势"
    bl_description = "在同一骨架中把指定来源模式的姿势对齐到目标控制器"
    bl_options = {"REGISTER", "UNDO"}

    limb: EnumProperty(name="肢体", items=LIMB_ITEMS, default="ARM_L")
    direction: EnumProperty(name="转换方向", items=DIRECTION_ITEMS, default="IK_TO_FK")
    switch_mode: BoolProperty(name="同时切换 IK/FK", default=True)
    insert_keys: BoolProperty(name="插入当前帧关键帧", default=False)

    @classmethod
    def poll(cls, context):
        return selected_armature(context) is not None

    def execute(self, context):
        obj = selected_armature(context)
        error = conversion_error(obj, self.insert_keys)
        if error:
            self.report({"WARNING"}, error)
            return {"CANCELLED"}

        try:
            controls = snap_pose(context, obj, self.limb, self.direction, switch=self.switch_mode)
        except SnapError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}

        if self.insert_keys:
            channels = [
                channel
                for name in controls
                for channel in transform_channels(obj.pose.bones[name])
            ]
            if self.switch_mode:
                channels.append((LIMBS[self.limb].property_bone, '["IK_FK"]', -1))
            skipped = insert_pose_keys(context, obj, channels)
            if skipped:
                self.report({"WARNING"}, f"姿势已对齐，有 {skipped} 个通道未能插入关键帧")
        label = next(label for value, label, _ in LIMB_ITEMS if value == self.limb)
        target = "FK" if self.direction == "IK_TO_FK" else "IK"
        self.report({"INFO"}, f"{label}已对齐至 {target}")
        return {"FINISHED"}


class MMR_POSECONTVER_OT_SnapFingers(Operator):
    bl_idname = "mmr_pose_contver.snap_fingers"
    bl_label = "转换手指姿势"
    bl_description = "在总控、逐节控制和指尖 IK 之间转换当前帧姿势"
    bl_options = {"REGISTER", "UNDO"}

    side: EnumProperty(name="手", items=HAND_ITEMS, default="L")
    digit: EnumProperty(name="手指", items=DIGIT_ITEMS, default="ALL")
    source: EnumProperty(name="来源", items=FINGER_MODES, default="MASTER")
    target: EnumProperty(name="目标", items=FINGER_MODES, default="DETAIL")
    switch_mode: BoolProperty(name="同时切换手指 IK/FK", default=True)
    insert_keys: BoolProperty(name="插入当前帧关键帧", default=False)

    @classmethod
    def poll(cls, context):
        return selected_armature(context) is not None

    def execute(self, context):
        if self.source == self.target:
            self.report({"WARNING"}, "请选择不同的来源和目标控制组")
            return {"CANCELLED"}
        obj = selected_armature(context)
        error = conversion_error(obj, self.insert_keys)
        if error:
            self.report({"WARNING"}, error)
            return {"CANCELLED"}

        digits = tuple(value for value, _, _ in DIGIT_ITEMS[1:]) if self.digit == "ALL" else (self.digit,)
        try:
            channels = snap_fingers(
                context, obj, self.side, digits, self.source, self.target, switch=self.switch_mode,
            )
        except SnapError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}

        if self.insert_keys:
            skipped = insert_pose_keys(context, obj, channels)
            if skipped:
                self.report({"WARNING"}, f"手指姿势已转换，有 {skipped} 个通道未能插入关键帧")
                return {"FINISHED"}
        label = next(label for value, label, _ in FINGER_MODES if value == self.target)
        self.report({"INFO"}, f"已将 {len(digits)} 根手指的姿势写入 {label}")
        return {"FINISHED"}


class MMR_POSECONTVER_PT_Main(Panel):
    bl_label = "MMR_PoseContver"
    bl_idname = "MMR_POSECONTVER_PT_main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMR"

    def draw(self, context):
        layout = self.layout
        obj = selected_armature(context)
        if obj is None:
            layout.label(text="请在物体或姿态模式选中 MMR 骨架", icon="ARMATURE_DATA")
            return

        settings = context.window_manager.mmr_pose_contver
        layout.label(text=obj.name, icon="ARMATURE_DATA")
        layout.prop(settings, "limb")
        bone = obj.pose.bones.get(LIMBS[settings.limb].property_bone)
        blend = bone.get("IK_FK") if bone else None
        if isinstance(blend, (int, float)):
            mode = "IK/FK 混合"
            if blend <= 0.0001:
                mode = "IK"
            elif blend >= 0.9999:
                mode = "FK"
            layout.label(text=f"当前模式  {mode}")

        layout.prop(settings, "switch_mode")
        layout.prop(settings, "insert_keys")
        row = layout.row(align=True)
        for direction, label, _ in DIRECTION_ITEMS:
            button = row.operator(MMR_POSECONTVER_OT_Snap.bl_idname, text=label)
            button.direction = direction
            button.limb = settings.limb
            button.switch_mode = settings.switch_mode
            button.insert_keys = settings.insert_keys


class MMR_POSECONTVER_PT_Fingers(Panel):
    bl_label = "手指"
    bl_idname = "MMR_POSECONTVER_PT_fingers"
    bl_parent_id = MMR_POSECONTVER_PT_Main.bl_idname
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMR"

    @classmethod
    def poll(cls, context):
        return selected_armature(context) is not None

    def draw(self, context):
        layout = self.layout
        settings = context.window_manager.mmr_pose_contver
        layout.prop(settings, "finger_side", expand=True)
        layout.prop(settings, "finger_digit")
        layout.prop(settings, "finger_source")
        layout.prop(settings, "finger_target")
        layout.prop(settings, "finger_switch")
        layout.prop(settings, "finger_keys")
        row = layout.row()
        row.enabled = settings.finger_source != settings.finger_target
        button = row.operator(MMR_POSECONTVER_OT_SnapFingers.bl_idname)
        button.side = settings.finger_side
        button.digit = settings.finger_digit
        button.source = settings.finger_source
        button.target = settings.finger_target
        button.switch_mode = settings.finger_switch
        button.insert_keys = settings.finger_keys


CLASSES = (
    MMR_POSECONTVER_PG_Settings,
    MMR_POSECONTVER_OT_Snap,
    MMR_POSECONTVER_OT_SnapFingers,
    MMR_POSECONTVER_PT_Main,
    MMR_POSECONTVER_PT_Fingers,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.mmr_pose_contver = PointerProperty(type=MMR_POSECONTVER_PG_Settings)


def unregister():
    del bpy.types.WindowManager.mmr_pose_contver
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
