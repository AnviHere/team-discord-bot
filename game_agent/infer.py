from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import fnmatch
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional

ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
)

SKIP_DIRS: frozenset[str] = frozenset({".git", "node_modules", "__pycache__"})

_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


class PathSafetyError(ValueError):
    """Raised when a filename or inferred target path fails path-safety validation."""


@dataclass(frozen=True)
class InferResult:
    target_path: Path
    confidence: float
    method: str
    matched_rule: Optional[str] = None


def _cfg_get(config: Any, key: str, default: Any = None) -> Any:
    if isinstance(config, Mapping):
        return config.get(key, default)
    return getattr(config, key, default)


def _has_traversal_segment(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/")
    return any(part == ".." for part in normalized.split("/"))


def _is_backup_name(name: str) -> bool:
    return fnmatch.fnmatch(name.lower(), "*.bak*")


def _tokenize(text: str) -> list[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split(text.lower()) if tok]


def sanitize_filename(filename: str) -> str:
    """Validate and sanitize a submission filename, rejecting traversal and non-images."""
    if not filename or not isinstance(filename, str):
        raise PathSafetyError("Filename must be a non-empty string.")
    if "\x00" in filename:
        raise PathSafetyError("Filename contains a null byte.")
    if (
        "/" in filename
        or "\\" in filename
        or _has_traversal_segment(filename)
        or (len(filename) >= 2 and filename[1] == ":")
    ):
        raise PathSafetyError(f"Filename must not contain path separators or '..': {filename!r}")

    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise PathSafetyError(
            f"Unsupported image extension '{ext}' in filename {filename!r}."
        )

    raw_stem = Path(filename).stem
    safe_stem = _UNSAFE_FILENAME_CHARS_RE.sub("_", raw_stem)
    safe_stem = re.sub(r"_+", "_", safe_stem).strip("._-")
    if not safe_stem:
        safe_stem = "asset"
    return f"{safe_stem}{ext}"


def validate_target_path(game_dir: Path | str, candidate: Path | str) -> Path:
    """Validate that `candidate` resolves inside `game_dir` and is a safe image path.

    Rejects:
    - null bytes
    - `..` traversal segments
    - symlinks that resolve outside `game_dir` (including broken symlinks)
    - non-image extensions (both before and after symlink resolution)
    """
    game_dir_str = str(game_dir)
    candidate_str = str(candidate)

    if not game_dir_str or "\x00" in game_dir_str:
        raise PathSafetyError("Invalid game_dir.")
    if not candidate_str or "\x00" in candidate_str:
        raise PathSafetyError("Target path is empty or contains a null byte.")
    if _has_traversal_segment(candidate_str):
        raise PathSafetyError(f"Path traversal ('..') rejected: {candidate_str!r}")

    cand_path = Path(candidate_str)
    if cand_path.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        raise PathSafetyError(
            f"Target path must have an allowed image extension: {candidate_str!r}"
        )

    game_root = Path(game_dir_str).resolve(strict=False)
    raw_target = cand_path if cand_path.is_absolute() else (game_root / cand_path)

    # Check every ancestor symlink as well as the leaf path via resolve(strict=False).
    resolved = raw_target.resolve(strict=False)
    if not resolved.is_relative_to(game_root):
        raise PathSafetyError(
            f"Resolved target path escapes game_dir: {resolved} (root: {game_root})"
        )
    if resolved == game_root:
        raise PathSafetyError("Target path cannot be the game_dir root itself.")
    if resolved.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        raise PathSafetyError(
            f"Resolved target path has disallowed extension: {resolved}"
        )

    # Double-check symlink chain explicitly in case a symlink component points outside.
    cur = game_root
    rel_parts = raw_target.relative_to(game_root).parts if raw_target.is_relative_to(game_root) else ()
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            link_resolved = cur.resolve(strict=False)
            if not link_resolved.is_relative_to(game_root):
                raise PathSafetyError(
                    f"Escaping symlink rejected: {cur} -> {link_resolved}"
                )

    return resolved


def _match_rule(rule: Mapping[str, Any], haystack: str) -> bool:
    pattern = rule.get("pattern")
    keywords = rule.get("keywords")

    matched = False
    if pattern:
        if re.search(str(pattern), haystack, re.IGNORECASE):
            matched = True

    if not matched and keywords:
        lower_haystack = haystack.lower()
        for kw in keywords:
            kw_str = str(kw).strip().lower()
            if kw_str and kw_str in lower_haystack:
                matched = True
                break

    return matched


def _score_candidate(
    task_title: str,
    filename: str,
    candidate_rel: Path,
) -> float:
    file_stem_tokens = _tokenize(Path(filename).stem)
    cand_stem_tokens = _tokenize(candidate_rel.stem)
    title_tokens = _tokenize(task_title)

    query_stem_str = " ".join(file_stem_tokens)
    cand_stem_str = " ".join(cand_stem_tokens)

    if not cand_stem_str:
        return 0.0

    # Primary stem similarity against the submitted filename's stem.
    stem_score = (
        SequenceMatcher(None, query_stem_str, cand_stem_str).ratio()
        if query_stem_str
        else 0.0
    )

    # Also check task title and matching-length n-grams from the title so generic
    # filenames (e.g. "image.png") can still match descriptive task titles, while
    # slight damping (0.9) ensures an exact filename stem match always wins ties.
    if title_tokens:
        title_str = " ".join(title_tokens)
        title_sim = SequenceMatcher(None, title_str, cand_stem_str).ratio() * 0.9
        if title_sim > stem_score:
            stem_score = title_sim

        ngram_len = max(1, len(cand_stem_tokens))
        if len(title_tokens) >= ngram_len:
            for i in range(len(title_tokens) - ngram_len + 1):
                window = " ".join(title_tokens[i : i + ngram_len])
                sim = SequenceMatcher(None, window, cand_stem_str).ratio() * 0.9
                if sim > stem_score:
                    stem_score = sim

    # Parent path token similarity (0.35 weight).
    parent_parts = [p for p in candidate_rel.parent.parts if p and p != "."]
    parent_tokens: list[str] = []
    for part in parent_parts:
        parent_tokens.extend(_tokenize(part))

    query_context_tokens = title_tokens + file_stem_tokens
    if parent_tokens and query_context_tokens:
        token_scores: list[float] = []
        for ptok in parent_tokens:
            best_tok = max(
                SequenceMatcher(None, ptok, qtok).ratio()
                for qtok in query_context_tokens
            )
            token_scores.append(best_tok)
        parent_score = sum(token_scores) / len(token_scores)
    else:
        parent_score = 0.0

    return (0.65 * stem_score) + (0.35 * parent_score)


def _iter_candidate_images(game_root: Path, asset_dirs: list[str]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    for rel_dir in asset_dirs:
        rel_dir_str = str(rel_dir).strip()
        if not rel_dir_str or "\x00" in rel_dir_str or _has_traversal_segment(rel_dir_str):
            continue

        raw_base = Path(rel_dir_str)
        base_dir = raw_base if raw_base.is_absolute() else (game_root / raw_base)
        resolved_base = base_dir.resolve(strict=False)
        if not resolved_base.is_relative_to(game_root) or not resolved_base.is_dir():
            continue

        for root, dirs, files in os.walk(resolved_base, followlinks=False):
            root_path = Path(root)
            # Prune ignored directories and escaping symlinks in-place.
            kept_dirs: list[str] = []
            for dname in sorted(dirs):
                if dname in SKIP_DIRS or _is_backup_name(dname):
                    continue
                dpath = root_path / dname
                if dpath.is_symlink():
                    if not dpath.resolve(strict=False).is_relative_to(game_root):
                        continue
                kept_dirs.append(dname)
            dirs[:] = kept_dirs

            for fname in sorted(files):
                if _is_backup_name(fname):
                    continue
                fpath = root_path / fname
                if fpath.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
                    continue
                try:
                    validated = validate_target_path(game_root, fpath)
                except PathSafetyError:
                    continue
                if validated not in seen:
                    seen.add(validated)
                    found.append(validated)

    return found


def infer_target_path(
    task_title: str,
    filename: str,
    config: Mapping[str, Any] | Any,
) -> Optional[InferResult]:
    """Infer the destination image path inside `game_dir` for a submission.

    Resolution order:
    1. Configured `rules` (`pattern` regex or `keywords` against `task_title + " " + filename`).
    2. Fuzzy scan of existing image files under `game_dir / asset_dirs`.
    3. Fallback to `default_target_dir / <sanitized_filename>` if configured.
    4. Returns `None` if no target can be determined.
    """
    game_dir_raw = _cfg_get(config, "game_dir")
    if not game_dir_raw:
        raise PathSafetyError("Configuration is missing 'game_dir'.")
    game_root = Path(str(game_dir_raw)).resolve(strict=False)

    safe_filename = sanitize_filename(filename)
    haystack = f"{task_title or ''} {filename or ''}".strip()

    # 1. Explicit rules
    rules = _cfg_get(config, "rules") or []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            continue
        if not _match_rule(rule, haystack):
            continue

        rule_name = str(
            rule.get("name")
            or rule.get("pattern")
            or ",".join(str(k) for k in (rule.get("keywords") or []))
            or f"rule_{idx + 1}"
        )
        target_file = rule.get("target_file")
        target_dir = rule.get("target_dir")

        if target_file:
            validated = validate_target_path(game_root, str(target_file))
            return InferResult(
                target_path=validated,
                confidence=1.0,
                method="rule",
                matched_rule=rule_name,
            )
        if target_dir:
            dir_str = str(target_dir).strip()
            if "\x00" in dir_str or _has_traversal_segment(dir_str):
                raise PathSafetyError(f"Unsafe target_dir in rule {rule_name!r}: {dir_str!r}")
            candidate = Path(dir_str) / safe_filename
            validated = validate_target_path(game_root, candidate)
            return InferResult(
                target_path=validated,
                confidence=1.0,
                method="rule",
                matched_rule=rule_name,
            )

    # 2. Fuzzy scan of existing asset files
    asset_dirs_raw = _cfg_get(config, "asset_dirs")
    if asset_dirs_raw is None:
        asset_dirs = ["assets"]
    else:
        asset_dirs = [str(d) for d in asset_dirs_raw]

    min_confidence = float(_cfg_get(config, "min_confidence", 0.55))
    candidates = _iter_candidate_images(game_root, asset_dirs)

    best_path: Optional[Path] = None
    best_rel_key: str = ""
    best_score: float = -1.0

    for cand in candidates:
        rel = cand.relative_to(game_root)
        score = _score_candidate(task_title or "", safe_filename, rel)
        rel_key = rel.as_posix()
        if score > best_score or (score == best_score and (best_path is None or rel_key < best_rel_key)):
            best_score = score
            best_path = cand
            best_rel_key = rel_key

    if best_path is not None and best_score >= min_confidence:
        return InferResult(
            target_path=best_path,
            confidence=round(best_score, 4),
            method="fuzzy",
            matched_rule=None,
        )

    # 3. Fallback default_target_dir
    default_target_dir = _cfg_get(config, "default_target_dir")
    if default_target_dir:
        dir_str = str(default_target_dir).strip()
        if "\x00" in dir_str or _has_traversal_segment(dir_str):
            raise PathSafetyError(f"Unsafe default_target_dir: {dir_str!r}")
        candidate = Path(dir_str) / safe_filename
        validated = validate_target_path(game_root, candidate)
        return InferResult(
            target_path=validated,
            confidence=0.1,
            method="default",
            matched_rule=None,
        )

    return None
