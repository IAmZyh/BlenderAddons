"""Blender add-on for translating the names of MMD facial shape keys."""

import json
import sys
from importlib import invalidate_caches
from uuid import uuid4

import bpy


def _clear_cached_submodules():
    # Blender's legacy installer reloads the package entry point, but can
    # leave its previous submodules cached even after a failed import.
    prefix = __name__ + "."
    for module_name in tuple(sys.modules):
        if module_name.startswith(prefix):
            cached = sys.modules.pop(module_name)
            attribute = module_name[len(prefix):]
            if globals().get(attribute) is cached:
                globals().pop(attribute, None)
    invalidate_caches()


_clear_cached_submodules()

from .animation import isolate_shared_actions
from .custom_terms import CLASSES as CUSTOM_CLASSES, read_terms
from .dictionary import LANGUAGES, custom_index, normalized_name, translated_name


bl_info = {
    "name": "MMD表情形态键一键自动翻译器",
    "author": "HYZ",
    "version": (1, 1, 1),
    "blender": (4, 0, 0),
    "location": "3D 视图 > 侧栏 > MMD表情",
    "description": "在中文、日语、韩语和英语之间翻译 MMD 表情形态键名称",
    "category": "Animation",
}

BACKUP_PROPERTY = "_mmd_shape_key_translator_original_names_v1"
LANGUAGE_PROPERTY = "mmd_shape_key_translation_language"


def model_shape_keys(context):
    """Use the active mesh, or the meshes belonging to the active rig/root."""
    active = context.active_object
    if active is None or context.mode not in {"OBJECT", "POSE"}:
        return {}

    if active.type == "MESH":
        meshes = (active,)
    elif active.type in {"ARMATURE", "EMPTY"}:
        meshes = [obj for obj in active.children_recursive if obj.type == "MESH"]
        if active.type == "ARMATURE":
            meshes.extend(
                obj for obj in context.view_layer.objects
                if obj.type == "MESH" and obj.find_armature() == active
            )
    else:
        return {}

    return {
        obj.data.shape_keys: obj.name
        for obj in meshes
        if obj.data.shape_keys is not None and len(obj.data.shape_keys.key_blocks) > 1
    }


def read_backup(shape_keys):
    backup = json.loads(shape_keys.get(BACKUP_PROPERTY, "{}"))
    if not isinstance(backup, dict) or any(
        not current or not isinstance(original, str) or not original
        for current, original in backup.items()
    ) or len(set(backup.values())) != len(backup):
        raise ValueError("原名记录格式无效")
    return backup


def unique_name(preferred, occupied):
    candidate = preferred
    number = 1
    while candidate in occupied:
        suffix = f".{number:03d}"
        prefix = preferred.encode("utf-8")[:63 - len(suffix)].decode("utf-8", "ignore")
        candidate = prefix + suffix
        number += 1
    occupied.add(candidate)
    return candidate


def translation_plan(shape_keys, backup, language, custom):
    originals = set(backup.values())
    existing = {block.name for block in shape_keys.key_blocks}
    occupied = existing | set(backup)
    candidates = {}
    matched = 0
    for block in shape_keys.key_blocks:
        current = block.name
        if block == shape_keys.reference_key:
            continue
        # If an original name was reused after translation, reserve it for restore.
        if current in originals and current not in backup:
            continue
        source = backup.get(current, current)
        if (custom and source != current and normalized_name(source) not in custom
                and normalized_name(current) in custom):
            source = current
        preferred = translated_name(source, language, custom)
        if preferred is None:
            continue
        matched += 1
        if current != preferred:
            candidates[current] = preferred
            occupied.remove(current)

    final = {current: unique_name(preferred, occupied)
             for current, preferred in candidates.items()}
    changes = {current: name for current, name in final.items() if current != name}
    new_backup = {current: original for current, original in backup.items()
                  if current not in changes}
    for current, name in changes.items():
        original = backup.get(current, current)
        if name != original:
            new_backup[name] = original
    return changes, new_backup, matched


def restoration_plan(shape_keys, backup):
    existing = {block.name for block in shape_keys.key_blocks}
    available = existing - {shape_keys.reference_key.name}
    changes = {current: original for current, original in backup.items()
               if current in available}
    occupied = existing - changes.keys()
    while blocked := {current for current, original in changes.items()
                      if original in occupied}:
        for current in blocked:
            del changes[current]
        occupied.update(blocked)
    remaining = {current: original for current, original in backup.items()
                 if current not in changes}
    return changes, remaining


def rename_blocks(entries):
    """Move only names that another key in the batch needs out of its way."""
    destinations = {name for _, name in entries}
    temporary_prefix = "_mmd_translator_" + uuid4().hex
    for index, (block, name) in enumerate(entries):
        if block.name != name and block.name in destinations:
            block.name = f"{temporary_prefix}_{index}"
    for block, name in entries:
        if block.name != name:
            # The RNA setter also updates Blender animation paths.
            block.name = name
            if block.name != name:
                raise RuntimeError(f"无法分配形态键名称 {name!r}")


def apply_plan(shape_keys, changes, backup):
    if not changes:
        return
    entries = [(shape_keys.key_blocks[current], current, name)
               for current, name in changes.items()]
    rollback_actions = isolate_shared_actions(shape_keys)
    try:
        rename_blocks([(block, name) for block, _, name in entries])
        if backup:
            shape_keys[BACKUP_PROPERTY] = json.dumps(backup, ensure_ascii=False)
        elif BACKUP_PROPERTY in shape_keys:
            del shape_keys[BACKUP_PROPERTY]
    except (RuntimeError, TypeError, ValueError):
        try:
            rename_blocks([(block, current) for block, current, _ in entries])
        finally:
            rollback_actions()
        raise


def translate_or_restore(context, report, *, restore):
    language = getattr(context.scene, LANGUAGE_PROPERTY)
    changed = 0
    matched = 0
    pending = 0
    skipped = []
    custom = {}
    if not restore:
        try:
            custom = custom_index(read_terms().values())
        except (ValueError, OSError) as error:
            skipped.append(f"自定义词库无法载入，已使用内置词库。{error}")
    for shape_keys, object_name in model_shape_keys(context).items():
        if shape_keys.library is not None or shape_keys.override_library is not None:
            skipped.append(f"{object_name} 的形态键为链接数据")
            continue
        try:
            backup = read_backup(shape_keys)
            if restore:
                changes, remaining = restoration_plan(shape_keys, backup)
                pending += len(remaining)
            else:
                changes, remaining, found = translation_plan(shape_keys, backup, language, custom)
                matched += found
            apply_plan(shape_keys, changes, remaining)
            changed += len(changes) if not restore else sum(
                current != original for current, original in changes.items()
            )
        except (KeyError, RuntimeError, TypeError, ValueError) as error:
            skipped.append(f"{object_name}：{error}")

    if pending:
        skipped.append(f"有 {pending} 个原名待恢复，记录中的形态键缺失或原名被占用")
    if skipped:
        result = f"已{'恢复' if restore else '翻译'} {changed} 个形态键。"
        report({"WARNING"}, result + "；".join(skipped))
    elif restore:
        report({"INFO"}, f"已恢复 {changed} 个形态键" if changed else "所选模型没有待恢复的原名")
    elif matched:
        report({"INFO"}, f"已翻译 {changed} 个形态键，共匹配 {matched} 个")
    else:
        report({"INFO"}, "所选模型没有可翻译为目标语言的形态键")
    return {"FINISHED"} if changed else {"CANCELLED"}


class MMD_SHAPEKEY_OT_translate(bpy.types.Operator):
    bl_idname = "mmd_shape_key_translator.translate"
    bl_label = "一键翻译形态键"
    bl_description = "按目标语言翻译所选模型中与 MMD 表情词库匹配的形态键名称"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return bool(model_shape_keys(context))

    def execute(self, context):
        return translate_or_restore(context, self.report, restore=False)


class MMD_SHAPEKEY_OT_restore(bpy.types.Operator):
    bl_idname = "mmd_shape_key_translator.restore"
    bl_label = "恢复"
    bl_description = "恢复所选模型的形态键在首次翻译前的名称"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return any(BACKUP_PROPERTY in shape_keys for shape_keys in model_shape_keys(context))

    def execute(self, context):
        return translate_or_restore(context, self.report, restore=True)


class MMD_SHAPEKEY_PT_translator(bpy.types.Panel):
    bl_label = "MMD 表情形态键翻译"
    bl_idname = "MMD_SHAPEKEY_PT_translator"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMD表情"

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, LANGUAGE_PROPERTY)
        layout.operator(MMD_SHAPEKEY_OT_translate.bl_idname)
        layout.operator(MMD_SHAPEKEY_OT_restore.bl_idname)
        if not model_shape_keys(context):
            layout.label(text="请选择带形态键的网格或模型骨架")


CLASSES = (MMD_SHAPEKEY_OT_translate, MMD_SHAPEKEY_OT_restore, MMD_SHAPEKEY_PT_translator) + CUSTOM_CLASSES


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    setattr(bpy.types.Scene, LANGUAGE_PROPERTY, bpy.props.EnumProperty(
        name="目标语言",
        items=LANGUAGES,
        default="ZH",
    ))


def unregister():
    delattr(bpy.types.Scene, LANGUAGE_PROPERTY)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
