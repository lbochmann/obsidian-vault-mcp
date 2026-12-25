"""Knowledge-science helpers: search ranking, spaced review scheduling, and vault health.

These helpers exist to support human retention (spacing effect, testing effect,
association building), not just LLM retrieval. Everything stays deterministic and
frontmatter-driven — no embeddings, no external state beyond the notes themselves.
"""

from datetime import date, timedelta
from pathlib import Path

from .markdown import collect_heading_entries, extract_frontmatter, normalize_search_text
from .vault import iter_markdown_files, read_text_file
from .wikilinks import (
    FENCE_TOGGLE_PATTERN,
    WIKILINK_CAPTURE_PATTERN,
    collect_note_title_candidates,
    normalize_wikilink_target,
    sanitize_line_for_unlinked_mentions,
    wikilink_aliases_for_path,
)

# Expanding review intervals per the spacing effect. The decay class encodes how fast
# a topic's knowledge goes stale: volatile tech facts vs. stable fundamentals.
DECAY_BASE_INTERVALS = {"fast": 7, "normal": 14, "slow": 45}
DEFAULT_DECAY = "normal"
REVIEW_INTERVAL_MAX_DAYS = 365
REVIEW_INTERVAL_MIN_DAYS = 3
VALID_REVIEW_OUTCOMES = {"solid", "shaky"}

# Search ranking weights: title/alias cues beat heading cues beat body mentions.
FILENAME_MATCH_SCORE = 10
ALIAS_MATCH_SCORE = 8
HEADING_LINE_SCORE = 5
BODY_LINE_SCORE = 1
# Caps the term-frequency contribution so one match-heavy note cannot crowd out
# title and heading hits from other notes.
LINE_SCORE_SUM_CAP = 25

TLDR_HEADING_MARKERS = ("tl;dr", "tldr")


def strip_inline_comment(value: str) -> str:
    return value.split("#", 1)[0].strip()


def parse_frontmatter_date(value) -> date | None:
    if not value:
        return None
    cleaned = strip_inline_comment(str(value)).strip().strip("'\"")
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def parse_frontmatter_int(value) -> int | None:
    if value is None:
        return None
    cleaned = strip_inline_comment(str(value)).strip().strip("'\"")
    try:
        parsed = int(cleaned)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def parse_frontmatter_aliases(value) -> list[str]:
    """Parse an inline aliases value ('[a, b]' or 'a, b') into casefolded terms."""
    if not value:
        return []
    cleaned = str(value).strip().strip("[]")
    aliases = []
    for part in cleaned.split(","):
        term = part.strip().strip("'\"").casefold()
        if term:
            aliases.append(term)
    return aliases


def normalize_decay(value) -> str:
    cleaned = strip_inline_comment(str(value or "")).strip().strip("'\"").lower()
    return cleaned if cleaned in DECAY_BASE_INTERVALS else DEFAULT_DECAY


def base_interval_for_decay(decay) -> int:
    return DECAY_BASE_INTERVALS[normalize_decay(decay)]


def next_review_interval(current_interval: int, outcome: str) -> int:
    """Expanding schedule on success, contraction on failure (SM-2 style, simplified)."""
    if outcome == "solid":
        grown = min(round(current_interval * 2.0), REVIEW_INTERVAL_MAX_DAYS)
        return max(grown, current_interval + 1) if current_interval < REVIEW_INTERVAL_MAX_DAYS else REVIEW_INTERVAL_MAX_DAYS
    return max(round(current_interval * 0.4), REVIEW_INTERVAL_MIN_DAYS)


def review_state(frontmatter: dict, fallback_date: date | None, today: date) -> dict:
    """Derive the spaced-review state of a note from its frontmatter.

    A note is 'scheduled' once it carries any review field (last_reviewed,
    review_interval_days, or decay). The due date anchors on last_reviewed,
    falling back to the caller-provided date (usually 'updated' or mtime).
    """
    raw_decay = strip_inline_comment(str(frontmatter.get("decay", ""))).strip().strip("'\"").lower()
    interval_override = parse_frontmatter_int(frontmatter.get("review_interval_days"))
    last_reviewed = parse_frontmatter_date(frontmatter.get("last_reviewed"))

    scheduled = bool(last_reviewed or interval_override or raw_decay in DECAY_BASE_INTERVALS)
    interval_days = interval_override or base_interval_for_decay(raw_decay)
    anchor = last_reviewed or fallback_date

    due_date = anchor + timedelta(days=interval_days) if anchor else None
    overdue_days = (today - due_date).days if due_date else None

    return {
        "scheduled": scheduled,
        "last_reviewed": last_reviewed,
        "interval_days": interval_days,
        "decay": normalize_decay(raw_decay),
        "due_date": due_date,
        "overdue_days": overdue_days,
    }


def iter_body_lines(content: str):
    """Yield content lines outside YAML frontmatter and fenced code blocks."""
    in_frontmatter = False
    frontmatter_checked = False
    in_fenced_block = False

    for line in content.splitlines():
        stripped_line = line.strip()

        if not frontmatter_checked:
            frontmatter_checked = True
            if stripped_line == "---":
                in_frontmatter = True
                continue

        if in_frontmatter:
            if stripped_line == "---":
                in_frontmatter = False
            continue

        if FENCE_TOGGLE_PATTERN.match(line):
            in_fenced_block = not in_fenced_block
            continue

        if in_fenced_block:
            continue

        yield line


def suggest_link_candidates(
    vault_path: Path,
    ignored_folders: list[str],
    content: str,
    current_rel_path: str,
    *,
    limit: int = 8,
    min_term_length: int = 3,
) -> list[dict]:
    """Find existing note titles mentioned in new content that are not yet wikilinked.

    Surfacing these at write time lets connections form during encoding, when they
    are cheapest to add and most valuable to memory (encoding specificity).
    """
    candidates = collect_note_title_candidates(vault_path, ignored_folders, min_term_length=min_term_length)
    current_title_normalized = normalize_search_text(Path(current_rel_path).stem)
    found: list[dict] = []
    seen_titles: set[str] = set()

    for line in iter_body_lines(content):
        sanitized_line = sanitize_line_for_unlinked_mentions(line)
        if not sanitized_line.strip():
            continue

        for entry in candidates:
            if entry["normalized_title"] == current_title_normalized or entry["normalized_title"] in seen_titles:
                continue
            if not entry["pattern"].search(sanitized_line):
                continue

            seen_titles.add(entry["normalized_title"])
            found.append(
                {
                    "title": entry["title"],
                    "target_paths": entry["paths"],
                    "ambiguous_target": len(entry["paths"]) > 1,
                }
            )
            if len(found) >= limit:
                return found

    return found


def build_vault_health(
    vault_path: Path,
    ignored_folders: list[str],
    *,
    today: date,
    max_items: int = 15,
) -> dict:
    """Deterministic knowledge-graph health scan over the whole vault.

    Reports association quality (orphans, dead links, hubs), structural quality
    (headings, TL;DR, sources), and the spaced-review backlog.
    """
    files = iter_markdown_files(vault_path, ignored_folders)

    alias_map: dict[str, set[str]] = {}
    for rel_path, _ in files:
        for alias in wikilink_aliases_for_path(rel_path):
            alias_map.setdefault(alias, set()).add(rel_path)

    inbound_counts: dict[str, int] = {rel_path: 0 for rel_path, _ in files}
    outgoing_counts: dict[str, int] = {}
    dead_links: list[dict] = []
    dead_link_count = 0
    total_outgoing_links = 0
    notes_without_headings: list[str] = []
    notes_missing_tldr: list[str] = []
    notes_missing_sources_count = 0
    scheduled_count = 0
    due_count = 0
    scan_errors: list[dict] = []
    scan_error_count = 0
    max_scan_errors = 5

    for rel_path, file_path in files:
        try:
            content = read_text_file(file_path)
        except Exception as exc:
            scan_error_count += 1
            if len(scan_errors) < max_scan_errors:
                scan_errors.append({"file": rel_path, "error_type": type(exc).__name__})
            continue

        frontmatter = extract_frontmatter(content)
        lines = content.splitlines()
        headings = collect_heading_entries(lines)

        if not headings:
            notes_without_headings.append(rel_path)
        elif not any(marker in heading["title"].casefold() for heading in headings for marker in TLDR_HEADING_MARKERS):
            notes_missing_tldr.append(rel_path)

        if "sources" not in frontmatter:
            notes_missing_sources_count += 1

        state = review_state(frontmatter, parse_frontmatter_date(frontmatter.get("updated")), today)
        if state["scheduled"]:
            scheduled_count += 1
            if state["overdue_days"] is not None and state["overdue_days"] >= 0:
                due_count += 1

        self_aliases = wikilink_aliases_for_path(rel_path)
        outgoing = 0
        for line in iter_body_lines(content):
            for match in WIKILINK_CAPTURE_PATTERN.finditer(line):
                target_normalized = normalize_wikilink_target(match.group(1))
                if not target_normalized or target_normalized in self_aliases:
                    continue
                outgoing += 1
                total_outgoing_links += 1
                targets = alias_map.get(target_normalized)
                if targets:
                    # Ambiguous titles credit every note with that title; the inflation
                    # is small and keeps the scan single-pass and deterministic.
                    for target_rel_path in targets:
                        if target_rel_path != rel_path:
                            inbound_counts[target_rel_path] += 1
                else:
                    dead_link_count += 1
                    if len(dead_links) < max_items:
                        dead_links.append({"file": rel_path, "target": match.group(1).split("|", 1)[0].strip()})

        outgoing_counts[rel_path] = outgoing

    orphans = sorted(
        rel_path
        for rel_path in inbound_counts
        if inbound_counts[rel_path] == 0 and outgoing_counts.get(rel_path, 0) == 0
    )
    no_incoming_count = sum(1 for count in inbound_counts.values() if count == 0)
    no_outgoing_count = sum(1 for count in outgoing_counts.values() if count == 0)
    top_hubs = [
        {"file": rel_path, "inbound_links": count}
        for rel_path, count in sorted(inbound_counts.items(), key=lambda item: (-item[1], item[0]))
        if count > 0
    ][:max_items]

    return {
        "note_count": len(files),
        "links": {
            "total_outgoing_links": total_outgoing_links,
            "dead_link_count": dead_link_count,
            "dead_links": dead_links,
            "dead_links_truncated": dead_link_count > len(dead_links),
            "orphan_count": len(orphans),
            "orphans": orphans[:max_items],
            "orphans_truncated": len(orphans) > max_items,
            "no_incoming_count": no_incoming_count,
            "no_outgoing_count": no_outgoing_count,
            "top_hubs": top_hubs,
        },
        "structure": {
            "notes_without_headings_count": len(notes_without_headings),
            "notes_without_headings": notes_without_headings[:max_items],
            "notes_missing_tldr_count": len(notes_missing_tldr),
            "notes_missing_tldr": notes_missing_tldr[:max_items],
            "notes_missing_sources_count": notes_missing_sources_count,
        },
        "review": {
            "scheduled_note_count": scheduled_count,
            "due_note_count": due_count,
        },
        "scan_error_count": scan_error_count,
        "scan_errors_truncated": scan_error_count > len(scan_errors),
        "scan_errors": scan_errors,
    }
