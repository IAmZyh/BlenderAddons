# MikuMikuRig "Mapping Presets" preset for VMC_TEST_DUMMY -> Rigify limb IK.
import bpy

MAPPINGS = [
    ("Hips", "torso"),
    ("Spine", "spine_fk.001"),
    ("Chest", "spine_fk.003"),
    ("Neck", "neck"),
    ("Head", "head"),
]

for side, suffix in (("Left", "L"), ("Right", "R")):
    for source_name, control in (
        ("Eye", "eye"), ("Shoulder", "shoulder"),
        ("UpperArm", "upper_arm_ik"), ("Hand", "hand_ik"),
        ("UpperLeg", "thigh_ik"),
        ("Foot", "foot_ik"), ("ToeBase", "toe"),
    ):
        MAPPINGS.append((side + source_name, f"{control}.{suffix}"))

    for source_name, control, first_segment in (
        ("Thumb", "thumb", 0), ("IndexFinger", "f_index", 1),
        ("MiddleFinger", "f_middle", 1), ("RingFinger", "f_ring", 1),
        ("LittleFinger", "f_pinky", 1),
    ):
        for segment in range(3):
            MAPPINGS.append((
                f"{source_name}{first_segment + segment}_{suffix}",
                f"{control}.{segment + 1:02d}.{suffix}",
            ))


def load_mapping():
    rig = bpy.context.scene.mmr_kumopult_bac_owner
    if rig is None or rig.type != 'ARMATURE':
        raise RuntimeError("请选择 RIG-VMC_TEST_DUMMY 作为映射骨架")
    state = rig.data.mmr_kumopult_bac
    source = state.target
    if source is None or source.type != 'ARMATURE' or source == rig:
        raise RuntimeError("请选择带原始动作的独立骨架作为约束目标")

    # A source already driven by this rig would create a dependency cycle.
    if any(getattr(constraint, 'target', None) == rig
           for bone in source.pose.bones for constraint in bone.constraints):
        raise RuntimeError("约束目标已受控制器驱动，请选择生成控制器前保存的动作源副本")

    missing = [f"{source_name} → {control}" for source_name, control in MAPPINGS
               if source_name not in source.data.bones or control not in rig.data.bones]
    if missing:
        raise RuntimeError("映射骨骼不存在: " + ", ".join(missing))

    auto_offset = state.calc_offset
    state.calc_offset = False
    try:
        for item in state.mappings:
            item.clear()
        state.mappings.clear()
        state.selected_count = 0

        for source_name, control in MAPPINGS:
            item = state.mappings.add()
            item.selected_owner = control
            item.target = source_name
            item.has_loccopy = control.startswith(("hand_ik.", "foot_ik."))

            source_rest = source.matrix_world @ source.data.bones[source_name].matrix_local
            control_rest = rig.matrix_world @ rig.data.bones[control].matrix_local
            offset = source_rest.to_quaternion().rotation_difference(control_rest.to_quaternion()).to_euler()
            if any(abs(angle) > 1e-5 for angle in offset):
                item.offset = offset
                item.has_rotoffs = True

        state.active_mapping = 0
    finally:
        state.calc_offset = auto_offset


load_mapping()

