"""Edit the personal dictionary stored in Blender's user configuration."""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import bpy

from .dictionary import custom_index, normalized_name


FIELDS = ("zh", "ja", "ko", "en")


def config_file():
    directory = bpy.utils.user_resource("CONFIG")
    if not directory:
        raise OSError("找不到 Blender 用户配置文件夹")
    return Path(directory) / "mmd_shape_key_translator" / "custom_terms.json"


def validated_labels(values):
    labels = tuple(value.strip() for value in values)
    if sum(bool(normalized_name(label)) for label in labels) < 2:
        raise ValueError("请至少填写两种语言")
    for label in labels:
        if label and (not label.isprintable() or len(label.encode("utf-8")) > 63):
            raise ValueError("名称须为可显示文本，且不超过 63 个 UTF-8 字节")
    return labels


def read_terms():
    try:
        with config_file().open(encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("无法读取自定义词库，文件格式无效") from error
    if not isinstance(data, dict) or any(
        not isinstance(labels, list) or len(labels) != 4
        or not all(isinstance(label, str) for label in labels)
        for labels in data.values()
    ):
        raise ValueError("自定义词库文件格式无效")
    return {term_id: validated_labels(labels) for term_id, labels in data.items()}


@contextmanager
def edit_terms():
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A shared lock keeps edits from separate Blender processes from colliding.
    with path.with_suffix(".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise OSError("自定义词库正在被另一个 Blender 实例编辑，请重试") from error
        terms = read_terms()
        yield terms
        save_terms(path, terms)


def save_terms(path, terms):
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".custom_terms-", delete=False, mode="w", encoding="utf-8",
        ) as file:
            temporary = Path(file.name)
            json.dump(terms, file, ensure_ascii=False, indent=2)
            file.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MMD_SHAPEKEY_OT_edit_custom_term(bpy.types.Operator):
    bl_idname = "mmd_shape_key_translator.edit_custom_term"
    bl_label = "编辑词条"
    bl_description = "填写两种或以上语言，保存到自定义词库"

    term_id: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    original: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    zh: bpy.props.StringProperty(name="中文", options={"SKIP_SAVE"})
    ja: bpy.props.StringProperty(name="日语", options={"SKIP_SAVE"})
    ko: bpy.props.StringProperty(name="韩语", options={"SKIP_SAVE"})
    en: bpy.props.StringProperty(name="英语", options={"SKIP_SAVE"})

    def invoke(self, context, event):
        del event
        try:
            if self.term_id:
                labels = read_terms()[self.term_id]
                self.original = json.dumps(labels, ensure_ascii=False)
            else:
                labels = ("", "", "", "")
            for field, label in zip(FIELDS, labels):
                setattr(self, field, label)
        except KeyError:
            self.report({"WARNING"}, "该词条已不存在")
            return {"CANCELLED"}
        except (ValueError, OSError) as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.label(text="至少填写两种语言，其他语言可以留空。")
        for field in FIELDS:
            layout.prop(self, field)

    def execute(self, context):
        try:
            labels = validated_labels(getattr(self, field) for field in FIELDS)
            with edit_terms() as terms:
                if self.term_id:
                    previous = terms.get(self.term_id)
                    if previous is None or (
                        self.original and json.dumps(previous, ensure_ascii=False) != self.original
                    ):
                        raise ValueError("词条已变更，请重新打开编辑")
                terms[self.term_id or uuid4().hex] = labels
                custom_index(terms.values())
        except (ValueError, OSError) as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        self.report({"INFO"}, "已保存自定义词条")
        return {"FINISHED"}


class MMD_SHAPEKEY_OT_remove_custom_term(bpy.types.Operator):
    bl_idname = "mmd_shape_key_translator.remove_custom_term"
    bl_label = "删除词条"
    bl_description = "从自定义词库删除此词条"

    term_id: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        try:
            with edit_terms() as terms:
                if self.term_id not in terms:
                    raise ValueError("该词条已不存在")
                del terms[self.term_id]
        except (ValueError, OSError) as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class MMD_SHAPEKEY_PT_custom_terms(bpy.types.Panel):
    bl_label = "自定义词库"
    bl_idname = "MMD_SHAPEKEY_PT_custom_terms"
    bl_parent_id = "MMD_SHAPEKEY_PT_translator"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MMD表情"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.operator_context = "INVOKE_DEFAULT"
        layout.operator(MMD_SHAPEKEY_OT_edit_custom_term.bl_idname, text="新增词条", icon="ADD")
        try:
            terms = read_terms()
        except (ValueError, OSError):
            layout.label(text="无法读取自定义词库", icon="ERROR")
            return
        for term_id, labels in terms.items():
            row = layout.row(align=True)
            row.label(text=" / ".join(label for label in labels if label))
            row.operator(MMD_SHAPEKEY_OT_edit_custom_term.bl_idname,
                         text="", icon="GREASEPENCIL").term_id = term_id
            row.operator(MMD_SHAPEKEY_OT_remove_custom_term.bl_idname,
                         text="", icon="X").term_id = term_id


CLASSES = (
    MMD_SHAPEKEY_OT_edit_custom_term,
    MMD_SHAPEKEY_OT_remove_custom_term,
    MMD_SHAPEKEY_PT_custom_terms,
)
