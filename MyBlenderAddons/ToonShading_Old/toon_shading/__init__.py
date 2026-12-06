bl_info = {
    "name": "GI_Toon_Shading",
    "author": "Codex",
    "version": (1, 2, 0),
    "blender": (4, 0, 0),
    "location": "材质属性 > GI_Toon_Shading",
    "description": "为当前材质应用可按部位调整的卡通着色",
    "category": "Material",
}

from importlib import reload
import sys

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, PointerProperty, StringProperty


PARTS = (
    ("AUTO", "通用（未指定）", "使用通用着色参数"),
    ("FACE", "脸部", "减弱脸部高光，可用 SDF 贴图控制脸影"),
    ("SKIN", "皮肤", "使用偏暖的暗部和较柔和的明暗过渡"),
    ("HAIR", "头发", "使用较清晰的明暗分界和宽一些的高光"),
    ("CLOTH", "服装", "使用低强度高光保留织物颜色和纹样"),
    ("METAL", "金属", "使用较亮、较窄的金属高光"),
    ("EYES", "眼睛", "保留眼部颜色和亮点"),
    ("ACCESSORY", "饰品", "对混合的装饰表面使用中等强度的高光"),
    ("PROP", "道具", "适用于手持物件等独立模型"),
)

PARAMETER_NAMES = (
    "shadow_color", "shadow_threshold", "shadow_softness", "light_slope",
    "highlight_strength", "highlight_sharpness", "normal_strength", "emission_strength",
)

PRESETS = {
    "AUTO":      ((0.57, 0.52, 0.63), 0.50, 0.06, 0.50, 0.13, 12.0, 0.40, 0.00),
    "FACE":      ((0.74, 0.58, 0.61), 0.50, 0.02, 0.50, 0.00,  6.0, 0.00, 0.00),
    "SKIN":      ((0.68, 0.50, 0.54), 0.50, 0.09, 0.50, 0.07, 12.0, 0.20, 0.00),
    "HAIR":      ((0.51, 0.43, 0.57), 0.50, 0.04, 1.00, 0.17,  6.0, 0.20, 0.00),
    "CLOTH":     ((0.55, 0.52, 0.61), 0.50, 0.06, 1.00, 0.10, 10.0, 0.65, 0.00),
    "METAL":     ((0.46, 0.46, 0.53), 0.48, 0.03, 1.00, 0.65, 32.0, 0.60, 0.00),
    "EYES":      ((0.77, 0.72, 0.84), 0.46, 0.08, 0.50, 0.23, 22.0, 0.00, 0.08),
    "ACCESSORY": ((0.54, 0.49, 0.63), 0.50, 0.05, 1.00, 0.24, 18.0, 0.55, 0.00),
    "PROP":      ((0.55, 0.51, 0.61), 0.50, 0.08, 0.50, 0.15, 14.0, 0.50, 0.00),
}

DEFAULT = dict(zip(PARAMETER_NAMES, PRESETS["AUTO"]))


def _set_part_defaults(settings, _context):
    for name, value in zip(PARAMETER_NAMES, PRESETS[settings.part]):
        setattr(settings, name, value)


def _update_face_object(settings, _context):
    obj = settings.face_object
    if not settings.face_bone:
        return
    if obj is None or obj.type != "ARMATURE" or obj.data.bones.get(settings.face_bone) is None:
        settings.face_bone = ""


class ToonShadingSettings(bpy.types.PropertyGroup):
    part: EnumProperty(
        name="部位", items=PARTS, default="AUTO", update=_set_part_defaults,
        description="选择脸部、头发等部位会重新载入一套默认数值。调好后再点击应用",
    )
    shadow_color: FloatVectorProperty(
        name="阴影色", description="给暗面染色。越接近黑色，暗面越深。越接近白色，暗面越接近原底色",
        subtype="COLOR", size=3, min=0.0, max=1.0, default=DEFAULT["shadow_color"],
    )
    shadow_threshold: FloatProperty(
        name="明暗分界", description="调高会让阴影覆盖更多表面，调低会让更多表面进入亮部",
        min=0.0, max=1.0, default=DEFAULT["shadow_threshold"],
    )
    shadow_softness: FloatProperty(
        name="阴影过渡", description="调低会得到清晰的卡通阴影边，调高会让亮面和暗面之间的过渡更柔和",
        min=0.001, max=0.5, soft_max=0.2, precision=3, default=DEFAULT["shadow_softness"],
    )
    light_slope: FloatProperty(
        name="受光斜率", description="调高后，朝灯面和背灯面的受光差别更大。调低后，表面转动时明暗变化更缓",
        min=0.1, max=2.0, default=DEFAULT["light_slope"],
    )
    highlight_strength: FloatProperty(
        name="高光强度", description="控制亮斑或发丝亮带有多亮。调到 0 会关闭高光",
        min=0.0, max=5.0, soft_max=1.0, default=DEFAULT["highlight_strength"],
    )
    highlight_sharpness: FloatProperty(
        name="高光锐度", description="调高会把高光收成更窄的亮线或亮点，调低会让高光铺得更开",
        min=1.0, max=128.0, soft_max=64.0, default=DEFAULT["highlight_sharpness"],
    )
    normal_strength: FloatProperty(
        name="原材质法线影响",
        description="原材质接有凹凸或法线贴图时，调高会让这些细节更明显。0 只用网格法线，1 完全沿用原法线输入",
        min=0.0, max=1.0, default=DEFAULT["normal_strength"],
    )
    emission_strength: FloatProperty(
        name="额外自发光", description="调高会提亮整个材质，亮面和暗面都会变亮。0 保留基础着色亮度",
        min=0.0, max=10.0, soft_max=2.0, default=DEFAULT["emission_strength"],
    )
    lightmap: PointerProperty(
        name="Lightmap", type=bpy.types.Image,
        description="用贴图给不同部位分配明暗和高光。G 控制哪里容易变亮，Alpha 选择色带行，R 和 B 控制高光",
    )
    shadow_ramp: PointerProperty(
        name="阴影色带", type=bpy.types.Image,
        description="用贴图提供阴影颜色。插件在图的右半边从左往右查找由暗到亮的颜色，纵向可放不同配色",
    )
    ramp_row: FloatProperty(
        name="色带采样行", description="整个材质从色带图的哪一行取色。0 是图底部，1 是图顶部",
        min=0.0, max=1.0, default=0.5,
    )
    ramp_rows: FloatVectorProperty(
        name="分区采样行",
        description="给不同 Lightmap Alpha 区域选色带行。第 1 区的 Alpha 最高，第 5 区最低。0 取图底部，1 取图顶部",
        size=5, min=0.0, max=1.0, default=(0.9, 0.7, 0.5, 0.3, 0.1),
    )
    face_sdf: PointerProperty(
        name="脸部 SDF", type=bpy.types.Image,
        description="选择与脸部 UV 对应的阴影图。灯光从另一侧照来时，节点会镜像取样，让脸影沿图中设计的形状移动",
    )
    face_sdf_threshold: FloatProperty(
        name="脸影阈值偏移", description="0.5 是起点。调高会让脸影盖得更多，调低会让更多脸部露在亮面",
        min=0.0, max=1.0, default=0.5,
    )
    direction_object: PointerProperty(
        name="方向对象", type=bpy.types.Object,
        description="选择一盏灯或一个空物体。应用后旋转它就能移动阴影和高光。留空时使用场景的 TOON_灯光方向",
    )
    face_object: PointerProperty(
        name="脸部定位对象", type=bpy.types.Object, update=_update_face_object,
        description="设置脸的朝向参考。选择跟随头部的空物体或骨架，脸影就会随参考对象转动。留空时使用网格自身的局部坐标",
    )
    face_bone: StringProperty(
        name="脸部定位骨骼", description="选择头骨后，脸影会跟着头骨转动，适用于角色单独转头的动画",
    )
    use_original_color: BoolProperty(
        name="沿用原材质颜色",
        description="开启时使用可识别的原贴图或底色，保留原有花纹。关闭时用下方的基础色统一上色",
        default=True,
    )
    base_color: FloatVectorProperty(
        name="基础色", description="设置统一底色，阴影和高光会叠在这个颜色上。透明度仍沿用原材质",
        subtype="COLOR", size=4, min=0.0, max=1.0, default=(0.65, 0.65, 0.65, 1.0),
    )


def _current_material(context):
    material = getattr(context, "material", None)
    if material is not None:
        return material

    obj = getattr(context, "object", None) or getattr(context, "active_object", None)
    return getattr(obj, "active_material", None)


def _editable_material(operator, context):
    material = _current_material(context)
    if material is None:
        operator.poll_message_set("请先选择一个材质")
        return None
    editable = getattr(material, "is_editable", material.library is None or material.override_library is not None)
    if not editable:
        operator.poll_message_set("该材质是只读的")
        return None
    return material


class MATERIAL_OT_apply_toon_shading(bpy.types.Operator):
    bl_idname = "material.apply_toon_shading"
    bl_label = "应用卡通着色"
    bl_description = "用当前参数生成或更新选中材质的卡通着色。改完参数后，再点一次即可更新"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _editable_material(cls, context) is not None

    def execute(self, context):
        from .material import apply_material

        material = _current_material(context)
        try:
            message = apply_material(context, material, material.toon_shading)
        except (ValueError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        self.report({"INFO"}, message)
        return {"FINISHED"}


class MATERIAL_OT_revert_toon_shading(bpy.types.Operator):
    bl_idname = "material.revert_toon_shading"
    bl_label = "回撤卡通着色"
    bl_description = "恢复当前材质应用卡通着色前的设置"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        from .material import has_toon_shading

        material = _editable_material(cls, context)
        if material is None:
            return False
        if not has_toon_shading(material):
            cls.poll_message_set("该材质尚未应用卡通着色")
            return False
        return True

    def execute(self, context):
        from .material import revert_material

        try:
            message = revert_material(_current_material(context))
        except (ValueError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        self.report({"INFO"}, message)
        return {"FINISHED"}


class MATERIAL_PT_toon_shading(bpy.types.Panel):
    bl_label = "GI_Toon_Shading"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        return _current_material(context) is not None

    def draw(self, context):
        settings = _current_material(context).toon_shading
        has_sdf = settings.part == "FACE" and settings.face_sdf is not None
        has_highlight = settings.highlight_strength > 0.0
        layout = self.layout
        controls = layout.column(align=True)
        controls.use_property_split = True
        controls.use_property_decorate = False
        controls.prop(settings, "part")

        layout.label(text="着色参数")
        box = layout.box()
        parameters = box.column(align=True)
        parameters.use_property_split = True
        parameters.use_property_decorate = False
        parameters.prop(settings, "use_original_color")
        if not settings.use_original_color:
            parameters.prop(settings, "base_color")

        for name in PARAMETER_NAMES:
            if name == "shadow_color" and settings.shadow_ramp is not None:
                continue
            if has_sdf and name in {"shadow_threshold", "light_slope"}:
                continue
            if not has_highlight and (name == "highlight_sharpness" or (has_sdf and name == "normal_strength")):
                continue
            parameters.prop(settings, name)

        box.separator()
        box.label(text="可选贴图与定位")
        properties = box.column(align=True)
        properties.use_property_split = True
        properties.use_property_decorate = False
        properties.prop(settings, "direction_object")
        if settings.direction_object is None:
            box.label(text="方向对象留空时创建专用空物体。")
        if not has_sdf or has_highlight or settings.shadow_ramp is not None:
            properties.prop(settings, "lightmap")
        properties.prop(settings, "shadow_ramp")
        if settings.shadow_ramp is not None:
            if settings.lightmap is None:
                properties.prop(settings, "ramp_row")
            else:
                for index in range(5):
                    properties.prop(settings, "ramp_rows", index=index, text=f"分区采样行 {index + 1}")
        if settings.part == "FACE":
            properties.prop(settings, "face_sdf")
            if has_sdf:
                properties.prop(settings, "face_sdf_threshold")
                properties.prop(settings, "face_object")
                if settings.face_object is not None and settings.face_object.type == "ARMATURE":
                    properties.prop_search(settings, "face_bone", settings.face_object.data, "bones")

        actions = layout.row(align=True)
        actions.operator(MATERIAL_OT_apply_toon_shading.bl_idname, icon="SHADING_RENDERED")
        actions.operator(MATERIAL_OT_revert_toon_shading.bl_idname, icon="LOOP_BACK")


CLASSES = (
    ToonShadingSettings,
    MATERIAL_OT_apply_toon_shading,
    MATERIAL_OT_revert_toon_shading,
    MATERIAL_PT_toon_shading,
)


def register():
    # Blender can reload the add-on entry point while retaining its submodules.
    for name in ("shader", "material"):
        module = sys.modules.get(f"{__name__}.{name}")
        if module is not None:
            reload(module)
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Material.toon_shading = PointerProperty(type=ToonShadingSettings)


def unregister():
    del bpy.types.Material.toon_shading
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
