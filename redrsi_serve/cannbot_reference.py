"""Read-only, role-scoped CANNBot operator/communication reference excerpts.

This is not an evidence source and not a mounted skill.  It reads verbatim,
bounded excerpts from a user-provided local CANNBot checkout and attaches
provenance.  Retrieval uses deterministic role/platform/keyword rules; it never
calls an LLM to generate or summarize the referenced text.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import pathlib
import re
import subprocess
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


CATALOG_PATH = pathlib.Path(__file__).resolve().parents[1] / "references" / "cannbot_operator_catalog.json"
DEFAULT_MAX_ENTRIES = 3
DEFAULT_EXCERPT_CHARS = 620

# Roles which may consume operator/communication reference material.  Other
# specialists keep their existing workflow and prompt unchanged.
_ALLOWED_ROLES = {
    "kernel_attn", "kernel_moe", "kernel_norm", "comm_compile",
    "model_layer", "pd_kv_transport", "global_coordinator",
}

_ROLE_TERMS = {
    "kernel_attn": ["attention", "flash", "softmax", "tiling", "ub", "online", "kv", "head"],
    "kernel_moe": ["moe", "expert", "dispatch", "combine", "routing", "grouped", "mc2", "communication", "buffer"],
    "kernel_norm": ["norm", "reduction", "vector", "tiling", "ub", "buffer", "precision"],
    "comm_compile": ["hccl", "mc2", "communication", "collective", "stream", "overlap", "alltoall", "allgather", "chunk", "buffer"],
    "pd_kv_transport": ["hccl", "communication", "allgather", "alltoall", "kv", "transfer", "buffer"],
    "model_layer": ["tiling", "moe", "mc2", "memory", "buffer", "quant", "ffn"],
}


def _read_catalog(path: Optional[pathlib.Path | str] = None) -> Dict[str, Any]:
    catalog_path = pathlib.Path(path) if path else CATALOG_PATH
    data = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("Invalid CANNBot operator reference catalog")
    return data


def _strip_quotes(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        try:
            return str(ast.literal_eval(text))
        except Exception:
            return text[1:-1]
    return text


def _parse_frontmatter(text: str) -> Tuple[Dict[str, Any], int]:
    """Parse the small YAML-like frontmatter subset used by CANNBot cards.

    Returns ``(fields, closing_line_index)``.  A missing frontmatter is fine.
    Only scalar/list fields needed for reference metadata are interpreted.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, -1
    closing = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if closing is None:
        return {}, -1
    fields: Dict[str, Any] = {}
    i = 1
    while i < closing:
        match = re.match(r"^([A-Za-z0-9_]+):\s*(.*)$", lines[i])
        if not match:
            i += 1
            continue
        key, raw = match.group(1), match.group(2).strip()
        i += 1
        if raw in (">", ">-", "|", "|-"):
            chunks: List[str] = []
            while i < closing and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                chunks.append(lines[i].strip())
                i += 1
            fields[key] = " ".join(c for c in chunks if c)
        elif not raw:
            items: List[str] = []
            while i < closing and lines[i].lstrip().startswith("- "):
                items.append(_strip_quotes(lines[i].lstrip()[2:].strip()))
                i += 1
            fields[key] = items if items else ""
        else:
            fields[key] = _strip_quotes(raw)
    return fields, closing


def _platforms_from_frontmatter(fields: Dict[str, Any]) -> List[str]:
    raw = fields.get("platforms")
    if isinstance(raw, list):
        values = [str(x) for x in raw]
    else:
        values = re.findall(r"[A-Za-z0-9_-]+", str(raw or ""))
    return sorted({str(v).strip().lower() for v in values if str(v).strip()})


def _target_platforms(snapshot: Dict[str, Any]) -> Set[str]:
    profile = snapshot.get("accelerator_profile") or {}
    text = " ".join(str(x or "") for x in (
        snapshot.get("gpu_name"), snapshot.get("topology_summary"), profile.get("name"),
        profile.get("arch"), profile.get("torch_cuda_arch"),
    )).lower()
    found: Set[str] = set()
    if "910c" in text or "910_93" in text:
        found.add("a3")
    if "910b" in text:
        found.add("a2")
    if "950" in text or "a5" in text:
        found.update(("950", "a5"))
    return found


def _resolve_roots(reference_root: Optional[str | pathlib.Path]) -> Dict[str, pathlib.Path]:
    if not reference_root:
        return {}
    root = pathlib.Path(str(reference_root)).expanduser().resolve()
    if root.name == "cannbot-knowledge":
        knowledge = root
        skills = root.parent / "cannbot-skills"
    elif root.name == "cannbot-skills":
        skills = root
        knowledge = root.parent / "cannbot-knowledge"
    elif (root / "knowledge").is_dir():
        knowledge = root
        skills = root.parent / "cannbot-skills"
    else:
        knowledge = root / "cannbot-knowledge"
        skills = root / "cannbot-skills"
    return {key: value for key, value in {"knowledge": knowledge, "skills": skills}.items() if value.is_dir()}


@lru_cache(maxsize=32)
def _git_head(root: pathlib.Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _source_meta(catalog: Dict[str, Any], repo: str) -> Dict[str, Any]:
    sources = catalog.get("sources") or {}
    value = sources.get(repo)
    if value is None:
        value = sources.get(f"cannbot-{repo}")
    return value if isinstance(value, dict) else {}


def resolve_cannbot_catalog(
    reference_root: str | pathlib.Path,
    *,
    seed_catalog_path: Optional[str | pathlib.Path] = None,
    output_path: Optional[str | pathlib.Path] = None,
) -> Dict[str, Any]:
    """Re-anchor the curated path catalog to the local CANNBot checkout.

    The checked-in catalog is a seed (curated paths, roles, keywords and the
    commit hashes observed by its author), not a claim that every deployment
    has those exact bytes.  This function recomputes the real file SHA-256 and
    Git commit for the local checkout and writes a run-local resolved catalog.
    It never edits the checked-in file and never changes the curated path list.
    """
    seed_path = pathlib.Path(seed_catalog_path) if seed_catalog_path else CATALOG_PATH
    seed = _read_catalog(seed_path)
    roots = _resolve_roots(reference_root)
    if not roots:
        raise FileNotFoundError("cannbot-knowledge / cannbot-skills checkout not found")

    entries: List[Dict[str, Any]] = []
    changed: List[str] = []
    missing: List[str] = []
    for entry in seed.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "")
        root = roots.get(repo)
        if root is None:
            missing.append(str(entry.get("id") or "?"))
            continue
        path = root / str(entry.get("path") or "")
        try:
            raw = path.read_bytes()
        except OSError:
            missing.append(str(entry.get("id") or "?"))
            continue
        updated = copy.deepcopy(entry)
        observed_sha = hashlib.sha256(raw).hexdigest()
        seed_sha = str(entry.get("sha256") or "")
        if seed_sha and seed_sha != observed_sha:
            updated["catalog_sha256"] = seed_sha
            changed.append(str(entry.get("id") or "?"))
        updated["sha256"] = observed_sha
        entries.append(updated)

    sources = copy.deepcopy(seed.get("sources") or {})
    observed_commits: Dict[str, str] = {}
    seed_commits: Dict[str, str] = {}
    for repo, root in roots.items():
        meta = sources.setdefault(f"cannbot-{repo}", {})
        old_commit = str(meta.get("commit") or "")
        if old_commit:
            meta["seed_commit"] = old_commit
            seed_commits[repo] = old_commit
        actual = _git_head(root)
        observed_commits[repo] = actual
        if actual:
            meta["commit"] = actual

    document = copy.deepcopy(seed)
    document["entries"] = entries
    document["sources"] = sources
    document["runtime_resolved"] = True
    document["catalog_refresh"] = {
        "reference_root": str(reference_root),
        "seed_catalog_path": str(seed_path),
        "changed_entries": changed,
        "missing_entries": missing,
        "unchanged_entries": len(entries) - len(changed),
        "seed_commits": seed_commits,
        "observed_commits": observed_commits,
    }
    if output_path:
        out = pathlib.Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out)
    return document


def _query_terms(role: str, snapshot: Dict[str, Any]) -> List[str]:
    terms = set(_ROLE_TERMS.get(role, []))
    for hotspot in (snapshot.get("hotspots") or [])[:8]:
        name = str((hotspot or {}).get("kernel") or "")
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{3,}", name.lower()):
            terms.add(token.strip(".-"))
    waterfall = snapshot.get("stage_waterfall") or {}
    primary = str(waterfall.get("primary_bottleneck_stage") or "").lower()
    if primary:
        terms.update(primary.replace("balanced_prefill_and_decode", "prefill decode").split())
    return sorted(t for t in terms if t)


def _scalar_score(entry: Dict[str, Any], terms: Sequence[str]) -> Tuple[int, List[str]]:
    haystack = " ".join([
        str(entry.get("title") or ""), str(entry.get("description") or ""),
        " ".join(entry.get("keywords") or []), str(entry.get("path") or ""),
    ]).lower()
    matched = [term for term in terms if term.lower() in haystack]
    return len(matched), matched


def _make_excerpt(text: str, body_start: int, max_chars: int) -> Tuple[str, int, int]:
    lines = text.splitlines()
    i = body_start
    while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith(("#", ">"))):
        i += 1
    start = i
    chunks: List[str] = []
    while i < len(lines) and len(" ".join(chunks)) < max_chars:
        line = lines[i].strip()
        if line.startswith("```") or line.startswith("|"):
            break
        if line.startswith("#") and chunks:
            break
        if line:
            chunks.append(line)
        i += 1
    excerpt = " ".join(chunks)
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rstrip()
    return excerpt, (start + 1 if chunks else body_start + 1), i


def retrieve_cannbot_references(
    snapshot: Dict[str, Any],
    role: str,
    reference_root: Optional[str | pathlib.Path],
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    excerpt_chars: int = DEFAULT_EXCERPT_CHARS,
    catalog_path: Optional[str | pathlib.Path] = None,
) -> Dict[str, Any]:
    """Return bounded, read-only CANNBot excerpts for one agent round.

    The result is advisory context only; it is deliberately not an EvidencePack
    source and has no influence on profile readiness or any acceptance gate.
    """
    base: Dict[str, Any] = {
        "schema_version": 1,
        "advisory_only": True,
        "evidence_scope": "external_reference_not_current_evidence",
        "usage_note": (
            "CANNBot excerpts are historical/technical reference only, not current "
            "profile or measurement evidence. Verify against current source and "
            "current EvidencePack; never bypass ACL/preflight/SLO gates."
        ),
        "role": role,
        "entries": [],
    }
    profile = snapshot.get("accelerator_profile") or {}
    if str(profile.get("vendor") or "").lower() != "ascend":
        return {**base, "status": "not_applicable", "reason": "not an Ascend accelerator"}
    if role not in _ALLOWED_ROLES:
        return {**base, "status": "not_applicable", "reason": "role has no operator/communication reference scope"}
    if not reference_root:
        return {**base, "status": "disabled", "reason": "no --cannbot-reference-root configured"}

    roots = _resolve_roots(reference_root)
    if not roots:
        return {**base, "status": "unavailable", "reason": "cannbot roots not found"}
    try:
        catalog = _read_catalog(catalog_path)
    except Exception as exc:
        return {**base, "status": "unavailable", "reason": f"catalog error: {type(exc).__name__}: {exc}"}

    target_platforms = _target_platforms(snapshot)
    terms = _query_terms(role, snapshot)
    if role == "global_coordinator":
        terms = sorted({t for role_terms in _ROLE_TERMS.values() for t in role_terms} | set(terms))

    candidates: List[Tuple[int, int, Dict[str, Any], List[str]]] = []
    skipped: List[str] = []
    for order, entry in enumerate(catalog["entries"]):
        if not isinstance(entry, dict):
            continue
        roles = set(entry.get("roles") or [])
        if role != "global_coordinator" and role not in roles:
            continue
        repo = str(entry.get("repo") or "")
        root = roots.get(repo)
        if root is None:
            skipped.append(f"{entry.get('id')}: repository root missing")
            continue
        path = (root / str(entry.get("path") or "")).resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError:
            skipped.append(f"{entry.get('id')}: path escapes root")
            continue
        try:
            raw_bytes = path.read_bytes()
            text = raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            skipped.append(f"{entry.get('id')}: source file missing")
            continue
        expected_sha = str(entry.get("sha256") or "")
        if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            skipped.append(f"{entry.get('id')}: source file changed since catalog snapshot")
            continue
        meta, closing = _parse_frontmatter(text)
        platforms = _platforms_from_frontmatter(meta)
        if target_platforms and platforms and "agnostic" not in platforms and not (set(platforms) & target_platforms):
            continue
        title = str(meta.get("title") or meta.get("name") or path.stem)
        description = str(meta.get("description") or "")
        candidate = {
            "id": str(entry.get("id") or path.stem),
            "repo": repo, "path": str(entry.get("path") or ""),
            "title": title, "description": description,
            "status": str(meta.get("status") or ""),
            "platforms": platforms,
            "keywords": list(entry.get("keywords") or []),
            "catalog_sha256": str(entry.get("catalog_sha256") or entry.get("sha256") or ""),
        }
        score, matched = _scalar_score(candidate, terms)
        candidates.append((score, order, candidate, matched))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    selected = candidates[:max(0, int(max_entries))]

    entries: List[Dict[str, Any]] = []
    for score, _, candidate, matched in selected:
        repo = candidate["repo"]
        root = roots[repo]
        path = (root / candidate["path"]).resolve()
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        meta, closing = _parse_frontmatter(text)
        excerpt, line_start, line_end = _make_excerpt(text, closing + 1, excerpt_chars)
        entries.append({
            **candidate,
            "excerpt": excerpt,
            "source_lines": [line_start, line_end],
            "file_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "source_commit": str(_source_meta(catalog, repo).get("commit") or ""),
            "observed_commit": _git_head(root),
            "match_score": score,
            "matched_keywords": matched,
            "advisory_only": True,
        })

    status = "enabled" if entries else ("no_matching_references" if not skipped else "unavailable")
    result: Dict[str, Any] = {
        **base,
        "status": status,
        "platforms": sorted(target_platforms),
        "query_terms": terms,
        "source": {
            "reference_root": str(reference_root),
            "repos": {repo: str(root) for repo, root in roots.items()},
            "catalog_path": str(catalog_path or CATALOG_PATH),
            "catalog_refresh": catalog.get("catalog_refresh"),
            "catalog_commits": {repo: str(_source_meta(catalog, repo).get("commit") or "") for repo in roots},
            "observed_commits": {repo: _git_head(root) for repo, root in roots.items()},
        },
        "entries": entries,
    }
    if skipped:
        result["skipped"] = skipped[:20]
    return result


def compact_cannbot_reference_context(result: Dict[str, Any]) -> Dict[str, Any]:
    """Build the prompt-visible view of a full reference result.

    Commit IDs, file hashes, roots, match scores and refresh bookkeeping belong
    in the evidence audit record, not in the investigator/Analyze context.  The
    agent only needs the bounded excerpt, its title/source locator and its
    advisory status.
    """
    entries = [
        {
            "id": entry.get("id"),
            "title": entry.get("title"),
            "excerpt": entry.get("excerpt"),
            "source": f"{entry.get('repo') or 'cannbot'}/{entry.get('path') or ''}",
            "source_lines": entry.get("source_lines"),
            "platforms": entry.get("platforms") or [],
            "status": entry.get("status") or "",
            "advisory_only": True,
        }
        for entry in (result.get("entries") or [])
    ]
    compact: Dict[str, Any] = {
        "status": result.get("status"),
        "advisory_only": True,
        "evidence_scope": "external_reference_not_current_evidence",
        "usage_note": result.get("usage_note"),
        "entries": entries,
    }
    if result.get("reason"):
        compact["reason"] = result.get("reason")
    return compact
