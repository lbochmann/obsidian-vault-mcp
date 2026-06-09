import json
import re
from difflib import SequenceMatcher


# Up to three leading spaces is still a heading per CommonMark; four or more is code.
HEADING_PATTERN = re.compile(r"^ {0,3}(#{1,6})\s+(.*\S)\s*$")
FENCE_TOGGLE_PATTERN = re.compile(r"^ {0,3}(```|~~~)")


def normalize_search_text(text: str) -> str:
    return " ".join(text.strip().casefold().split())


def parse_markdown_heading(line: str) -> tuple[int, str] | None:
    match = HEADING_PATTERN.match(line)
    if not match:
        return None
    level = len(match.group(1))
    title = match.group(2).strip()
    return level, title


def collect_heading_entries(lines: list[str]) -> list[dict]:
    """Collect headings while skipping fenced code blocks, so `# comments` in code never count."""
    entries = []
    in_fenced_block = False
    for idx, line in enumerate(lines):
        if FENCE_TOGGLE_PATTERN.match(line):
            in_fenced_block = not in_fenced_block
            continue
        if in_fenced_block:
            continue
        parsed_heading = parse_markdown_heading(line)
        if parsed_heading:
            level, title = parsed_heading
            entries.append({"index": idx, "level": level, "title": title, "line": line})
    return entries


def parse_heading_query(heading: str) -> tuple[int | None, str]:
    stripped = heading.strip()
    parsed_heading = parse_markdown_heading(stripped)
    if parsed_heading:
        level, title = parsed_heading
        return level, normalize_search_text(title)
    return None, normalize_search_text(stripped)


def append_markdown_block(existing_content: str, content: str) -> str:
    """Append a Markdown block with predictable spacing and a final newline."""
    block = content.strip("\n")
    if not block:
        return existing_content

    separator = ""
    if existing_content:
        if not existing_content.endswith("\n"):
            separator = "\n\n"
        elif not existing_content.endswith("\n\n"):
            separator = "\n"

    return f"{existing_content}{separator}{block}\n"


def join_markdown_parts(before: str, content: str, after: str) -> str:
    """Insert or replace a Markdown block while keeping neighboring sections readable."""
    block = content.strip("\n")
    if not block:
        return before + after

    if before and not before.endswith("\n"):
        before += "\n"
    if before and not before.endswith("\n\n"):
        before += "\n"

    result = before + block
    if not result.endswith("\n"):
        result += "\n"
    if after and not result.endswith("\n\n"):
        result += "\n"
    return result + after


def extract_frontmatter(text: str) -> dict[str, str]:
    """Parses a minimal YAML-style frontmatter block for simple string and list fields."""
    lines = text.splitlines()
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        return {}

    frontmatter: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        frontmatter[key.strip()] = value.strip()
    return frontmatter


def collect_available_headings(lines: list[str]) -> list[str]:
    return [f"{'#' * entry['level']} {entry['title']}" for entry in collect_heading_entries(lines)]


def find_best_heading_match(
    heading_entries: list[dict],
    target_heading: str,
    requested_level: int | None,
) -> tuple[dict | None, float]:
    """Return the closest heading match when the caller enables fuzzy resolution."""
    best_entry = None
    best_score = 0.0

    for entry in heading_entries:
        if requested_level is not None and entry["level"] != requested_level:
            continue

        normalized_title = normalize_search_text(entry["title"])
        if not normalized_title:
            continue

        score = SequenceMatcher(None, target_heading, normalized_title).ratio()
        if target_heading in normalized_title or normalized_title in target_heading:
            score += 0.2

        if score > best_score:
            best_entry = entry
            best_score = score

    return best_entry, min(best_score, 1.0)


def section_end_index(heading_entries: list[dict], start_index: int, matched_level: int, total_lines: int) -> int:
    for entry in heading_entries:
        if entry["index"] > start_index and entry["level"] <= matched_level:
            return entry["index"]
    return total_lines


def find_section_bounds(
    lines: list[str],
    heading: str,
    *,
    heading_fuzzy: bool = False,
) -> dict:
    requested_level, target_heading = parse_heading_query(heading)
    heading_entries = collect_heading_entries(lines)
    available_headings = [f"{'#' * entry['level']} {entry['title']}" for entry in heading_entries]

    if not target_heading:
        return {
            "ok": False,
            "error": "Provided heading is empty.",
            "available_headings": available_headings,
        }

    exact_matches = [
        entry
        for entry in heading_entries
        if normalize_search_text(entry["title"]) == target_heading
        and (requested_level is None or entry["level"] == requested_level)
    ]

    if len(exact_matches) > 1:
        return {
            "ok": False,
            "error": f"Heading '{heading}' matched {len(exact_matches)} sections. Include the heading level or rename duplicates before editing.",
            "available_headings": available_headings[:20],
            "available_heading_count": len(available_headings),
            "available_headings_truncated": len(available_headings) > 20,
        }

    if exact_matches:
        matched = exact_matches[0]
        return {
            "ok": True,
            "start": matched["index"],
            "end": section_end_index(heading_entries, matched["index"], matched["level"], len(lines)),
            "heading_level": matched["level"],
            "resolved_heading": matched["line"].strip(),
            "match_strategy": "exact",
            "match_confidence": 1.0,
        }

    if heading_fuzzy:
        best_entry, best_score = find_best_heading_match(heading_entries, target_heading, requested_level)
        if best_entry is not None and best_score >= 0.72:
            return {
                "ok": True,
                "start": best_entry["index"],
                "end": section_end_index(heading_entries, best_entry["index"], best_entry["level"], len(lines)),
                "heading_level": best_entry["level"],
                "resolved_heading": best_entry["line"].strip(),
                "match_strategy": "fuzzy",
                "match_confidence": round(best_score, 4),
            }

    return {
        "ok": False,
        "error": f"Heading '{heading}' not found in file.",
        "available_headings": available_headings[:20],
        "available_heading_count": len(available_headings),
        "available_headings_truncated": len(available_headings) > 20,
    }


def prepare_section_replacement(bounds: dict, new_content: str) -> dict:
    """Build a hierarchy-safe replacement block for a matched Markdown section."""
    if bounds["heading_level"] == 1:
        return {
            "ok": False,
            "error": (
                "Refusing to replace an H1 section because it spans until the next H1 or end of file. "
                "Use a lower-level heading or an explicit whole-note overwrite instead."
            ),
            "resolved_heading": bounds["resolved_heading"],
            "heading_level": bounds["heading_level"],
        }

    replacement = new_content.strip("\n")
    replacement_first_line = replacement.splitlines()[0] if replacement else ""
    parsed_first_line = parse_markdown_heading(replacement_first_line)

    if parsed_first_line:
        first_level, first_title = parsed_first_line
        _, resolved_title = parse_heading_query(bounds["resolved_heading"])
        first_title_normalized = normalize_search_text(first_title)

        if first_level == bounds["heading_level"] and first_title_normalized == resolved_title:
            return {"ok": True, "replacement": replacement, "replacement_included_heading": True}

        if first_level <= bounds["heading_level"]:
            return {
                "ok": False,
                "error": (
                    "Refusing replacement because new_content starts with a heading that would close or replace "
                    "the target section. Start with body text, use the exact same section heading, or nest "
                    "subheadings below the target heading."
                ),
                "resolved_heading": bounds["resolved_heading"],
                "heading_level": bounds["heading_level"],
                "replacement_first_heading": replacement_first_line.strip(),
            }

    replacement = f"{bounds['resolved_heading']}\n\n{replacement}".rstrip("\n")
    return {"ok": True, "replacement": replacement, "replacement_included_heading": False}


def split_frontmatter_block(text: str) -> tuple[list[str], list[str], bool]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        return [], lines, False

    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return lines[1:idx], lines[idx + 1:], True

    return [], lines, False


def format_frontmatter_value(value) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if re.match(r"^[A-Za-z0-9_./@+-]+$", stripped):
            return stripped
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def collect_frontmatter_key_spans(frontmatter_lines: list[str]) -> dict[str, tuple[int, int]]:
    """Map each top-level key to its full line span, including indented or block-list continuation lines."""
    spans: dict[str, tuple[int, int]] = {}
    current_key = None
    current_start = 0

    for idx, line in enumerate(frontmatter_lines):
        match = re.match(r"^([A-Za-z0-9_-]+):", line)
        if match:
            if current_key is not None:
                spans[current_key] = (current_start, idx)
            current_key = match.group(1)
            current_start = idx

    if current_key is not None:
        spans[current_key] = (current_start, len(frontmatter_lines))
    return spans


def update_frontmatter_content(text: str, updates: dict) -> str:
    frontmatter_lines, body_lines, has_frontmatter = split_frontmatter_block(text)
    mutable_lines = list(frontmatter_lines)

    for key, value in updates.items():
        key_text = str(key).strip()
        if not key_text or not re.match(r"^[A-Za-z0-9_-]+$", key_text):
            raise ValueError(f"Invalid frontmatter key '{key}'.")

        rendered_line = f"{key_text}: {format_frontmatter_value(value)}\n"
        key_spans = collect_frontmatter_key_spans(mutable_lines)
        if key_text in key_spans:
            start, end = key_spans[key_text]
            mutable_lines[start:end] = [rendered_line]
        else:
            mutable_lines.append(rendered_line)

    if not has_frontmatter:
        body = "".join(body_lines)
        if body and not body.startswith("\n"):
            body = "\n" + body
        return "---\n" + "".join(mutable_lines) + "---\n" + body

    return "---\n" + "".join(mutable_lines) + "---\n" + "".join(body_lines)
