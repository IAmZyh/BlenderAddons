"""Display sampled object and skeletal animation as ghosts in the 3D viewport."""

import traceback
from pathlib import Path

import bpy
from bpy.props import BoolProperty, FloatProperty, IntProperty, PointerProperty

from . import sampling, viewport


class OAP_PG_settings(bpy.types.PropertyGroup):
    use_surface_color: BoolProperty(
        name="上色", default=False,
        description="渲染预览时使用网格各面的材质基础色、贴图或颜色属性",
    )
    frame_start: IntProperty(
        name="起始帧", default=1, min=-1048574, max=1048574,
        description="包含在预览中的第一帧",
    )
    frame_end: IntProperty(
        name="结束帧", default=24, min=-1048574, max=1048574,
        description="包含在预览中的最后一帧",
    )
    frame_step: IntProperty(
        name="帧间隔", default=4, min=1, max=2097148,
        description="从起始帧开始，每隔这么多帧取样一次，始终包含结束帧",
    )
    opacity_start: FloatProperty(
        name="起始帧不透明度", subtype='FACTOR', default=0.15, min=0.0, max=1.0,
        description="第一帧快照的不透明度，0 表示完全透明",
    )
    opacity_end: FloatProperty(
        name="结束帧不透明度", subtype='FACTOR', default=0.7, min=0.0, max=1.0,
        description="最后一帧快照的不透明度，中间按实际帧号线性插值",
    )


def _source(context):
    obj = context.active_object
    if obj is not None and obj.select_get(view_layer=context.view_layer):
        return obj
    return None


class OAP_OT_render(bpy.types.Operator):
    bl_idname = "object_animation_preview.render"
    bl_label = "渲染预览"
    bl_description = "计算所选物体或骨架在各采样帧的网格，并在视口中叠加显示"

    @classmethod
    def poll(cls, context):
        if context.mode not in {'OBJECT', 'POSE'}:
            cls.poll_message_set("请切换到物体模式或姿态模式")
            return False
        if _source(context) is None:
            cls.poll_message_set("请先选择一个骨架或物体")
            return False
        return True

    def execute(self, context):
        scene = context.scene
        source = _source(context)
        settings = scene.object_animation_preview
        start, end = settings.frame_start, settings.frame_end
        if end < start:
            self.report({'WARNING'}, "结束帧必须大于或等于起始帧")
            return {'CANCELLED'}

        targets = sampling.resolve_targets(context, source)
        if not targets:
            self.report({'WARNING'}, "所选物体或骨架没有可预览的网格")
            return {'CANCELLED'}
        if not sampling.has_animation(source, targets):
            self.report({'WARNING'}, "所选物体、骨架及其关联网格上未找到动画")
            return {'CANCELLED'}

        frames = sampling.sample_frames(start, end, settings.frame_step)
        first, last = settings.opacity_start, settings.opacity_end
        snapshots = []
        wm = context.window_manager

        def collect(frame, parts):
            opacity = sampling.frame_opacity(frame, start, end, first, last)
            snapshots.append((frame, opacity, parts))
            wm.progress_update(len(snapshots))

        wm.progress_begin(0, len(frames))
        try:
            sampling.capture(context, targets, frames, collect,
                             use_surface_color=settings.use_surface_color)
            if not any(parts for _, _, parts in snapshots):
                self.report({'WARNING'}, "采样范围内没有可显示的网格面")
                return {'CANCELLED'}
            viewport.replace(scene, snapshots, source.name)
        except MemoryError:
            self.report({'ERROR'}, "采样所需的内存不足，请增大帧间隔或缩短范围")
            return {'CANCELLED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, f"无法生成预览：{exc}")
            return {'CANCELLED'}
        finally:
            wm.progress_end()
        self.report({'INFO'}, f"已生成 {len(frames)} 帧预览")
        return {'FINISHED'}


class OAP_OT_clear(bpy.types.Operator):
    bl_idname = "object_animation_preview.clear"
    bl_label = "清除预览"
    bl_description = "移除当前场景中的动画快照"

    @classmethod
    def poll(cls, context):
        return context.scene is not None and viewport.info(context.scene) is not None

    def execute(self, context):
        viewport.clear(context.scene)
        return {'FINISHED'}


def _uninstall_target(context):
    # Blender gives installed extensions the name bl_ext.<repo module>.<package>.
    # A source checkout imported for development has no installation to remove.
    namespace, *parts = __package__.split(".")
    if namespace != "bl_ext" or len(parts) != 2:
        return None
    module, package = parts
    for repo in context.preferences.extensions.repos:
        if repo.module != module:
            continue
        if repo.enabled and repo.source != 'SYSTEM' and Path(repo.directory, package) == Path(__file__).parent:
            return repo.directory, package
        break
    return None


def _draw_uninstall_entry(layout, context):
    row = layout.row()
    row.enabled = _uninstall_target(context) is not None
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator("wm.call_menu", text="卸载插件", icon='TRASH').name = OAP_MT_confirm_uninstall.bl_idname


class OAP_MT_confirm_uninstall(bpy.types.Menu):
    bl_idname = "OAP_MT_confirm_uninstall"
    bl_label = "卸载“物体动画效果预览”？"

    def draw(self, context):
        layout = self.layout
        target = _uninstall_target(context)
        if target is None:
            layout.label(text="当前副本未安装在可卸载的扩展仓库中", icon='INFO')
            return
        layout.label(text="插件将被禁用并从 Blender 中移除")
        layout.operator_context = 'INVOKE_DEFAULT'
        # Starting Blender's operator directly lets it unregister this extension
        # before removing its files, without an add-on operator on the stack.
        op = layout.operator("extensions.package_uninstall", text="确认卸载", icon='TRASH')
        op.repo_directory, op.pkg_id = target


class OAP_AP_preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    def draw(self, context):
        _draw_uninstall_entry(self.layout, context)


class OAP_PT_preview(bpy.types.Panel):
    bl_label = "物体动画效果预览"
    bl_idname = "OAP_PT_preview"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "动画预览"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.object_animation_preview
        source = _source(context)
        if source:
            icon = 'ARMATURE_DATA' if source.type == 'ARMATURE' else 'OBJECT_DATA'
            layout.label(text=source.name, icon=icon)
        else:
            layout.label(text="请选择一个骨架或物体", icon='INFO')

        fields = layout.column(align=True)
        fields.use_property_split = True
        fields.use_property_decorate = False
        fields.prop(settings, "frame_start")
        fields.prop(settings, "frame_end")
        fields.prop(settings, "frame_step")
        layout.separator()
        opacity = layout.column(align=True)
        opacity.use_property_split = True
        opacity.use_property_decorate = False
        opacity.prop(settings, "opacity_start", slider=True)
        final = opacity.row()
        final.enabled = settings.frame_start != settings.frame_end
        final.prop(settings, "opacity_end", slider=True)

        layout.separator()
        layout.prop(settings, "use_surface_color")
        span = settings.frame_end - settings.frame_start
        if span < 0:
            layout.label(text="结束帧早于起始帧", icon='ERROR')
        else:
            count = 1 + (span + settings.frame_step - 1) // settings.frame_step
            layout.label(text=f"采样 {count} 帧", icon='TIME')
        render = layout.row()
        render.enabled = span >= 0
        render.operator(OAP_OT_render.bl_idname, icon='RENDER_STILL')
        current = viewport.info(scene)
        if current is not None:
            label, count = current
            layout.label(text=f"{label} · {count} 帧快照")
            error = viewport.draw_error(scene)
            if error:
                layout.label(text="视口绘制失败，请重新渲染预览", icon='ERROR')
                layout.label(text=error)
            elif not context.space_data.overlay.show_overlays:
                layout.label(text="开启视口叠加层即可显示快照", icon='HIDE_ON')
            layout.operator(OAP_OT_clear.bl_idname, icon='X')
        layout.separator()
        _draw_uninstall_entry(layout, context)


_CLASSES = (OAP_PG_settings, OAP_OT_render, OAP_OT_clear, OAP_MT_confirm_uninstall,
            OAP_AP_preferences, OAP_PT_preview)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.object_animation_preview = PointerProperty(type=OAP_PG_settings)
    viewport.register()


def unregister():
    viewport.unregister()
    del bpy.types.Scene.object_animation_preview
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
