bl_info = {
    "name": "表情形态键插入",
    "author": "Rouge",
    "version": (1, 5, 3),
    "blender": (4, 0, 0),
    "location": "3D 视图 > 侧栏 > 表情形态键插入",
    "description": "插入或去除可打关键帧的脸红和脸黑形态键",
    "category": "Object",
}

from array import array
from importlib import invalidate_caches
import sys

import bmesh
import bpy

# Blender's legacy installer reloads the package without unloading its helper modules.
for _component in ("animation", "custom", "detect", "materials", "shader"):
    sys.modules.pop(f"{__name__}.{_component}", None)
    globals().pop(_component, None)
invalidate_caches()

from .animation import check_shape_key_action_cleanup, clear_shape_key_action_channels
from .custom import find_custom_face_targets
from .detect import extend_shade_targets, find_face_targets, stored_projection_targets
from .materials import (
    legacy_material_orphans, material_copy_name, material_effect_tags, material_origin,
    record_material_copy, record_material_groups, release_material_copy, retire_materials,
)
from .shader import (
    ATTRIBUTE, KEY_NAME, TAG, SHADE_ATTRIBUTE, SHADE_NAME, SHADE_TAG,
    copy_material_with_blush, copy_material_without_effect, effect_group,
    find_color_input, material_uses_control, removable_effects,
)


class BlushError(Exception):
    pass


def _is_editable(data):
    return getattr(data, "is_editable", data.library is None)


def _ancestors(obj):
    while obj.parent:
        obj = obj.parent
        yield obj


def _character_meshes(context, selected, include_face_parts=False):
    meshes = [obj for obj in context.view_layer.objects if obj.type == "MESH"]
    direct_rigs = {mesh: mesh.find_armature() for mesh in meshes}
    rigs = direct_rigs
    if include_face_parts:
        rigs = {
            mesh: rig or next(
                (parent if parent.type == "ARMATURE" else direct_rigs[parent]
                 for parent in _ancestors(mesh)
                 if parent.type == "ARMATURE" or direct_rigs.get(parent) is not None),
                None,
            )
            for mesh, rig in direct_rigs.items()
        }
    characters = {}
    for obj in selected:
        rig = obj if obj.type == "ARMATURE" else rigs.get(obj)
        if rig is not None:
            character = characters.setdefault(rig, set())
            character.update(mesh for mesh in meshes if rigs[mesh] == rig)
            if obj.type == "MESH":
                character.add(obj)
        elif obj.type == "EMPTY":
            descendants = [mesh for mesh in meshes if obj in _ancestors(mesh)]
            for mesh in descendants:
                characters.setdefault(rigs[mesh] or obj, set()).add(mesh)
        elif obj.type == "MESH":
            root = obj
            if include_face_parts:
                while root.parent and root.parent.type == "MESH":
                    root = root.parent
                if root.parent and root.parent.type == "EMPTY":
                    root = root.parent
            character = characters.setdefault(root, set())
            character.add(obj)
            if include_face_parts:
                character.update(mesh for mesh in meshes
                                 if rigs[mesh] is None and (mesh == root or root in _ancestors(mesh)))
    return {
        root: sorted(group, key=lambda obj: obj.name)
        for root, group in characters.items() if group
    }


def _effect_control(obj, shade=False):
    keys = obj.data.shape_keys
    if keys and keys.get(SHADE_TAG if shade else TAG):
        return keys.key_blocks.get(SHADE_NAME if shade else KEY_NAME)
    return None


def _prepare(context, targets, control, shade):
    planned = []
    unsupported = []
    engine = context.scene.render.engine
    attribute_name = SHADE_ATTRIBUTE if shade else ATTRIBUTE
    key_name = SHADE_NAME if shade else KEY_NAME
    for obj, slots, corners in targets:
        supported = []
        for index in slots:
            material = obj.material_slots[index].material
            address = find_color_input(material, engine)
            if address is not None:
                supported.append((index, material, address))
            elif material is not None:
                unsupported.append(material.name)
        if not supported:
            continue
        if not _is_editable(obj) or (not _is_editable(obj.data) and obj.data.users == 1):
            raise BlushError(f"{obj.name} 的网格不可编辑")
        attribute = obj.data.attributes.get(attribute_name)
        if attribute and (
            attribute.domain != "CORNER" or attribute.data_type != "FLOAT_VECTOR"
            or control is None
            or (_effect_control(obj, shade) != control and not any(
                material_uses_control(material, address, control, shade=shade)
                for _index, material, address in supported
            ))
        ):
            raise BlushError(f"{obj.name} 已有同名的{key_name}投影属性，无法安全更新")
        planned.append((obj, supported, corners))
    if not planned:
        if unsupported:
            raise BlushError("识别到脸部，但找不到可以接入的底色插口")
        raise BlushError("未识别到可用的脸部皮肤网格或材质")
    return planned, unsupported


def _face_size(plan):
    obj, materials, _corners = plan
    slots = {index for index, _material, _address in materials}
    return sum(poly.material_index in slots for poly in obj.data.polygons)


def _apply_character(context, objects, manual_targets=None, *, shade=False):
    key_name = SHADE_NAME if shade else KEY_NAME
    tag = SHADE_TAG if shade else TAG
    attribute_name = SHADE_ATTRIBUTE if shade else ATTRIBUTE
    preferred = manual_targets[0][0] if manual_targets else None
    controller = preferred if preferred is not None and _effect_control(preferred, shade) is not None else None
    if controller is None:
        controller = next((obj for obj in objects if _effect_control(obj, shade) is not None), None)

    control = _effect_control(controller, shade) if controller is not None else None
    refresh_blush = manual_targets is None and control is not None and not shade
    if manual_targets is not None:
        targets = manual_targets
    elif control is None:
        targets = find_face_targets(objects, shade=shade)
    elif shade:
        targets = extend_shade_targets(objects)
        if not targets:
            return None, []
    else:
        targets = stored_projection_targets(objects, attribute_name)
        if not targets:
            raise BlushError("找不到已有的脸红投影，请在编辑模式重新点选三个顶点")
    planned, unsupported = _prepare(context, targets, control, shade)
    if refresh_blush:
        planned = [
            (obj, materials, corners)
            for obj, materials, corners in planned
            if any(not material_uses_control(material, address, control) for _index, material, address in materials)
        ]
        if not planned:
            return None, unsupported
    if controller is None:
        controller = planned[0][0] if shade else max(planned, key=_face_size)[0]
    key_data = controller.data.shape_keys
    if control is None and key_data and key_name in key_data.key_blocks:
        raise BlushError(f"{controller.name} 已有名为「{key_name}」的形态键")
    if key_data and not key_data.use_relative:
        raise BlushError(f"{controller.name} 使用绝对形态键")

    group = effect_group(shade=shade)
    original_meshes = []
    changed_attributes = []
    changed_slots = []
    created_materials = []
    created_groups = []
    basis = added_key = None
    try:
        for obj, _materials, corners in planned:
            if obj.data.users > 1 or not _is_editable(obj.data):
                original_meshes.append((obj, obj.data))
                obj.data = obj.data.copy()
            attribute = obj.data.attributes.get(attribute_name)
            previous = None
            if attribute is None:
                attribute = obj.data.attributes.new(attribute_name, "FLOAT_VECTOR", "CORNER")
            else:
                previous = array("f", [0.0]) * len(corners)
                attribute.data.foreach_get("vector", previous)
            changed_attributes.append((obj.data, attribute, previous))
            attribute.data.foreach_set("vector", corners)
            obj.data.update()

        if control is None:
            if controller.data.shape_keys is None:
                basis = controller.shape_key_add(name="Basis", from_mix=False)
            added_key = controller.shape_key_add(name=key_name, from_mix=False)
            added_key.relative_key = added_key.id_data.reference_key
            coordinates = array("f", [0.0]) * (len(added_key.data) * 3)
            added_key.relative_key.data.foreach_get("co", coordinates)
            added_key.data.foreach_set("co", coordinates)
            added_key.slider_min = 0.0
            added_key.slider_max = 1.0
            added_key.value = 0.5
        key = added_key if added_key is not None else _effect_control(controller, shade)

        replacements = {}
        for obj, materials, _corners in planned:
            for index, material, address in materials:
                if control is not None and material_uses_control(material, address, key, shade=shade):
                    continue
                origin = material_origin(obj, index, material)
                replacement_key = material, origin
                if replacement_key not in replacements:
                    copy = copy_material_with_blush(
                        material, address, key, group, created_materials, created_groups, shade=shade
                    )
                    record_material_copy(copy, origin)
                    replacements[replacement_key] = copy, material_copy_name(origin, material_effect_tags(copy))
                slot = obj.material_slots[index]
                changed_slots.append((obj, index, slot.link, slot.material))
                slot.link = "OBJECT"
                slot.material = replacements[replacement_key][0]

        record_material_groups(created_groups)
        key.id_data[tag] = 1
        key.id_data.update_tag()
        context.view_layer.update()
    except Exception:
        for obj, index, link, material in reversed(changed_slots):
            slot = obj.material_slots[index]
            slot.link = "OBJECT"
            slot.material = material if link == "OBJECT" else None
            slot.link = link
        for material in reversed(created_materials):
            bpy.data.materials.remove(material)
        for tree in created_groups:
            bpy.data.node_groups.remove(tree)
        if added_key is not None:
            if tag in added_key.id_data:
                del added_key.id_data[tag]
            controller.shape_key_remove(added_key)
        if basis is not None:
            controller.shape_key_remove(basis)
        for mesh, attribute, previous in changed_attributes:
            if previous is None:
                mesh.attributes.remove(attribute)
            else:
                attribute.data.foreach_set("vector", previous)
            mesh.update()
        for obj, original in original_meshes:
            copy = obj.data
            obj.data = original
            if copy.users == 0:
                bpy.data.meshes.remove(copy)
        raise

    retire_materials(material for _obj, _index, _link, material in changed_slots)
    for copy, name in replacements.values():
        copy.name = name
    return controller, unsupported


def _removal_plan(objects, controller, key, shade):
    members = set(objects)
    affected = {controller}
    bindings = {}
    slots = []
    for obj in bpy.data.objects:
        for index, slot in enumerate(obj.material_slots):
            material = slot.material
            if material is None or not material.node_tree:
                continue
            if material not in bindings:
                bindings[material] = removable_effects(material, key, shade=shade)
            locations = bindings[material]
            if not locations:
                continue
            if obj not in members:
                raise BlushError(f"该表情还驱动角色分组外的材质（{obj.name}）")
            slots.append((obj, index, slot.link, material, locations))
            affected.add(obj)

    name = SHADE_ATTRIBUTE if shade else ATTRIBUTE
    attributes = []
    for obj in affected:
        if not _is_editable(obj):
            raise BlushError(f"{obj.name} 不可编辑")
        mesh = obj.data
        attr = mesh.attributes.get(name)
        own_attr = attr is not None and attr.domain == "CORNER" and attr.data_type == "FLOAT_VECTOR"
        if obj == controller or own_attr:
            if not _is_editable(mesh) or mesh.users - int(mesh.use_fake_user) > 1:
                raise BlushError(f"{obj.name} 的网格数据被共享或不可编辑")
        if own_attr:
            attributes.append((mesh, attr))
    return slots, attributes


def _remove_effect(objects, controller, key, shade):
    key_data = key.id_data
    if key == key_data.reference_key:
        raise BlushError("该形态键是基准形态")
    check_shape_key_action_cleanup(key)
    slots, attributes = _removal_plan(objects, controller, key, shade)
    retired = {material for _obj, _index, _link, material, _locations in slots}
    retired.update(legacy_material_orphans(key, shade=shade))
    for obj in objects:
        other = _effect_control(obj, not shade)
        if other is not None:
            retired.update(legacy_material_orphans(other, shade=not shade))
    materials = []
    groups = []
    replacements = {}
    rename = {}
    changed = []
    try:
        for obj, index, link, material, locations in slots:
            origin = material_origin(obj, index, material)
            replacement_key = material, origin
            if replacement_key not in replacements:
                copy = copy_material_without_effect(material, locations, materials, groups)
                remaining = material_effect_tags(copy)
                original, original_link, _base_name = origin
                if not remaining and original is not None and original != material:
                    record_material_copy(copy, origin)
                    retired.add(copy)
                    replacements[replacement_key] = original, original_link
                else:
                    if remaining:
                        record_material_copy(copy, origin)
                    else:
                        release_material_copy(copy)
                    rename[copy] = material_copy_name(origin, remaining)
                    replacements[replacement_key] = copy, "OBJECT"

            replacement, restored_link = replacements[replacement_key]
            slot = obj.material_slots[index]
            changed.append((slot, link, material))
            slot.link = "OBJECT"
            if restored_link == "DATA" and obj.data.materials[index] == replacement:
                slot.material = None
                slot.link = "DATA"
            else:
                slot.material = replacement
        record_material_groups(groups)
        clear_shape_key_action_channels(key)
        controller.shape_key_remove(key)
    except Exception:
        for slot, link, material in reversed(changed):
            slot.link = "OBJECT"
            slot.material = material if link == "OBJECT" else None
            slot.link = link
        for material in reversed(materials):
            bpy.data.materials.remove(material)
        for group in groups:
            bpy.data.node_groups.remove(group)
        raise

    del key_data[SHADE_TAG if shade else TAG]
    for mesh, attribute in attributes:
        mesh.attributes.remove(attribute)
        mesh.update()
    retire_materials(retired)
    for material, name in rename.items():
        material.name = name


class _RemoveExpression:
    bl_options = {"REGISTER", "UNDO"}
    shade_effect = False

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and any(
            obj.type in {"MESH", "ARMATURE", "EMPTY"} for obj in context.selected_objects
        )

    def execute(self, context):
        shade = self.shade_effect
        key_name = SHADE_NAME if shade else KEY_NAME
        characters = _character_meshes(context, context.selected_objects, include_face_parts=True)
        removed = []
        seen = set()
        for meshes in characters.values():
            for controller in meshes:
                if controller in seen:
                    continue
                seen.add(controller)
                key = _effect_control(controller, shade)
                if key is None:
                    continue
                try:
                    _remove_effect(meshes, controller, key, shade)
                except (BlushError, RuntimeError, ValueError) as exc:
                    self.report({"WARNING"}, f"{controller.name}：{exc}")
                else:
                    removed.append(controller.name)
        if not removed:
            self.report({"INFO"}, f"未去除任何插件插入的「{key_name}」")
            return {"CANCELLED"}
        context.view_layer.update()
        self.report({"INFO"}, f"已去除「{key_name}」：{'、'.join(removed)}")
        return {"FINISHED"}


class OBJECT_OT_rouge_remove_blush(_RemoveExpression, bpy.types.Operator):
    bl_idname = "object.rouge_remove_blush"
    bl_label = "去除脸红形态键"
    bl_description = "去除插件添加的脸红形态键、动画和材质效果"


class OBJECT_OT_rouge_remove_shade(_RemoveExpression, bpy.types.Operator):
    bl_idname = "object.rouge_remove_shade"
    bl_label = "去除脸黑形态键"
    bl_description = "去除插件添加的脸黑形态键、动画和材质效果"
    shade_effect = True


class _AutomaticExpression:
    bl_options = {"REGISTER", "UNDO"}
    shade_effect = False

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and any(
            obj.type in {"MESH", "ARMATURE", "EMPTY"} for obj in context.selected_objects
        )

    def execute(self, context):
        key_name = SHADE_NAME if self.shade_effect else KEY_NAME
        characters = _character_meshes(context, context.selected_objects, include_face_parts=self.shade_effect)
        if not characters:
            self.report({"WARNING"}, "没有找到所选角色的网格")
            return {"CANCELLED"}
        changed = []
        updated = []
        already_applied = 0
        for root, meshes in characters.items():
            had_control = any(_effect_control(mesh, self.shade_effect) is not None for mesh in meshes)
            try:
                controller, unsupported = _apply_character(context, meshes, shade=self.shade_effect)
            except (BlushError, RuntimeError, ValueError) as exc:
                self.report({"WARNING"}, f"{root.name}：{exc}")
                continue
            if controller is not None:
                (updated if had_control else changed).append(controller.name)
                if unsupported:
                    names = "、".join(sorted(set(unsupported)))
                    self.report({"WARNING"}, f"已跳过无法接入的材质：{names}")
            else:
                already_applied += 1
        if changed:
            self.report({"INFO"}, f"已添加「{key_name}」：{'、'.join(changed)}")
        if updated:
            self.report({"INFO"}, f"已更新「{key_name}」：{'、'.join(updated)}")
        if changed or updated:
            return {"FINISHED"}
        if already_applied:
            self.report({"INFO"}, f"所选角色已添加「{key_name}」")
            return {"FINISHED"}
        return {"CANCELLED"}


class OBJECT_OT_rouge_add_blush(_AutomaticExpression, bpy.types.Operator):
    bl_idname = "object.rouge_add_blush"
    bl_label = "添加或更新脸红形态键"
    bl_description = "添加脸红，或沿用已有投影修复脸红的材质连接"


class OBJECT_OT_rouge_add_shade(_AutomaticExpression, bpy.types.Operator):
    bl_idname = "object.rouge_add_shade"
    bl_label = "添加或更新脸黑形态键"
    bl_description = "添加上半脸阴影，或更新已有脸黑以覆盖眉毛和上眼缘"
    shade_effect = True


_BLUSH_LANDMARKS = ("左颊", "右颊", "鼻梁")
_SHADE_LANDMARKS = (*_BLUSH_LANDMARKS, "额头")


def _landmark_selection(context, obj):
    count = obj.data.total_vert_sel
    if not context.tool_settings.mesh_select_mode[0]:
        return count, (), "请切换到顶点选择模式"
    if len(context.objects_in_mode) != 1:
        return count, (), "请单独编辑一个脸部网格"
    if count > len(_SHADE_LANDMARKS):
        return count, (), "最多选择 4 个顶点，请取消多余选择"
    if count == 0:
        return count, (), None

    mesh = bmesh.from_edit_mesh(obj.data)
    history = [item for item in mesh.select_history
               if isinstance(item, bmesh.types.BMVert) and item.select and not item.hide]
    if len(history) != count:
        return count, (), "请清除选择后逐个点选，以记录顺序"
    mesh.verts.index_update()
    return count, tuple(vertex.index for vertex in history), None


def _selected_landmarks(context, obj, *, shade):
    count, indices, warning = _landmark_selection(context, obj)
    if warning:
        raise BlushError(warning)
    if shade and count != len(_SHADE_LANDMARKS):
        raise BlushError("脸黑需要 4 个顶点，请依次点选左颊、右颊、鼻梁和额头")
    if not shade and count != len(_BLUSH_LANDMARKS):
        raise BlushError("脸红需要 3 个顶点，请依次点选左颊、右颊和鼻梁")
    return indices


def _restore_edit_selection(obj, indices):
    bpy.ops.object.mode_set(mode="EDIT")
    edit_mesh = bmesh.from_edit_mesh(obj.data)
    edit_mesh.verts.ensure_lookup_table()
    edit_mesh.select_history.clear()
    for index in indices:
        vertex = edit_mesh.verts[index]
        vertex.select_set(True)
        edit_mesh.select_history.add(vertex)
    edit_mesh.select_flush_mode()
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)


class _ManualExpression:
    bl_options = {"REGISTER", "UNDO"}
    shade_effect = False

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH" and context.edit_object is not None

    def execute(self, context):
        obj = context.edit_object
        key_name = SHADE_NAME if self.shade_effect else KEY_NAME
        try:
            indices = _selected_landmarks(context, obj, shade=self.shade_effect)
        except BlushError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}

        warnings = []
        region = getattr(context.space_data, "region_3d", None)
        view_rotation = region.view_rotation.copy() if region is not None else None
        bpy.ops.object.mode_set(mode="OBJECT")
        try:
            characters = _character_meshes(context, [obj], include_face_parts=self.shade_effect)
            meshes = next((meshes for meshes in characters.values() if obj in meshes), [obj])
            control = _effect_control(obj, self.shade_effect) or next(
                (key for item in meshes if (key := _effect_control(item, self.shade_effect)) is not None),
                None,
            )
            clear_existing = None
            if self.shade_effect and control is not None:
                engine = context.scene.render.engine

                def clear_existing(material):
                    address = find_color_input(material, engine)
                    return address is not None and material_uses_control(material, address, control, shade=True)

            targets = find_custom_face_targets(
                obj, indices, shade=self.shade_effect, objects=meshes,
                clear_existing=clear_existing, warn=warnings.append, view_rotation=view_rotation,
            )
            if not targets:
                raise BlushError("选点没有覆盖可用的脸部材质")
            updated = control is not None
            _controller, unsupported = _apply_character(
                context, meshes, manual_targets=targets, shade=self.shade_effect
            )
        except (BlushError, RuntimeError, ValueError) as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        finally:
            _restore_edit_selection(obj, indices)

        if unsupported:
            names = "、".join(sorted(set(unsupported)))
            self.report({"WARNING"}, f"已跳过无法接入的材质：{names}")
        self.report({"INFO"}, f"已更新自定义{key_name}位置" if updated else f"已添加自定义{key_name}")
        for warning in warnings:
            self.report({"WARNING"}, warning)
        return {"FINISHED"}


class MESH_OT_rouge_custom_blush(_ManualExpression, bpy.types.Operator):
    bl_idname = "mesh.rouge_custom_blush"
    bl_label = "按选中顶点添加脸红"
    bl_description = "按点选顺序将三个顶点依次用作左颊、右颊和鼻梁的位置"


class MESH_OT_rouge_custom_shade(_ManualExpression, bpy.types.Operator):
    bl_idname = "mesh.rouge_custom_shade"
    bl_label = "按选中顶点添加脸黑"
    bl_description = "依次点选左颊、右颊、鼻梁和额头，阴影从鼻梁朝额头方向延伸"
    shade_effect = True


class VIEW3D_PT_rouge_blush(bpy.types.Panel):
    bl_label = "表情形态键插入"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "表情形态键插入"

    def draw(self, context):
        layout = self.layout
        if context.mode == "EDIT_MESH":
            count, indices, warning = _landmark_selection(context, context.edit_object)
            layout.label(text=f"已选 {count} 个顶点 · 脸红 3 点 / 脸黑 4 点")
            roles = layout.column(align=True)
            for index, part in enumerate(_SHADE_LANDMARKS):
                if part == "额头":
                    part = "额头（脸黑方向）"
                if index < len(indices):
                    roles.label(text=f"{part}  顶点 {indices[index]}", icon="CHECKMARK")
                else:
                    state = "待选" if warning is None else "未分配"
                    icon = "RADIOBUT_ON" if warning is None and index == len(indices) else "RADIOBUT_OFF"
                    roles.label(text=f"{part}  {state}", icon=icon)
            if warning:
                status = layout.row()
                status.alert = True
                status.label(text=warning, icon="ERROR")
            actions = layout.column(align=True)
            blush = actions.row()
            blush.enabled = warning is None and len(indices) == len(_BLUSH_LANDMARKS)
            blush.operator(MESH_OT_rouge_custom_blush.bl_idname)
            shade = actions.row()
            shade.enabled = warning is None and len(indices) == len(_SHADE_LANDMARKS)
            shade.operator(MESH_OT_rouge_custom_shade.bl_idname)
            return
        actions = layout.column(align=True)
        actions.operator(OBJECT_OT_rouge_add_blush.bl_idname)
        actions.operator(OBJECT_OT_rouge_add_shade.bl_idname)
        if context.mode == "OBJECT":
            layout.label(text="进入编辑模式以自定义脸红或脸黑")
        active = context.active_object
        if active is None or active.type not in {"MESH", "ARMATURE", "EMPTY"}:
            return
        removable = set()
        for meshes in _character_meshes(context, [active], include_face_parts=True).values():
            for obj in meshes:
                for shade in (False, True):
                    key = _effect_control(obj, shade)
                    if key is None:
                        continue
                    removable.add(shade)
                    row = layout.row(align=True)
                    row.prop(key, "value", text=key.name, slider=True)
                    row.prop(key, "mute", text="", icon="HIDE_ON" if key.mute else "HIDE_OFF")
        if removable:
            removal = layout.column(align=True)
            if False in removable:
                removal.operator(OBJECT_OT_rouge_remove_blush.bl_idname)
            if True in removable:
                removal.operator(OBJECT_OT_rouge_remove_shade.bl_idname)


_CLASSES = (
    OBJECT_OT_rouge_add_blush, OBJECT_OT_rouge_add_shade,
    OBJECT_OT_rouge_remove_blush, OBJECT_OT_rouge_remove_shade,
    MESH_OT_rouge_custom_blush, MESH_OT_rouge_custom_shade,
    VIEW3D_PT_rouge_blush,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
