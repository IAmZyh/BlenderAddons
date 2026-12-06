"""Compare the selected parts of an armature against an MMR reference rig."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass


MIN_BONES = 8
MIN_LINKS = 3
MIN_NAME_COVERAGE = 0.70
MIN_PARENT_COVERAGE = 0.70
MIN_PARENT_SIGNATURES = 3


@dataclass(frozen=True)
class Coverage:
    matched_bones: int
    total_bones: int
    matched_links: int
    comparable_links: int
    total_links: int


@dataclass(frozen=True)
class CollectionMatch(Coverage):
    name: str


@dataclass(frozen=True)
class MatchResult(Coverage):
    status: str
    reason: str
    collections: tuple[CollectionMatch, ...]


def _match_names(reference_names, candidate_bones):
    # Prefer exact matches. Only use case-insensitive matching when the name is unique.
    by_folded_name = {}
    for name in candidate_bones:
        by_folded_name.setdefault(name.casefold(), []).append(name)

    matches = {}
    for name in reference_names:
        if name in candidate_bones:
            matches[name] = name
        else:
            alternatives = by_folded_name.get(name.casefold(), ())
            if len(alternatives) == 1:
                matches[name] = alternatives[0]
    return matches


def _summarize(names, expected_links, matched_names, compared_links):
    comparable = names & compared_links.keys()
    return {
        "matched_bones": len(names & matched_names.keys()),
        "total_bones": len(names),
        "matched_links": sum(compared_links[name] for name in comparable),
        "comparable_links": len(comparable),
        "total_links": len(names & expected_links.keys()),
    }


def _has_redirect(names, expected_links, compared_links):
    redirect = "torso_root"
    if redirect not in names:
        return False
    if redirect in expected_links and not compared_links.get(redirect, False):
        return False
    child_links = [
        compared_links[name]
        for name, parent in expected_links.items()
        if parent == redirect and name in compared_links
    ]
    return not child_links or any(child_links)


def _classify(coverage, redirect_selected, parent_signatures, matched_names, expected_links, compared_links):
    if coverage["total_bones"] == 0:
        return "insufficient", "no_selection"
    if coverage["total_bones"] < MIN_BONES or coverage["total_links"] < MIN_LINKS:
        return "insufficient", "too_little_structure"
    if coverage["matched_bones"] / coverage["total_bones"] < MIN_NAME_COVERAGE:
        return "mismatch", "name_coverage"
    if coverage["comparable_links"] < MIN_LINKS:
        return "insufficient", "too_little_structure"
    if coverage["matched_links"] / coverage["comparable_links"] < MIN_PARENT_COVERAGE:
        return "mismatch", "parent_coverage"

    if not redirect_selected and not parent_signatures:
        return "insufficient", "signature_excluded"
    matched_signatures = sum(
        name in matched_names and (name not in expected_links or compared_links.get(name, False))
        for name in parent_signatures
    )
    if redirect_selected and _has_redirect(matched_names, expected_links, compared_links):
        return "match", "matched"
    if matched_signatures >= MIN_PARENT_SIGNATURES:
        return "match", "matched"
    return "mismatch", "missing_signature"


def check_rig(
    reference_bones: Mapping[str, str | None],
    reference_collections: Mapping[str, Sequence[str]],
    candidate_bones: Mapping[str, str | None],
    included_collections: Iterable[str],
) -> MatchResult:
    """Check bone names and direct parents without requiring Blender or an addon."""
    included = set(included_collections)
    selected = {
        name: set(bones) & reference_bones.keys()
        for name, bones in reference_collections.items()
        if name in included
    }
    selected_bones = set().union(*selected.values())
    excluded_bones = set().union(*reference_collections.values()) - selected_bones
    # Relationships to bones belonging exclusively to ignored collections stay out of scope.
    expected_links = {
        name: reference_bones[name]
        for name in selected_bones
        if reference_bones[name] is not None and reference_bones[name] not in excluded_bones
    }
    lookup_names = selected_bones | set(expected_links.values())
    matched_names = _match_names(lookup_names, candidate_bones)
    compared_links = {
        child: candidate_bones[matched_names[child]] == matched_names[parent]
        for child, parent in expected_links.items()
        if child in matched_names and parent in matched_names
    }
    coverage = _summarize(selected_bones, expected_links, matched_names, compared_links)
    collections = tuple(
        CollectionMatch(name=name, **_summarize(bones, expected_links, matched_names, compared_links))
        for name, bones in selected.items()
    )

    # Plain Rigify can share most of the template's bone names and hierarchy.
    # Require a marker added by MikuMikuRig after Rigify generates the base rig.
    parent_signatures = {
        name for name in selected.get("_parent", ()) if name.startswith("ORG-") and name.endswith("_parent")
    }
    status, reason = _classify(
        coverage, "torso_root" in selected.get("Torso (Redirect)", ()),
        parent_signatures, matched_names, expected_links, compared_links,
    )
    return MatchResult(status=status, reason=reason, collections=collections, **coverage)
