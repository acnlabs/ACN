"""Directory image COPY sources must exist inside the build context."""

from __future__ import annotations

from pathlib import Path

CONTEXT = Path(__file__).resolve().parents[1]
REPO = Path(__file__).resolve().parents[2]


def _copy_sources(dockerfile: Path) -> list[str]:
    sources: list[str] = []
    for raw in dockerfile.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("COPY ") or line.startswith("COPY --from="):
            continue
        parts = line.split()
        sources.extend(parts[1:-1])
    return sources


def test_directory_dockerfiles_copy_skill_from_build_context() -> None:
    for name in ("Dockerfile", "Dockerfile.cn"):
        dockerfile = CONTEXT / name
        sources = _copy_sources(dockerfile)
        assert "skills/acn/SKILL.md" in sources
        for source in sources:
            assert (CONTEXT / source).exists(), f"{name} COPY {source} missing"

    vendored = CONTEXT / "skills" / "acn" / "SKILL.md"
    canonical = REPO / "skills" / "acn" / "SKILL.md"
    assert vendored.is_file()
    assert vendored.read_text(encoding="utf-8") == canonical.read_text(encoding="utf-8")
