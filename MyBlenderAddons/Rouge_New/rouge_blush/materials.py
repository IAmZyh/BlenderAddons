import re

import bpy

from .shader import KEY_NAME, SHADE_NAME, SHADE_TAG, TAG, _is_effect_node, removable_effects


_COPY_TAG = "rouge_material_copy"
_GROUP_COPY_TAG = "rouge_material_group_copy"
_ORIGINAL = "rouge_material_origin"
_ORIGINAL_LINK = "rouge_material_origin_link"
_BASE_NAME = "rouge_material_base_name"
_EFFECT_NAMES = {TAG: KEY_NAME, SHADE_TAG: SHADE_NAME}
_LEGACY_SUFFIX = re.compile(rf"(?: · (?:{KEY_NAME}|{SHADE_NAME})(?:\.\d{{3,}})?)+$")


def _group_nodes(tree):
    pending = [tree] if tree else []
    visited = set()
    while pending:
        tree = pending.pop()
        if tree in visited:
            continue
        visited.add(tree)
        for node in tree.nodes:
            if node.type == "GROUP" and node.node_tree is not None:
                pending.append(node.node_tree)
                yield node


def material_effect_tags(material):
    return {
        tag for node in _group_nodes(material.node_tree) if _is_effect_node(node)
        for tag in _EFFECT_NAMES if node.get(tag) == 1
    }


def _legacy_base_name(material):
    suffix = _LEGACY_SUFFIX.search(material.name)
    return material.name[:suffix.start()] if suffix and suffix.start() else None


def material_origin(obj, index, material):
    """Return the origin material, original slot link and unsuffixed name."""
    slot_link = obj.material_slots[index].link
    if material.get(_COPY_TAG) == 1:
        original = material.get(_ORIGINAL)
        name = original.name if original is not None else material.get(_BASE_NAME, material.name)
        return original, material.get(_ORIGINAL_LINK, slot_link), name

    name = _legacy_base_name(material)
    if name is None or not material_effect_tags(material):
        return material, slot_link, material.name
    data_material = obj.data.materials[index]
    if data_material is not None and data_material.name == name:
        return data_material, "DATA", name
    return bpy.data.materials.get(name), slot_link, name


def record_material_copy(material, origin):
    original, slot_link, base_name = origin
    material[_COPY_TAG] = 1
    material[_ORIGINAL_LINK] = slot_link
    material[_BASE_NAME] = base_name
    if original is not None:
        material[_ORIGINAL] = original
    elif _ORIGINAL in material:
        del material[_ORIGINAL]
    if material.asset_data is not None:
        material.asset_clear()
    material.use_fake_user = False


def release_material_copy(material):
    """Keep the restored shader as a regular material when its source is gone."""
    for prop in (_COPY_TAG, _ORIGINAL, _ORIGINAL_LINK, _BASE_NAME):
        if prop in material:
            del material[prop]


def record_material_groups(groups):
    for tree in groups:
        tree[_GROUP_COPY_TAG] = 1
        if tree.asset_data is not None:
            tree.asset_clear()
        tree.use_fake_user = False


def material_copy_name(origin, remaining_tags):
    return " · ".join((origin[2], *(name for tag, name in _EFFECT_NAMES.items() if tag in remaining_tags)))


def _unused(datablock):
    return datablock.users == 0 and datablock.library is None and datablock.asset_data is None


def legacy_material_orphans(key, shade=False):
    """Find unused suffix copies retaining the exact legacy driver binding."""
    return tuple(
        material for material in bpy.data.materials
        if _unused(material) and material.get(_COPY_TAG) != 1 and _legacy_base_name(material) is not None
        and removable_effects(material, key, shade=shade)
    )


def retire_materials(candidates):
    """Remove unused generated candidates and any of their unused marked groups."""
    groups = set()
    for material in set(candidates):
        if material is None or not _unused(material):
            continue
        if material.get(_COPY_TAG) != 1 and not (_legacy_base_name(material) and material_effect_tags(material)):
            continue
        groups.update(node.node_tree for node in _group_nodes(material.node_tree)
                      if node.node_tree.get(_GROUP_COPY_TAG) == 1)
        bpy.data.materials.remove(material, do_unlink=False)

    while groups:
        unused_groups = {tree for tree in groups if _unused(tree)}
        if not unused_groups:
            break
        groups.difference_update(unused_groups)
        for tree in unused_groups:
            bpy.data.node_groups.remove(tree, do_unlink=False)
