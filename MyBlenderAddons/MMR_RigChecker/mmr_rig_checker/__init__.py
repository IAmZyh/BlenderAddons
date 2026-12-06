bl_info = {
    "name": "MMR_RigChecker",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "3D View > Sidebar > MMR > MMR_RigChecker",
    "description": "检查骨架是否符合 MikuMikuRig 控制器的骨骼结构",
    "category": "Rigging",
}

import json
from collections import Counter
from pathlib import Path

import bpy
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    CollectionProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup

from .matcher import check_rig


with Path(__file__).with_name("reference.json").open(encoding="utf-8") as reference_file:
    REFERENCE = json.load(reference_file)

COLLECTION_NAMES = tuple(REFERENCE["collections"])

STATUS_LABELS = {
    "MATCH": ("符合 MMR 控制骨架结构", "CHECKMARK"),
    "MISMATCH": ("与 MMR 控制骨架结构不符", "ERROR"),
    "INSUFFICIENT": ("检测依据不足", "INFO"),
}

RESULT_DETAILS = {
    "no_selection": ("请至少勾选一个参考集合",),
    "too_little_structure": ("请勾选更多参考集合后检测",),
    "name_coverage": ("选定范围内的同名骨骼太少",),
    "parent_coverage": ("选定范围内的父子关系差异较多",),
    "signature_excluded": ("请勾选 Torso (Redirect)", "或 _parent 以识别 MMR"),
    "missing_signature": ("未找到足够的 MMR 特有结构",),
}


def active_armature(context):
    obj = context.active_object
    if obj and obj.type == "ARMATURE" and obj.select_get():
        return obj
    return None


def current_bones(obj):
    if obj.mode == "EDIT":
        return obj.data.edit_bones
    return obj.data.bones


def invalidate_result(settings, _context):
    settings.status = ""


class MMR_RIGCHECKER_PG_CollectionResult(PropertyGroup):
    found: IntProperty()
    total: IntProperty()
    links: IntProperty()
    comparable_links: IntProperty()


class MMR_RIGCHECKER_PG_Settings(PropertyGroup):
    enabled_collections: BoolVectorProperty(
        name="参与检测的骨骼集合",
        description="以参考骨架中这个集合的骨骼为检测依据",
        size=len(COLLECTION_NAMES),
        default=(True,) * len(COLLECTION_NAMES),
        update=invalidate_result,
    )
    status: StringProperty(options={"SKIP_SAVE"})
    reason: StringProperty(options={"SKIP_SAVE"})
    result_object: PointerProperty(type=bpy.types.Object, options={"SKIP_SAVE"})
    found_bones: IntProperty(options={"SKIP_SAVE"})
    expected_bones: IntProperty(options={"SKIP_SAVE"})
    matching_links: IntProperty(options={"SKIP_SAVE"})
    comparable_links: IntProperty(options={"SKIP_SAVE"})
    collection_results: CollectionProperty(type=MMR_RIGCHECKER_PG_CollectionResult)


class MMR_RIGCHECKER_OT_Check(Operator):
    bl_idname = "mmr_rig_checker.check"
    bl_label = "检测当前骨架"
    bl_description = "比对勾选集合中的骨骼名称和父子关系"

    @classmethod
    def poll(cls, context):
        return active_armature(context) is not None

    def execute(self, context):
        obj = active_armature(context)
        settings = context.window_manager.mmr_rig_checker
        enabled = {
            name for name, use in zip(COLLECTION_NAMES, settings.enabled_collections) if use
        }
        bones = {
            bone.name: bone.parent.name if bone.parent else None
            for bone in current_bones(obj)
        }
        result = check_rig(REFERENCE["bones"], REFERENCE["collections"], bones, enabled)

        settings.result_object = obj
        settings.status = result.status.upper()
        settings.reason = result.reason
        settings.found_bones = result.matched_bones
        settings.expected_bones = result.total_bones
        settings.matching_links = result.matched_links
        settings.comparable_links = result.comparable_links
        settings.collection_results.clear()
        for group in result.collections:
            entry = settings.collection_results.add()
            entry.name = group.name
            entry.found = group.matched_bones
            entry.total = group.total_bones
            entry.links = group.matched_links
            entry.comparable_links = group.comparable_links
        return {"FINISHED"}


class MMR_RIGCHECKER_OT_SetCollections(Operator):
    bl_idname = "mmr_rig_checker.set_collections"
    bl_label = "选择检测集合"
    bl_description = "同时勾选或取消所有参考骨骼集合"

    enabled: BoolProperty(default=True, options={"SKIP_SAVE"})

    def execute(self, context):
        settings = context.window_manager.mmr_rig_checker
        settings.enabled_collections = (self.enabled,) * len(COLLECTION_NAMES)
        return {"FINISHED"}


class MMR_RIGCHECKER_PT_Main(Panel):
    bl_label = "MMR_RigChecker"
    bl_idname = "MMR_RIGCHECKER_PT_main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMR"

    def draw(self, context):
        layout = self.layout
        obj = active_armature(context)
        settings = context.window_manager.mmr_rig_checker
        layout.label(text=obj.name if obj else "请选择一个骨架", icon="ARMATURE_DATA")
        layout.operator(MMR_RIGCHECKER_OT_Check.bl_idname, icon="VIEWZOOM")
        if not settings.status or settings.result_object != obj:
            return

        box = layout.box()
        label, icon = STATUS_LABELS[settings.status]
        box.label(text=f"上次检测 · {label}", icon=icon)
        box.label(text=f"骨骼名称 {settings.found_bones} / {settings.expected_bones}")
        box.label(text=f"可比父子关系 {settings.matching_links} / {settings.comparable_links}")
        for line in RESULT_DETAILS.get(settings.reason, ()):
            box.label(text=line)


class MMR_RIGCHECKER_PT_Reference(Panel):
    bl_label = "参考骨骼集合"
    bl_idname = "MMR_RIGCHECKER_PT_reference"
    bl_parent_id = MMR_RIGCHECKER_PT_Main.bl_idname
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMR"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        settings = context.window_manager.mmr_rig_checker
        self.layout.label(text=f"{sum(settings.enabled_collections)} / {len(COLLECTION_NAMES)}")

    def draw(self, context):
        layout = self.layout
        settings = context.window_manager.mmr_rig_checker
        has_result = settings.status and settings.result_object == active_armature(context)
        row = layout.row(align=True)
        row.operator(MMR_RIGCHECKER_OT_SetCollections.bl_idname, text="全选").enabled = True
        row.operator(MMR_RIGCHECKER_OT_SetCollections.bl_idname, text="全不选").enabled = False
        if has_result:
            layout.label(text="骨骼名称 · 可比父子关系")

        column = layout.column(align=True)
        for index, name in enumerate(COLLECTION_NAMES):
            row = column.row(align=True)
            result = settings.collection_results.get(name) if has_result else None
            split = row.split(factor=0.57 if has_result else 0.72, align=True)
            split.prop(settings, "enabled_collections", index=index, text=name, toggle=0)
            if result:
                split.label(text=f"{result.found}/{result.total} · {result.links}/{result.comparable_links}")
            else:
                split.label(text=str(len(REFERENCE["collections"][name])) if not has_result else "跳过")


class MMR_RIGCHECKER_PT_TargetCollections(Panel):
    bl_label = "当前骨架的集合"
    bl_idname = "MMR_RIGCHECKER_PT_target_collections"
    bl_parent_id = MMR_RIGCHECKER_PT_Main.bl_idname
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMR"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return active_armature(context) is not None

    def draw(self, context):
        obj = active_armature(context)
        collections = getattr(obj.data, "collections_all", obj.data.collections)
        layout = self.layout
        if not collections:
            layout.label(text="当前骨架没有骨骼集合")
            return

        counts = Counter(
            collection.name
            for bone in current_bones(obj)
            for collection in bone.collections
        )
        column = layout.column(align=True)
        for collection in collections:
            row = column.row(align=True)
            row.label(text=collection.name)
            row.label(text=str(counts[collection.name]))


CLASSES = (
    MMR_RIGCHECKER_PG_CollectionResult,
    MMR_RIGCHECKER_PG_Settings,
    MMR_RIGCHECKER_OT_Check,
    MMR_RIGCHECKER_OT_SetCollections,
    MMR_RIGCHECKER_PT_Main,
    MMR_RIGCHECKER_PT_Reference,
    MMR_RIGCHECKER_PT_TargetCollections,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.mmr_rig_checker = PointerProperty(type=MMR_RIGCHECKER_PG_Settings)


def unregister():
    del bpy.types.WindowManager.mmr_rig_checker
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
