"""Tests for version range matching and its package/repo/registry users."""

from __future__ import annotations

import pytest

from docpull.versions import VersionConstraintError, best_match, is_constraint, matches

VERSIONS = ["1.0.0", "1.4.2", "1.5.0", "2.0.0-rc.1", "2.0.0", "2.3.1", "3.0.0", "v2.9.0", "junk"]


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("^2", "v2.9.0"),
        ("~1.4", "1.4.2"),
        (">=1.4,<2", "1.5.0"),
        (">= 2.0, < 2.4", "2.3.1"),
        (">=2 <2.5", "2.3.1"),
        ("2.x", "v2.9.0"),
        ("2", "v2.9.0"),
        ("1.4 || ^3", "3.0.0"),
        ("*", "3.0.0"),
        ("latest", "3.0.0"),
        ("~=2.3", "v2.9.0"),
        ("=1.5.0", "1.5.0"),
        ("2.0.0-rc.1", "2.0.0-rc.1"),
        ("^4", None),
    ],
)
def test_best_match(constraint: str, expected: str | None) -> None:
    assert best_match(constraint, VERSIONS) == expected


def test_prereleases_only_match_when_named() -> None:
    assert not matches("^2", "2.0.0-rc.1")
    assert matches(">=2.0.0-rc", "2.0.0-rc.1")
    assert best_match("^0.2", ["0.2.1", "0.3.0"]) == "0.2.1"
    assert best_match("^0.0.3", ["0.0.3", "0.0.4"]) == "0.0.3"
    # A wildcard ``x`` is not a pre-release tag.
    assert not matches("2.x", "2.1.0-rc.1")
    assert best_match("2.x", ["2.0.0", "2.1.0-rc.1"]) == "2.0.0"


def test_post_releases_are_final_releases() -> None:
    assert matches(">=1.0", "1.2.3.post1")
    assert best_match("~=1.2", ["1.2.0", "1.2.3.post1"]) == "1.2.3.post1"


def test_is_constraint_and_errors() -> None:
    assert is_constraint("^2") and is_constraint(">=1,<2") and is_constraint("2.x")
    assert not is_constraint("main") and not is_constraint("v1.2.3")
    with pytest.raises(VersionConstraintError):
        best_match("^banana", VERSIONS)


def test_package_source_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.context_packs import package

    assert package._parse_package_source("npm:@types/node@^20") == ("npm", "@types/node", "^20")
    assert package._parse_package_source("pypi:requests") == ("pypi", "requests", None)
    payload = {
        "name": "left-pad",
        "dist-tags": {"latest": "2.1.0"},
        "versions": {"1.2.0": {"description": "one"}, "1.3.0": {"description": "one-three"}, "2.1.0": {}},
    }
    monkeypatch.setattr(package, "_read_json", lambda *_a, **_k: payload)
    _items, metadata = package._npm_items("left-pad", max_items=5, constraint="^1")
    assert metadata["latest_version"] == "1.3.0"
    assert metadata["version_constraint"] == "^1"
    _items, metadata = package._npm_items("left-pad", max_items=5)
    assert metadata["latest_version"] == "2.1.0" and "version_constraint" not in metadata
    from docpull.context_packs.common import ContextPackError

    with pytest.raises(ContextPackError, match="No published version"):
        package._npm_items("left-pad", max_items=5, constraint="^9")


def test_repo_tag_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.context_packs import repo

    refs = {
        "refs": {"refs/tags/v1.9.0": "a" * 40, "refs/tags/v2.4.0": "b" * 40, "refs/tags/v2.4.0^{}": "c" * 40}
    }
    monkeypatch.setattr(repo, "_read_git_upload_pack_refs", lambda _url: refs)
    assert repo._resolve_tag_constraint("o", "r", "^2") == "v2.4.0"
    seen: dict[str, object] = {}

    def fake_items(owner, name, ref, *, max_items):  # type: ignore[no-untyped-def]
        seen["ref"] = ref
        return [], {"resolved_ref": ref}

    monkeypatch.setattr(repo, "_repo_items_with_fallback", fake_items)
    _items, metadata = repo.repo_items_from_github("o/r@^1", max_items=3)
    assert seen["ref"] == "v1.9.0" and metadata["version_constraint"] == "^1"
    repo.repo_items_from_github("o/r@2.x", max_items=3)  # branch names stay refs
    assert seen["ref"] == "2.x"
