"""Read-only source audit and walk-forward research for a new dirt speed index.

The annual JRA PDFs and existing SQLite databases are treated as inputs. The
script never updates either database and does not write an extracted runner DB.
"""
from __future__ import annotations

import argparse
import bisect
import gzip
import hashlib
import itertools
import json
import math
import re
import sqlite3
import statistics
import sys
import tempfile
import unicodedata
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import pymupdf


ROOT = Path(__file__).resolve().parents[2]
DOWNLOADS = Path(r"C:\Users\K_Sato\Downloads")
RACE_DB = ROOT / "audit_revised_2025" / "JRA_dirt_drive.db"
JOCKEY_DB = Path(r"C:\Development\JRA_JOCKEY_NEW\JRA_JOCKEY_NEW.db")
CACHE_DIR = ROOT / "tmp"
REPORT_DIR = ROOT / "reports"
VENUE_IDS = {
    "札幌": "01", "函館": "02", "福島": "03", "新潟": "04", "東京": "05",
    "中山": "06", "中京": "07", "京都": "08", "阪神": "09", "小倉": "10",
}
HEADER_RE = re.compile(r"第\s*(\d+)\s*日.*?第\s*(\d+)\s*競走")
HEADER_REVERSE = re.compile(r"競走\s*(\d+)\s*第.*?日\s*(\d+)\s*第")
PAYOUT_RE = re.compile(r"([0-9][0-9,，]*)\s*円")


def norm(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")


def readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def cache_for_year(year: int) -> dict:
    path = CACHE_DIR / f"jra_{year}_parsed.json"
    if not path.exists():
        raise FileNotFoundError(f"Parsed official PDF cache not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def page_race_sides(page) -> dict[int, str]:
    mid = page.rect.width / 2
    sides: dict[int, str] = {}
    for block in page.get_text("blocks"):
        x0, _y0, _x1, _y1, raw, *_ = block
        text = norm(raw)
        # Ignore explanatory notices printed below the result columns; they
        # sometimes mention a race number without being that race's heading.
        if not re.match(r"\d{5}\s*\d{1,2}\s*月\s*\d{1,2}\s*日", text):
            continue
        match = HEADER_RE.search(text)
        if match:
            race_no = int(match.group(2))
        else:
            reverse = HEADER_REVERSE.search(text)
            if not reverse:
                continue
            race_no = int(reverse.group(1))
        side = "L" if x0 < mid else "R"
        if race_no in sides and sides[race_no] != side:
            raise ValueError(f"Race {race_no} appears in both PDF columns")
        sides[race_no] = side
    return sides


def horse_y_positions(page, side: str) -> dict[int, float]:
    if side == "L":
        exact_x, fused_x = (27.0, 43.5), (18.0, 27.0)
    else:
        exact_x, fused_x = (437.0, 454.5), (428.0, 437.0)
    found: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for word in page.get_text("words", sort=True):
        x0, y0, x1, y1, raw, *_ = word
        token = norm(raw)
        horse_no = None
        priority = 2
        if exact_x[0] <= x0 < exact_x[1] and re.fullmatch(r"\d{1,2}", token):
            horse_no = int(token)
            priority = 0
        elif fused_x[0] <= x0 < fused_x[1]:
            match = re.fullmatch(r"[1-8](1[0-8]|[1-9])", token)
            if match:
                horse_no = int(match.group(1))
                priority = 1
        if horse_no is not None and 1 <= horse_no <= 18:
            found[horse_no].append((priority, (y0 + y1) / 2))
    out = {}
    for horse_no, candidates in found.items():
        candidates.sort()
        out[horse_no] = candidates[0][1]
    return out


def weight_glyphs(page) -> list[tuple[float, float, float, str]]:
    glyphs = []
    raw = page.get_text("rawdict")
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                size = round(float(span.get("size", 0)), 2)
                for char in span.get("chars", []):
                    ch = norm(char.get("c", ""))
                    x0, y0, x1, y1 = char["bbox"]
                    if ch.isdigit() or ch == ".":
                        glyphs.append((x0, (y0 + y1) / 2, size, ch))
    return glyphs


def actual_carried_weight(glyphs: list[tuple[float, float, float, str]], side: str,
                          row_y: float) -> float | None:
    lane = 0.0 if side == "L" else 420.0
    x_lo, x_hi = lane + 120.0, lane + 160.0
    digit_groups: dict[tuple[float, float], list[tuple[float, str]]] = defaultdict(list)
    for x0, cy, size, ch in glyphs:
        if x_lo <= x0 < x_hi and abs(cy - row_y) <= 8.0:
            digit_groups[(size, round(cy, 1))].append((x0, ch))
    candidates = []
    for (size, cy), chars in digit_groups.items():
        value_text = "".join(ch for _x, ch in sorted(chars))
        if re.fullmatch(r"(?:4[0-9]|5[0-9]|6[0-9]|7[0-9])(?:\.5)?", value_text):
            candidates.append((size, -abs(cy - row_y), len(value_text), float(value_text)))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][3]


def trifecta_payouts(page, side: str) -> list[int]:
    lane_x = 0.0 if side == "L" else 420.0
    words = page.get_text("words", sort=True)
    lane_words = [w for w in words if lane_x <= (w[0] + w[2]) / 2 < lane_x + 420.0]
    y_centers = sorted({round((w[1] + w[3]) / 2, 1) for w in lane_words})
    # One printed amount row can be discovered from both baselines of a split
    # "3連複" label.  Key by the amount row's own Y position so the same glyph
    # row is not counted twice, while equal payouts on separate dead-heat rows
    # remain separate.
    payout_values: dict[tuple[float, int], int] = {}
    for y in y_centers:
        label_group = [w for w in lane_words if abs((w[1] + w[3]) / 2 - y) <= 0.9]
        label_group.sort(key=lambda w: w[0])
        if "3連複" not in norm("".join(w[4] for w in label_group)):
            continue
        actual_label_words = [
            w for w in label_group if lane_x + 40 <= w[0] <= lane_x + 90
            and (norm(w[4]) == "3" or "連複" in norm(w[4]))
        ]
        if not actual_label_words:
            continue
        label_x = min(w[0] for w in actual_label_words)
        # The sales summary's 3連複 label is farther right (around +123pt).
        # The actual return label starts near +50pt. Dead-heat returns can be
        # printed on separate lines above and below that label's baseline.
        amount_words = [w for w in lane_words if 115 <= w[0] - label_x <= 190
                        and abs((w[1] + w[3]) / 2 - y) <= 6.0]
        amount_rows: list[list[tuple]] = []
        for word in sorted(amount_words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
            cy = (word[1] + word[3]) / 2
            if not amount_rows or abs(
                cy - sum((x[1] + x[3]) / 2 for x in amount_rows[-1]) / len(amount_rows[-1])
            ) > 1.0:
                amount_rows.append([word])
            else:
                amount_rows[-1].append(word)
        for amount_row in amount_rows:
            amount_text = norm("".join(w[4] for w in sorted(amount_row, key=lambda w: w[0])))
            amount_y = round(sum((w[1] + w[3]) / 2 for w in amount_row) / len(amount_row), 1)
            for match in PAYOUT_RE.finditer(amount_text):
                value = int(match.group(1).replace(",", "").replace("，", ""))
                payout_values[(amount_y, value)] = value
    return [value for _key, value in sorted(payout_values.items())]


def load_weight_reference(year: int) -> dict[tuple[str, int], set[str]]:
    con = readonly(RACE_DB)
    rows = con.execute(
        'SELECT race_id,horse_no,weight_carried FROM "馬別既存履歴" '
        'WHERE date BETWEEN ? AND ? AND race_scope="JRA" AND surface IN ("ダート","ダ")',
        (f"{year}-01-01", f"{year}-12-31"),
    ).fetchall()
    con.close()
    out: dict[tuple[str, int], set[str]] = defaultdict(set)
    for race_id, horse_no, weight in rows:
        try:
            out[(str(race_id), int(horse_no))].add(norm(weight))
        except (TypeError, ValueError):
            continue
    return out


def load_jockey_weight_reference(year: int) -> dict[tuple[str, int], float]:
    if year != 2025 or not JOCKEY_DB.exists():
        return {}
    con = readonly(JOCKEY_DB)
    rows = con.execute("SELECT race_id,horse_no,weight FROM rides WHERE year=?", (year,)).fetchall()
    con.close()
    return {(str(race_id), int(horse_no)): float(weight)
            for race_id, horse_no, weight in rows if weight is not None}


def load_patch_payouts() -> dict[str, list[int]]:
    con = readonly(RACE_DB)
    out = {}
    for race_id, payload in con.execute("SELECT race_id,payload_json FROM jra_patch_payout"):
        try:
            entries = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            continue
        for entry in entries:
            if norm(entry.get("券種")) != "3連複":
                continue
            values = [int(s.replace(",", "").replace("，", ""))
                      for s in re.findall(r"[0-9][0-9,，]*円", norm(entry.get("払戻原文")))
                      for s in [re.sub(r"円$", "", s)]]
            if values:
                out.setdefault(str(race_id), []).extend(values)
    con.close()
    return out


def audit_year(year: int, progress: bool = False, include_weights: bool = True) -> dict:
    parsed = cache_for_year(year)
    races = parsed["races"]
    archive_path = next(DOWNLOADS.glob(f"*JRA{year}.zip"))
    expected_weights = load_weight_reference(year) if include_weights else {}
    jockey_weights = load_jockey_weight_reference(year) if include_weights else {}
    patch_payouts = load_patch_payouts() if year >= 2022 else {}
    races_by_page: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for race in races:
        races_by_page[(Path(race["pdf"]).name, int(race["page"]))].append(race)

    observed_weights = {}
    observed_payouts = {}
    weight_missing_examples = []
    weight_mismatch_examples = []
    jockey_weight_mismatch_examples = []
    payout_mismatch_examples = []
    payout_missing_examples = []
    race_side_missing_examples = []
    side_missing = weight_missing = 0
    pdf_count = 0
    with zipfile.ZipFile(archive_path) as archive:
        pdf_names = {Path(name).name: name for name in archive.namelist() if name.lower().endswith(".pdf")}
        for pdf_name, pdf_member in sorted(pdf_names.items()):
            selected_pages = sorted({page_no for name, page_no in races_by_page if name == pdf_name})
            if not selected_pages:
                continue
            pdf_count += 1
            document = pymupdf.open(stream=archive.read(pdf_member), filetype="pdf")
            for page_no in selected_pages:
                if page_no < 1 or page_no > len(document):
                    side_missing += len(races_by_page[(pdf_name, page_no)])
                    race_side_missing_examples.extend(
                        race["race_id"] for race in races_by_page[(pdf_name, page_no)][:10]
                    )
                    continue
                page = document[page_no - 1]
                sides = page_race_sides(page)
                glyphs = weight_glyphs(page) if include_weights else []
                for race in races_by_page[(pdf_name, page_no)]:
                    race_no = int(race["race_no"])
                    race_id = str(race["race_id"])
                    side = sides.get(race_no)
                    if side is None:
                        side_missing += 1
                        race_side_missing_examples.append(race_id)
                        continue
                    if include_weights:
                        y_by_horse = horse_y_positions(page, side)
                        for row in race["rows"]:
                            horse_no = int(row["horse_no"])
                            row_y = y_by_horse.get(horse_no)
                            weight = actual_carried_weight(glyphs, side, row_y) if row_y is not None else None
                            if weight is None:
                                weight_missing += 1
                                if len(weight_missing_examples) < 20:
                                    weight_missing_examples.append([race_id, horse_no, pdf_name, page_no, side, row_y])
                            else:
                                observed_weights[(race_id, horse_no)] = weight
                    payouts = trifecta_payouts(page, side)
                    if payouts:
                        observed_payouts[race_id] = payouts
                    elif len(payout_missing_examples) < 20:
                        payout_missing_examples.append([race_id, pdf_name, page_no, side])
            if progress and pdf_count % 20 == 0:
                print(f"{year}: {pdf_count}/{len(pdf_names)} PDFs", flush=True)

    weight_ref_checked = weight_ref_equal = 0
    weight_ref_mismatch = 0
    for key, value in observed_weights.items():
        refs = expected_weights.get(key, set())
        if not refs:
            continue
        weight_ref_checked += 1
        if any(_same_weight(value, reference) for reference in refs):
            weight_ref_equal += 1
        else:
            weight_ref_mismatch += 1
            if len(weight_mismatch_examples) < 20:
                weight_mismatch_examples.append([key[0], key[1], value, sorted(refs)])

    jockey_checked = jockey_equal = 0
    for key, value in observed_weights.items():
        if key not in jockey_weights:
            continue
        jockey_checked += 1
        jockey_equal += int(float(value) == jockey_weights[key])
        if float(value) != jockey_weights[key] and len(jockey_weight_mismatch_examples) < 20:
            jockey_weight_mismatch_examples.append([key[0], key[1], value, jockey_weights[key]])

    payout_checked = payout_equal = payout_mismatch = 0
    for race_id, extracted in observed_payouts.items():
        if race_id not in patch_payouts:
            continue
        payout_checked += 1
        if sorted(extracted) == sorted(patch_payouts[race_id]):
            payout_equal += 1
        else:
            payout_mismatch += 1
            if len(payout_mismatch_examples) < 20:
                payout_mismatch_examples.append([race_id, extracted, patch_payouts[race_id]])

    return {
        "year": year,
        "pdf_count_with_dirt_results": pdf_count,
        "official_dirt_races": len(races),
        "official_dirt_starters": sum(len(r["rows"]) for r in races),
        "race_side_missing": side_missing,
        "actual_weight_extracted": len(observed_weights),
        "actual_weight_missing": weight_missing,
        "weight_vs_history_checked": weight_ref_checked,
        "weight_vs_history_equal": weight_ref_equal,
        "weight_vs_history_mismatch": weight_ref_mismatch,
        "weight_mismatch_examples": weight_mismatch_examples,
        "weight_missing_examples": weight_missing_examples,
        "weight_vs_official_jockey_db_checked": jockey_checked,
        "weight_vs_official_jockey_db_equal": jockey_equal,
        "weight_vs_official_jockey_db_mismatch_examples": jockey_weight_mismatch_examples,
        "trifecta_payout_extracted_races": len(observed_payouts),
        "payout_vs_patch_checked": payout_checked,
        "payout_vs_patch_equal": payout_equal,
        "payout_vs_patch_mismatch": payout_mismatch,
        "payout_mismatch_examples": payout_mismatch_examples,
        "payout_missing_examples": payout_missing_examples,
        "race_side_missing_examples": race_side_missing_examples[:20],
        "unmatched_official_cache_errors": len(parsed.get("errors", [])),
    }


def compact(value: object) -> str:
    return re.sub(r"\s+", "", norm(value))


def as_float(value: object) -> float | None:
    try:
        result = float(norm(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def time_seconds(value: object) -> float | None:
    text = norm(value)
    match = re.fullmatch(r"(\d{1,2}):(\d{2})\.(\d)", text)
    if match:
        return int(match.group(1)) * 60 + int(match.group(2)) + int(match.group(3)) / 10
    return as_float(text)


def numeric_finish(value: object) -> int | None:
    match = re.fullmatch(r"\s*(\d{1,2})\s*", norm(value))
    return int(match.group(1)) if match else None


def load_jockey_registry() -> tuple[set[str], dict[str, str], dict[tuple[str, int], str], dict]:
    con = readonly(RACE_DB)
    history = con.execute(
        'SELECT race_id,horse_no,jockey,weight_carried,horse_id,horse_name FROM "馬別既存履歴" '
        'WHERE race_scope="JRA"'
    ).fetchall()
    con.close()
    names = {compact(row[2]) for row in history if compact(row[2])}
    history_lookup: dict[tuple[str, int], list[dict]] = defaultdict(list)
    name_birth_ids: dict[tuple[str, int], set[str]] = defaultdict(set)
    for race_id, horse_no, jockey, weight, horse_id, horse_name in history:
        if race_id is None or not str(horse_no or "").isdigit():
            continue
        item = {"jockey": compact(jockey), "weight": as_float(weight), "horse_id": str(horse_id or "")}
        history_lookup[(str(race_id), int(horse_no))].append(item)
        hid = str(horse_id or "")
        if len(hid) >= 4 and hid[:4].isdigit() and compact(horse_name):
            name_birth_ids[(compact(horse_name), int(hid[:4]))].add(hid)

    name_to_id: dict[str, str] = {}
    official_rides: dict[tuple[str, int], str] = {}
    official = {}
    if JOCKEY_DB.exists():
        con = readonly(JOCKEY_DB)
        try:
            roster = con.execute("SELECT jockey_id,name FROM roster WHERE year=2025").fetchall()
            for jid, name in roster:
                key = compact(name)
                if key:
                    names.add(key)
                    name_to_id[key] = str(jid)
                    official[str(jid)] = key
            official_rows = con.execute(
                "SELECT race_id,horse_no,jockey_id FROM rides WHERE year=2025"
            ).fetchall()
            official_rides = {(str(rid), int(no)): str(jid) for rid, no, jid in official_rows}
        finally:
            con.close()
    return names, name_to_id, official_rides, {
        "history_lookup": history_lookup,
        "name_birth_ids": name_birth_ids,
        "official_name_by_id": official,
    }


def rider_key_from_text(text: str, rider_names: set[str], name_to_id: dict[str, str]) -> tuple[str | None, str | None]:
    candidate = compact(text)
    matches = [name for name in rider_names if name and name in candidate]
    if not matches:
        return None, None
    longest = max(len(name) for name in matches)
    selected = sorted({name for name in matches if len(name) == longest})
    if len(selected) != 1:
        return None, None
    name = selected[0]
    return (f"J:{name_to_id[name]}" if name in name_to_id else f"N:{name}"), name


def page_all_glyphs(page) -> list[tuple[float, float, float, str]]:
    out = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                size = round(float(span.get("size", 0)), 2)
                for char in span.get("chars", []):
                    text = norm(char.get("c", ""))
                    if not text:
                        continue
                    x0, y0, _x1, y1 = char["bbox"]
                    out.append((x0, (y0 + y1) / 2, size, text))
    return out


def extract_jockey(glyphs: list[tuple[float, float, float, str]], side: str, row_y: float,
                   rider_names: set[str], name_to_id: dict[str, str]) -> tuple[str | None, str | None]:
    lane = 0.0 if side == "L" else 420.0
    # The PDF's jockey cell follows the large-font carried weight; names may
    # touch the owner column, so identity is resolved against known full names.
    chars = [
        (x, text) for x, cy, _size, text in glyphs
        if lane + 145 <= x < lane + 198 and abs(cy - row_y) <= 3.8
    ]
    return rider_key_from_text("".join(text for _x, text in sorted(chars)), rider_names, name_to_id)


def page_heading_texts(page) -> dict[int, tuple[str, str]]:
    mid = page.rect.width / 2
    heading_blocks: dict[int, tuple[str, float, str]] = {}
    for block in page.get_text("blocks"):
        x0, y0, _x1, _y1, raw, *_ = block
        text = compact(raw)
        if not re.match(r"\d{5}\d{1,2}月\d{1,2}日", text):
            continue
        match = HEADER_RE.search(text)
        race_no = int(match.group(2)) if match else None
        if race_no is None:
            reverse = HEADER_REVERSE.search(text)
            race_no = int(reverse.group(1)) if reverse else None
        if race_no is not None:
            heading_blocks[race_no] = ("L" if x0 < mid else "R", float(y0), text)
    out: dict[int, tuple[str, str]] = {}
    words = page.get_text("words", sort=True)
    y_positions_by_side = {side: horse_y_positions(page, side) for side in ("L", "R")}
    for race_no, (side, start_y, fallback_text) in heading_blocks.items():
        lane_x = 0.0 if side == "L" else 420.0
        first_horse_y = min(y_positions_by_side[side].values(), default=start_y + 1.0)
        before_starters = [word for word in words
                           if lane_x <= (word[0] + word[2]) / 2 < lane_x + 420.0
                           and start_y - 1.0 <= (word[1] + word[3]) / 2 < first_horse_y - 0.5]
        expanded = compact("".join(word[4] for word in sorted(
            before_starters, key=lambda word: ((word[1] + word[3]) / 2, word[0])
        )))
        out[race_no] = (side, expanded or fallback_text)
    return out


def is_maiden_class(heading: str) -> bool:
    text = compact(heading)
    # Open/graded race conditions often say "除未出走馬および未勝利馬";
    # that is an eligibility restriction, not a maiden race title.
    return bool(re.search(r"(?<!除)新馬", text) or re.search(r"未勝利(?!馬)", text))


def finish_combinations(rows: list[dict]) -> list[tuple[int, int, int]]:
    placed = []
    for row in rows:
        finish = numeric_finish(row.get("finish"))
        if finish is not None and finish <= 3:
            placed.append(int(row["horse_no"]))
    return sorted(tuple(sorted(combo)) for combo in itertools.combinations(sorted(set(placed)), 3))


def refresh_payout_evidence(years: list[int], race_objects: dict[str, dict],
                            patch_payouts: dict[str, dict[tuple[int, int, int], int]],
                            annual_audit: list[dict], progress: bool = False) -> None:
    """Re-read only payout rows, repairing older cached payout pairings."""
    audit_by_year = {int(row["year"]): row for row in annual_audit}
    for year in range(min(years + [2017]), max(years) + 1):
        parsed = cache_for_year(year)
        races_by_page: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for race in parsed["races"]:
            races_by_page[(Path(race["pdf"]).name, int(race["page"]))].append(race)
        year_audit = audit_by_year.get(year)
        if year_audit is None:
            continue
        for key in ("payout_races_extracted", "payout_missing", "payout_combo_count_mismatch",
                    "payout_patch_checked", "payout_patch_combo_equal",
                    "payout_patch_amount_multiset_equal", "class_known", "class_unknown",
                    "target_races", "target_starters"):
            year_audit[key] = 0
        year_audit.pop("payout_patch_amount_equal", None)
        parse_errors = parsed.get("errors", [])
        year_audit["auxiliary_pdf_files_ignored"] = sum(
            len(error) > 2 and str(error[2]) == "unrecognized filename" for error in parse_errors
        )
        year_audit["parser_errors"] = len(parse_errors) - year_audit["auxiliary_pdf_files_ignored"]
        archive_path = next(DOWNLOADS.glob(f"*JRA{year}.zip"))
        with zipfile.ZipFile(archive_path) as archive:
            pdf_names = {Path(name).name: name for name in archive.namelist()
                         if name.lower().endswith(".pdf")}
            pages_by_pdf: dict[str, list[tuple[int, list[dict]]]] = defaultdict(list)
            for (pdf_name, page_no), page_races in races_by_page.items():
                pages_by_pdf[pdf_name].append((page_no, page_races))
            for pdf_index, (pdf_name, selected_pages) in enumerate(sorted(pages_by_pdf.items()), start=1):
                if progress and (pdf_index == 1 or pdf_index % 50 == 0 or pdf_index == len(pages_by_pdf)):
                    print(f"{year}: 払戻照合 {pdf_index}/{len(pages_by_pdf)} PDF", flush=True)
                member = pdf_names.get(pdf_name)
                if member is None:
                    continue
                document = pymupdf.open(stream=archive.read(member), filetype="pdf")
                for page_no, page_races in sorted(selected_pages):
                    if page_no < 1 or page_no > len(document):
                        continue
                    page = document[page_no - 1]
                    sides = page_race_sides(page)
                    headings = page_heading_texts(page)
                    for source_race in page_races:
                        race_id = str(source_race["race_id"])
                        race = race_objects.get(race_id)
                        if race is None:
                            continue
                        side = sides.get(int(source_race["race_no"]))
                        if side is None:
                            race["payout_pairs"] = {}
                            race["payout_valid"] = False
                            race["class_known"] = False
                            race["class_text"] = ""
                            race["target"] = False
                            year_audit["class_unknown"] += 1
                            continue
                        heading_side, heading = headings.get(int(source_race["race_no"]), (side, ""))
                        if heading_side != side:
                            heading = ""
                        class_known = bool(heading)
                        target = class_known and not is_maiden_class(heading)
                        race["class_known"] = class_known
                        race["class_text"] = compact(heading)
                        race["target"] = target
                        year_audit["class_known"] += int(class_known)
                        year_audit["class_unknown"] += int(not class_known)
                        year_audit["target_races"] += int(target)
                        year_audit["target_starters"] += len(source_race["rows"]) if target else 0
                        payout_values = trifecta_payouts(page, side)
                        combos = finish_combinations(source_race["rows"])
                        year_audit["payout_races_extracted"] += int(bool(payout_values))
                        year_audit["payout_missing"] += int(not payout_values)
                        year_audit["payout_combo_count_mismatch"] += int(len(combos) != len(payout_values))
                        payout_pairs = ({combo: int(value) for combo, value in zip(combos, payout_values)}
                                        if len(combos) == len(payout_values) else {})
                        payout_valid = bool(payout_pairs) and len(payout_pairs) == len(combos)
                        if race_id in patch_payouts:
                            year_audit["payout_patch_checked"] += 1
                            expected = patch_payouts[race_id]
                            combo_equal = set(expected) == set(combos)
                            amount_equal = sorted(payout_values) == sorted(expected.values())
                            year_audit["payout_patch_combo_equal"] += int(combo_equal)
                            year_audit["payout_patch_amount_multiset_equal"] += int(amount_equal)
                            payout_valid = combo_equal and amount_equal
                            if payout_valid:
                                payout_pairs = expected
                        race["winning_combos"] = combos
                        race["payout_pairs"] = payout_pairs if payout_valid else {}
                        race["payout_valid"] = payout_valid
                document.close()


def load_patch_payout_pairs() -> dict[str, dict[tuple[int, int, int], int]]:
    con = readonly(RACE_DB)
    out: dict[str, dict[tuple[int, int, int], int]] = defaultdict(dict)
    for race_id, payload in con.execute("SELECT race_id,payload_json FROM jra_patch_payout"):
        try:
            entries = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            continue
        for entry in entries:
            if compact(entry.get("券種")) != "3連複":
                continue
            combo_text = unicodedata.normalize("NFKC", str(entry.get("組合せ原文") or ""))
            payout_text = unicodedata.normalize("NFKC", str(entry.get("払戻原文") or ""))
            combo_nums = [int(x) for x in re.findall(r"\d+", combo_text)]
            amount_nums = [int(re.sub(r"円$", "", x).replace(",", "").replace("，", ""))
                           for x in re.findall(r"[0-9][0-9,，]*円", payout_text)]
            if len(combo_nums) == 3 and len(amount_nums) == 1:
                out[str(race_id)][tuple(sorted(combo_nums))] = amount_nums[0]
    con.close()
    return dict(out)


def load_turf_history(metadata: dict, rider_names: set[str], name_to_id: dict[str, str]) -> list[dict]:
    con = readonly(RACE_DB)
    rows = con.execute(
        'SELECT horse_id,horse_name,race_id,date,venue,field_size,finish,jockey,weight_carried,'
        'distance_m,going,time,horse_no FROM "馬別既存履歴" '
        'WHERE race_scope="JRA" AND surface="芝" AND date IS NOT NULL'
    ).fetchall()
    con.close()
    out = []
    seen = set()
    for (horse_id, horse_name, race_id, date_text, venue, field_size, finish, jockey,
         weight, distance, going, seconds, horse_no) in rows:
        if not race_id or not date_text or not str(horse_no or "").isdigit():
            continue
        key = (str(race_id), int(horse_no))
        if key in seen:
            continue
        seen.add(key)
        hid = str(horse_id or "")
        if not hid:
            continue
        rider, rider_name = rider_key_from_text(str(jockey or ""), rider_names, name_to_id)
        idx = numeric_finish(finish)
        sec = time_seconds(seconds)
        out.append({
            "date": str(date_text)[:10], "year": int(str(date_text)[:4]), "race_id": str(race_id),
            "horse_no": int(horse_no), "horse_id": hid, "horse_name": str(horse_name or ""),
            "venue": compact(venue), "distance": int(as_float(distance) or 0), "going": compact(going),
            "surface": "芝", "seconds": sec, "finish": idx, "field_size": int(as_float(field_size) or 0),
            "weight": as_float(weight), "jockey_key": rider, "jockey_name": rider_name,
            "status": "finished" if idx is not None and sec is not None else "unknown",
            "pdf": None, "page": None,
        })
    return out


def load_legacy_pre2017(metadata: dict, rider_names: set[str], name_to_id: dict[str, str]) -> list[dict]:
    con = readonly(RACE_DB)
    rows = con.execute(
        'SELECT horse_id,horse_name,race_id,date,venue,field_size,finish,jockey,weight_carried,'
        'distance_m,going,time,horse_no,surface FROM "馬別既存履歴" '
        'WHERE race_scope="JRA" AND date < "2017-01-01" AND surface IN ("ダート","ダ")'
    ).fetchall()
    con.close()
    out = []
    seen = set()
    for (horse_id, horse_name, race_id, date_text, venue, field_size, finish, jockey,
         weight, distance, going, seconds, horse_no, surface) in rows:
        if not race_id or not date_text or not str(horse_no or "").isdigit():
            continue
        surface_key = compact(surface)
        if surface_key not in {"芝", "ダート", "ダ"}:
            continue
        key = (str(race_id), int(horse_no), surface_key)
        if key in seen:
            continue
        seen.add(key)
        hid = str(horse_id or "")
        if not hid:
            continue
        rank = numeric_finish(finish)
        sec = time_seconds(seconds)
        rider, rider_name = rider_key_from_text(str(jockey or ""), rider_names, name_to_id)
        out.append({
            "date": str(date_text)[:10], "year": int(str(date_text)[:4]), "race_id": str(race_id),
            "horse_no": int(horse_no), "horse_id": hid, "horse_name": str(horse_name or ""),
            "venue": compact(venue), "distance": int(as_float(distance) or 0), "going": compact(going),
            "surface": "芝" if surface_key == "芝" else "ダート", "seconds": sec,
            "finish": rank, "field_size": int(as_float(field_size) or 0), "weight": as_float(weight),
            "jockey_key": rider, "jockey_name": rider_name,
            "status": "finished" if rank is not None and sec is not None else "unknown",
            "pdf": None, "page": None,
        })
    return out


def load_course_geometry() -> dict[str, dict]:
    con = readonly(RACE_DB)
    rows = con.execute(
        "SELECT venue,direction,lap_m,straight_m,elevation_m FROM course_specs_raw"
    ).fetchall()
    con.close()
    return {compact(v): {"direction": compact(d), "lap": float(lap), "straight": float(straight),
                        "elevation": float(elevation)} for v, d, lap, straight, elevation in rows}


def extraction_input_signature(years: list[int]) -> dict:
    signature = {}
    for year in range(min(years + [2017]), max(years) + 1):
        zip_path = next(DOWNLOADS.glob(f"*JRA{year}.zip"))
        parsed_path = CACHE_DIR / f"jra_{year}_parsed.json"
        signature[str(year)] = {
            "zip_name": zip_path.name, "zip_size": zip_path.stat().st_size,
            "zip_mtime_ns": zip_path.stat().st_mtime_ns,
            "parsed_size": parsed_path.stat().st_size, "parsed_mtime_ns": parsed_path.stat().st_mtime_ns,
        }
    return signature


def write_extraction_cache(path: Path, signature: dict, rows: list[dict], audit: list[dict],
                           races: dict[str, dict]) -> None:
    serial_races = {}
    for race_id, race in races.items():
        value = dict(race)
        value["payout_pairs"] = [[list(combo), int(amount)] for combo, amount in race["payout_pairs"].items()]
        value["winning_combos"] = [list(combo) for combo in race["winning_combos"]]
        serial_races[race_id] = value
    serial_rows = []
    for row in rows:
        value = dict(row)
        value.pop("payout_pairs", None)
        value.pop("winning_combos", None)
        serial_rows.append(value)
    payload = {"signature": signature, "rows": serial_rows, "audit": audit, "races": serial_races}
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, separators=(",", ":"))


def read_extraction_cache(path: Path, signature: dict) -> tuple[list[dict], list[dict], dict[str, dict]] | None:
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None
    if payload.get("signature") != signature:
        return None
    races = payload.get("races", {})
    for race in races.values():
        race["payout_pairs"] = {tuple(int(n) for n in combo): int(amount)
                                for combo, amount in race.get("payout_pairs", [])}
        race["winning_combos"] = [tuple(int(n) for n in combo) for combo in race.get("winning_combos", [])]
    return payload.get("rows", []), payload.get("audit", []), races


def load_dirt_pdf_year(year: int, rider_names: set[str], name_to_id: dict[str, str],
                       metadata: dict, patch_payouts: dict) -> tuple[list[dict], dict, dict]:
    parsed = cache_for_year(year)
    races = parsed["races"]
    archive_path = next(DOWNLOADS.glob(f"*JRA{year}.zip"))
    races_by_page: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for race in races:
        races_by_page[(Path(race["pdf"]).name, int(race["page"]))].append(race)
    hist_lookup = metadata["history_lookup"]
    name_birth_ids = metadata["name_birth_ids"]
    official_names = metadata["official_name_by_id"]
    year_rows = []
    parse_errors = parsed.get("errors", [])
    auxiliary_pdf_files_ignored = sum(
        len(error) > 2 and str(error[2]) == "unrecognized filename" for error in parse_errors
    )
    audit = {
        "year": year, "pdf_races": len(races), "pdf_starters": sum(len(r["rows"]) for r in races),
        "pdf_weight_rows": 0, "weight_missing": 0, "weight_db_checked": 0, "weight_db_equal": 0,
        "weight_db_mismatch": 0, "jockey_rows_matched": 0, "jockey_missing": 0,
        "official_2025_jockey_checked": 0, "official_2025_jockey_equal": 0,
        "payout_races_extracted": 0, "payout_missing": 0, "payout_combo_count_mismatch": 0,
        "payout_patch_checked": 0, "payout_patch_combo_equal": 0,
        "payout_patch_amount_multiset_equal": 0,
        "class_known": 0, "class_unknown": 0, "target_races": 0, "target_starters": 0,
        "parser_errors": len(parse_errors) - auxiliary_pdf_files_ignored,
        "auxiliary_pdf_files_ignored": auxiliary_pdf_files_ignored, "race_side_missing": 0,
    }
    with zipfile.ZipFile(archive_path) as archive:
        pdf_names = {Path(name).name: name for name in archive.namelist() if name.lower().endswith(".pdf")}
        pages_by_pdf: dict[str, list[tuple[int, list[dict]]]] = defaultdict(list)
        for (pdf_name, page_no), page_races in races_by_page.items():
            pages_by_pdf[pdf_name].append((page_no, page_races))
        for pdf_name, selected_pages in sorted(pages_by_pdf.items()):
            member = pdf_names.get(pdf_name)
            if member is None:
                audit["race_side_missing"] += sum(len(page_races) for _page, page_races in selected_pages)
                continue
            document = pymupdf.open(stream=archive.read(member), filetype="pdf")
            for page_no, page_races in sorted(selected_pages):
                if page_no < 1 or page_no > len(document):
                    audit["race_side_missing"] += len(page_races)
                    continue
                page = document[page_no - 1]
                headings = page_heading_texts(page)
                sides = page_race_sides(page)
                all_glyphs = page_all_glyphs(page)
                for race in page_races:
                    race_id = str(race["race_id"])
                    race_no = int(race["race_no"])
                    side = sides.get(race_no)
                    if side is None:
                        audit["race_side_missing"] += 1
                        continue
                    heading_side, heading = headings.get(race_no, (side, ""))
                    if heading_side != side:
                        audit["race_side_missing"] += 1
                        continue
                    heading_norm = compact(heading)
                    is_maiden = is_maiden_class(heading_norm)
                    class_known = bool(heading_norm)
                    audit["class_known"] += int(class_known)
                    audit["class_unknown"] += int(not class_known)
                    target = class_known and not is_maiden
                    if target:
                        audit["target_races"] += 1
                        audit["target_starters"] += len(race["rows"])
                    row_y = horse_y_positions(page, side)
                    weight_map = {}
                    jockey_map = {}
                    for row in race["rows"]:
                        no = int(row["horse_no"])
                        y = row_y.get(no)
                        weight = actual_carried_weight(all_glyphs, side, y) if y is not None else None
                        rider_key, rider_name = (extract_jockey(all_glyphs, side, y, rider_names, name_to_id)
                                                 if y is not None else (None, None))
                        ref_rows = hist_lookup.get((race_id, no), [])
                        if rider_key is None:
                            fallback = next((compact(ref.get("jockey")) for ref in ref_rows if ref.get("jockey")), None)
                            rider_key, rider_name = rider_key_from_text(fallback or "", rider_names, name_to_id)
                        pdf_or_history_name = rider_name
                        official_jockey_id = metadata["official_rides"].get((race_id, no)) if year == 2025 else None
                        if official_jockey_id and str(official_jockey_id) in official_names:
                            # The complete official ride table is the identity
                            # authority for 2025; PDF text remains independently
                            # compared below as an audit.
                            rider_key = f"J:{official_jockey_id}"
                            rider_name = official_names[str(official_jockey_id)]
                        if weight is None:
                            weight = next((ref.get("weight") for ref in ref_rows if ref.get("weight") is not None), None)
                            row["weight_source"] = "db_fallback" if weight is not None else "missing"
                        else:
                            row["weight_source"] = "pdf_actual"
                        row["weight"] = weight
                        row["jockey_key"] = rider_key
                        row["jockey_name"] = rider_name
                        row["jockey_source"] = "pdf_name" if rider_name else ("db_name" if rider_key else "missing")
                        if weight is None:
                            audit["weight_missing"] += 1
                        else:
                            audit["pdf_weight_rows"] += int(row["weight_source"] == "pdf_actual")
                        if rider_key:
                            audit["jockey_rows_matched"] += 1
                        else:
                            audit["jockey_missing"] += 1
                        ref_weights = {as_float(ref.get("weight")) for ref in ref_rows if ref.get("weight") is not None}
                        if weight is not None and ref_weights:
                            audit["weight_db_checked"] += 1
                            if float(weight) in ref_weights:
                                audit["weight_db_equal"] += 1
                            else:
                                audit["weight_db_mismatch"] += 1
                        if year == 2025 and official_jockey_id:
                            jid = official_jockey_id
                            expected = official_names.get(jid)
                            if expected:
                                audit["official_2025_jockey_checked"] += 1
                                audit["official_2025_jockey_equal"] += int(compact(pdf_or_history_name) == expected)
                        age = int(row["age"]) if row.get("age") is not None else None
                        birth_year = year - age if age is not None else None
                        candidates = name_birth_ids.get((compact(row.get("horse_name")), birth_year), set()) if birth_year else set()
                        if len(candidates) == 1:
                            horse_id = next(iter(candidates))
                        elif birth_year is not None:
                            horse_id = f"HNAME:{compact(row.get('horse_name'))}:{birth_year}"
                        else:
                            horse_id = f"UNKNOWN:{race_id}:{no}"
                        year_rows.append({
                            "date": str(race["date"]), "year": year, "race_id": race_id, "race_no": race_no,
                            "venue": compact(race["venue"]), "distance": int(race["distance"]),
                            "going": compact(race["going"]), "surface": "ダート", "field_size": int(race["field_size"]),
                            "horse_no": no, "horse_id": horse_id, "horse_name": str(row.get("horse_name") or ""),
                            "sex": compact(row.get("sex")), "age": age, "finish": numeric_finish(row.get("finish")),
                            "seconds": as_float(row.get("seconds")), "status": str(row.get("status") or "unknown"),
                            "weight": weight, "weight_source": row["weight_source"], "jockey_key": rider_key,
                            "jockey_name": rider_name, "jockey_source": row["jockey_source"],
                            "target": target, "class_known": class_known, "class_text": heading_norm,
                            "pdf": str(race["pdf"]), "page": int(race["page"]),
                        })
                    payout_values = trifecta_payouts(page, side)
                    combos = finish_combinations(race["rows"])
                    if payout_values:
                        audit["payout_races_extracted"] += 1
                    else:
                        audit["payout_missing"] += 1
                    if len(combos) != len(payout_values):
                        audit["payout_combo_count_mismatch"] += 1
                    payout_pairs = {combo: int(value) for combo, value in zip(combos, payout_values)} if len(combos) == len(payout_values) else {}
                    payout_valid = bool(payout_pairs) and len(payout_pairs) == len(combos)
                    if race_id in patch_payouts:
                        audit["payout_patch_checked"] += 1
                        expected_pairs = patch_payouts[race_id]
                        combo_equal = set(expected_pairs) == set(combos)
                        # The PDF prints dead-heat payouts in row order; the
                        # race DB retains the official combination-to-amount
                        # mapping.  Compare payout multisets, then use the
                        # explicit DB mapping rather than guessing row pairing.
                        amount_equal = sorted(payout_values) == sorted(expected_pairs.values())
                        audit["payout_patch_combo_equal"] += int(combo_equal)
                        audit["payout_patch_amount_multiset_equal"] += int(amount_equal)
                        payout_valid = combo_equal and amount_equal
                        if payout_valid:
                            payout_pairs = expected_pairs
                    race["_class_known"] = class_known
                    race["_class_text"] = heading_norm
                    race["_target"] = target
                    race["_payout_pairs"] = payout_pairs if payout_valid else {}
                    race["_combo_count"] = len(combos)
                    race["_payout_count"] = len(payout_values)
                    race["_payout_valid"] = payout_valid
                    race["_winning_combos"] = combos
    # Keep race objects only for payout evaluation; runner history uses the flat, official rows.
    race_lookup = {str(r["race_id"]): r for r in races}
    for row in year_rows:
        race = race_lookup[row["race_id"]]
        row["winner_time"] = as_float(race.get("best_time"))
        row["payout_pairs"] = race.get("_payout_pairs", {})
        row["payout_valid"] = bool(race.get("_payout_valid"))
        row["winning_combos"] = race.get("_winning_combos", [])
    race_meta = {}
    for race in races:
        race_id = str(race["race_id"])
        race_meta[race_id] = {
            "date": str(race["date"]), "year": year, "race_id": race_id,
            "race_no": int(race["race_no"]), "venue": compact(race["venue"]),
            "distance": int(race["distance"]), "going": compact(race["going"]),
            "field_size": int(race["field_size"]), "target": bool(race.get("_target")),
            "class_known": bool(race.get("_class_known")), "class_text": race.get("_class_text", ""),
            "best_time": as_float(race.get("best_time")),
            "payout_pairs": race.get("_payout_pairs", {}),
            "payout_valid": bool(race.get("_payout_valid")),
            "winning_combos": race.get("_winning_combos", []),
        }
    return year_rows, audit, race_meta


def course_pair_features(prior: dict, target: dict, geometry: dict) -> list[float]:
    same_venue = float(prior["venue"] == target["venue"])
    same_distance = float(prior["distance"] == target["distance"])
    same_going = float(prior["going"] == target["going"])
    p = geometry.get(prior["venue"], {})
    t = geometry.get(target["venue"], {})
    has_geometry = bool(p and t)
    same_direction = float(p.get("direction") == t.get("direction")) if has_geometry else 0.0
    shape_distance = 4.0 if not has_geometry else math.sqrt(
        (1.0 - same_direction) ** 2
        + math.log(max(p.get("lap", 1.0), 1.0) / max(t.get("lap", 1.0), 1.0)) ** 2
        + ((p.get("straight", 0.0) - t.get("straight", 0.0)) / 300.0) ** 2
        + ((p.get("elevation", 0.0) - t.get("elevation", 0.0)) / 10.0) ** 2
    )
    dist_ratio = abs(math.log(max(prior["distance"], 1) / max(target["distance"], 1)))
    days = max((date.fromisoformat(target["date"]) - date.fromisoformat(prior["date"])).days, 0)
    dist_sim = math.exp(-3.0 * dist_ratio)
    shape_sim = math.exp(-shape_distance)
    exact = same_venue * same_distance * same_going
    return [
        same_venue, same_distance, same_going, same_direction, shape_distance, dist_ratio,
        exact, same_venue * dist_sim, same_venue * same_going,
        shape_sim * dist_sim, shape_sim * same_going, same_direction * dist_sim,
        math.log1p(days), math.log1p(days) * exact,
    ]


PAIR_FEATURE_NAMES = [
    "same_venue", "same_distance", "same_going", "same_direction", "joint_shape_distance",
    "distance_ratio", "exact_venue_distance_going", "venue_distance_joint", "venue_going_joint",
    "shape_distance_joint", "shape_going_joint", "direction_distance_joint", "log_days",
    "log_days_x_exact_condition",
]


def build_pair_training_rows(horse_runs: dict[str, list[dict]], geometry: dict) -> tuple[list[list[float]], list[float], list[int]]:
    xs: list[list[float]] = []
    ys: list[float] = []
    years: list[int] = []
    lags = (1, 2, 4, 8)
    for runs in horse_runs.values():
        dirt = [r for r in sorted(runs, key=lambda x: x["date"]) if r["surface"] == "ダート" and r.get("speed_index") is not None]
        for i, current in enumerate(dirt):
            for lag in lags:
                if i < lag:
                    continue
                prior = dirt[i - lag]
                if prior["date"] >= current["date"]:
                    continue
                xs.append(course_pair_features(prior, current, geometry))
                ys.append(abs(float(current["speed_index"]) - float(prior["speed_index"])))
                years.append(int(current["year"]))
    return xs, ys, years


def fit_kernel_model(xs: list[list[float]], ys: list[float], years: list[int], cutoff_year: int) -> dict:
    import numpy as np
    indices = [i for i, year in enumerate(years) if year < cutoff_year]
    if len(indices) < 25:
        return {"trained": False, "n": len(indices), "scale": 10.0}
    x = np.asarray([xs[i] for i in indices], dtype=float)
    y_abs = np.asarray([ys[i] for i in indices], dtype=float)
    y = np.log1p(y_abs)
    mean = x.mean(axis=0)
    std = x.std(axis=0)
    std[std < 1e-8] = 1.0
    z = (x - mean) / std
    design = np.column_stack([np.ones(len(z)), z])
    penalty = np.eye(design.shape[1]) * 8.0
    penalty[0, 0] = 1e-8
    beta = np.linalg.solve(design.T @ design + penalty, design.T @ y)
    residual_median = float(np.median(y_abs))
    return {"trained": True, "n": len(indices), "mean": mean, "std": std,
            "beta": beta, "scale": max(residual_median, 1.0)}


def predicted_run_error(prior: dict, target: dict, kernel: dict, geometry: dict) -> float:
    import numpy as np
    if not kernel.get("trained"):
        days = max((date.fromisoformat(target["date"]) - date.fromisoformat(prior["date"])).days, 0)
        return 8.0 + math.log1p(days) * 1.2
    x = np.asarray(course_pair_features(prior, target, geometry), dtype=float)
    z = (x - kernel["mean"]) / kernel["std"]
    log_error = float(kernel["beta"][0] + z @ kernel["beta"][1:])
    return max(0.0, math.expm1(min(log_error, 5.0)))


def weighted_quantile(values: list[float], weights: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(zip(values, weights), key=lambda item: item[0])
    total = sum(max(weight, 0.0) for _value, weight in ordered)
    if total <= 0:
        return None
    cutoff = q * total
    running = 0.0
    for value, weight in ordered:
        running += max(weight, 0.0)
        if running >= cutoff:
            return float(value)
    return float(ordered[-1][0])


def build_rider_history(dirt_rows: list[dict], horse_runs: dict[str, list[dict]],
                        kernel_models: dict[int, dict], geometry: dict) -> tuple[dict, dict, dict]:
    rider_history: dict[str, list[dict]] = defaultdict(list)
    horse_rider_history: dict[tuple[str, str], list[dict]] = defaultdict(list)
    # Build a jockey value-added signal within complete JRA dirt fields.  Each
    # horse's expected placement is ranked from its own earlier, condition-
    # weighted dirt speed median; the residual is actual placement minus that
    # pre-race expectation.
    # This avoids treating raw top-three rates as jockey skill when they mostly
    # reflect the quality of mounts.  The jockey's residual still enters the
    # same later model as horse ability and carried-weight deltas.
    grouped: dict[str, list[dict]] = defaultdict(list)
    seen: set[tuple[str, int]] = set()
    coverage = {"complete_dirt_races": 0, "races_with_skill_reference": 0,
                "rows_with_prior_skill": 0, "residual_rows": 0}
    for row in dirt_rows:
        identity = (str(row.get("race_id") or ""), int(row.get("horse_no") or 0))
        if identity in seen:
            continue
        seen.add(identity)
        grouped[identity[0]].append(row)
    for race_rows in grouped.values():
        if not race_rows or len(race_rows) != max(int(race_rows[0].get("field_size") or 0), 0):
            continue
        coverage["complete_dirt_races"] += 1
        ranked = []
        for row in race_rows:
            prior = [r for r in horse_runs.get(row["horse_id"], [])
                     if r["date"] < row["date"] and r.get("surface") == "ダート"
                     and r.get("speed_index") is not None]
            kernel = kernel_models.get(int(row["year"]), {"trained": False, "scale": 10.0})
            prior_values = [float(r["speed_index"]) for r in prior]
            prior_weights = [math.exp(-predicted_run_error(r, row, kernel, geometry) /
                                      max(kernel.get("scale", 10.0), 1.0)) for r in prior]
            skill = weighted_quantile(prior_values, prior_weights, 0.50) if prior else None
            ranked.append((row, skill))
        known = [skill for _row, skill in ranked if skill is not None]
        if len(known) < 4:
            continue
        coverage["races_with_skill_reference"] += 1
        field_mid = statistics.median(known)
        # A runner without a prior index gets the field median, so lack of horse
        # evidence does not manufacture an advantage or disadvantage for its rider.
        scored = [(row, field_mid if skill is None else float(skill)) for row, skill in ranked]
        score_values = [score for _row, score in scored]
        for row, _skill in ranked:
            coverage["rows_with_prior_skill"] += int(_skill is not None)
        for row, score in scored:
            key = row.get("jockey_key")
            rank = row.get("finish")
            if not key or rank is None:
                continue
            n = len(scored)
            lower = sum(value > score for value in score_values)
            equal = sum(value == score for value in score_values)
            expected_pct = 1.0 - (lower + (equal - 1) / 2.0) / max(n - 1, 1)
            actual_pct = max(0.0, min(1.0, 1.0 - (int(rank) - 1) / max(n - 1, 1)))
            item = {"date": row["date"], "venue": row["venue"], "distance": row["distance"],
                    "going": row["going"], "horse_id": row["horse_id"],
                    "finish_pct": actual_pct, "top3": int(int(rank) <= 3),
                    "value_added": actual_pct - expected_pct}
            rider_history[key].append(item)
            horse_rider_history[(key, row["horse_id"])].append(item)
            coverage["residual_rows"] += 1
    for records in rider_history.values():
        records.sort(key=lambda x: x["date"])
    for records in horse_rider_history.values():
        records.sort(key=lambda x: x["date"])
    return rider_history, horse_rider_history, coverage


def series_before(records: list[dict], target_date: str) -> list[dict]:
    if not records:
        return []
    dates = [row["date"] for row in records]
    return records[:bisect.bisect_left(dates, target_date)]


def mean_or_none(values: list[float]) -> float | None:
    return float(sum(values) / len(values)) if values else None


def make_runner_features(row: dict, race_rows: list[dict], horse_runs: dict[str, list[dict]],
                         rider_history: dict, horse_rider_history: dict, kernel: dict,
                         geometry: dict) -> dict:
    target_date = row["date"]
    hid = row["horse_id"]
    all_horse = [r for r in horse_runs.get(hid, []) if r["date"] < target_date]
    dirt = [r for r in all_horse if r["surface"] == "ダート" and r.get("speed_index") is not None]
    turf = [r for r in all_horse if r["surface"] == "芝" and r.get("speed_index") is not None]
    values, weights, exact_values = [], [], []
    latest_days = None
    for prior in dirt:
        error = predicted_run_error(prior, row, kernel, geometry)
        weight = math.exp(-error / max(kernel.get("scale", 10.0), 1.0))
        values.append(float(prior["speed_index"]))
        weights.append(weight)
        if prior["venue"] == row["venue"] and prior["distance"] == row["distance"] and prior["going"] == row["going"]:
            exact_values.append(float(prior["speed_index"]))
        days = (date.fromisoformat(target_date) - date.fromisoformat(prior["date"])).days
        latest_days = days if latest_days is None else min(latest_days, days)
    dirt_median = weighted_quantile(values, weights, 0.50)
    dirt_q75 = weighted_quantile(values, weights, 0.75)
    dirt_q25 = weighted_quantile(values, weights, 0.25)
    recent_vals, recent_weights, prior_vals = [], [], []
    for prior, weight in zip(dirt, weights):
        days = (date.fromisoformat(target_date) - date.fromisoformat(prior["date"])).days
        if days <= 365:
            recent_vals.append(float(prior["speed_index"]))
            recent_weights.append(weight)
        elif days <= 730:
            prior_vals.append(float(prior["speed_index"]))
    recent_median = weighted_quantile(recent_vals, recent_weights, 0.50)
    previous_median = weighted_quantile(prior_vals, [1.0] * len(prior_vals), 0.50)
    weight_values = [float(r["weight"]) for r in all_horse if r.get("weight") is not None and r["surface"] == "ダート"]
    last_weight_run = next((r for r in reversed(all_horse) if r["surface"] == "ダート" and r.get("weight") is not None), None)
    field_weights = [float(r["weight"]) for r in race_rows if r.get("weight") is not None]
    field_median = weighted_quantile(field_weights, [1.0] * len(field_weights), 0.5)
    turf_3yr = [r for r in turf if (date.fromisoformat(target_date) - date.fromisoformat(r["date"])).days <= 1095]
    turf_vals = [float(r["speed_index"]) for r in turf_3yr]

    rider_key = row.get("jockey_key")
    riders = series_before(rider_history.get(rider_key, []) if rider_key else [], target_date)
    past_365 = [r for r in riders if (date.fromisoformat(target_date) - date.fromisoformat(r["date"])).days <= 365]
    exact_rider = [r for r in riders if r["venue"] == row["venue"] and r["distance"] == row["distance"] and r["going"] == row["going"]]
    combo = series_before(horse_rider_history.get((rider_key, hid), []) if rider_key else [], target_date)
    same_day_excluded = True
    _ = same_day_excluded
    return {
        "dirt_wmedian": dirt_median, "dirt_wq25": dirt_q25, "dirt_wq75": dirt_q75,
        "dirt_recent_wmedian": recent_median, "dirt_previous_365_730_median": previous_median,
        "dirt_trend_365_vs_730": None if recent_median is None or previous_median is None else recent_median - previous_median,
        "dirt_peak_exact_condition": max(exact_values) if exact_values else None,
        "dirt_exact_condition_count": len(exact_values), "dirt_speed_count": len(dirt),
        "dirt_effective_count": (sum(weights) ** 2 / sum(w * w for w in weights)) if weights and sum(w * w for w in weights) else 0.0,
        "dirt_latest_days": latest_days,
        "turf_recent_median_3yr": weighted_quantile(turf_vals, [1.0] * len(turf_vals), 0.5),
        "turf_best_3yr": max(turf_vals) if turf_vals else None, "turf_speed_count_3yr": len(turf_3yr),
        "turf_latest_days": min(((date.fromisoformat(target_date) - date.fromisoformat(r["date"])).days for r in turf), default=None),
        "age": row.get("age"), "is_female": int(row.get("sex") == "牝"),
        "is_gelding": int(row.get("sex") in {"セ", "騸"}),
        "current_weight": row.get("weight"),
        "weight_vs_field_median": None if row.get("weight") is None or field_median is None else float(row["weight"]) - field_median,
        "weight_vs_last_dirt": None if row.get("weight") is None or last_weight_run is None else float(row["weight"]) - float(last_weight_run["weight"]),
        "weight_vs_past_dirt_median": None if row.get("weight") is None or not weight_values else float(row["weight"]) - statistics.median(weight_values),
        "rider_value_added_all": mean_or_none([r["value_added"] for r in riders]),
        "rider_residual_count_all": len(riders),
        "rider_value_added_365": mean_or_none([r["value_added"] for r in past_365]),
        "rider_residual_count_365": len(past_365),
        "rider_value_added_exact_condition": mean_or_none([r["value_added"] for r in exact_rider]),
        "rider_residual_count_exact_condition": len(exact_rider),
        "horse_rider_value_added": mean_or_none([r["value_added"] for r in combo]),
        "horse_rider_residual_count": len(combo),
        "rider_finish_pct_all": mean_or_none([r["finish_pct"] for r in riders]),
        "rider_top3_rate_all": mean_or_none([r["top3"] for r in riders]), "rider_count_all": len(riders),
        "rider_finish_pct_365": mean_or_none([r["finish_pct"] for r in past_365]),
        "rider_top3_rate_365": mean_or_none([r["top3"] for r in past_365]), "rider_count_365": len(past_365),
        "rider_finish_pct_exact_condition": mean_or_none([r["finish_pct"] for r in exact_rider]),
        "rider_top3_rate_exact_condition": mean_or_none([r["top3"] for r in exact_rider]),
        "rider_count_exact_condition": len(exact_rider),
        "horse_rider_finish_pct_all": mean_or_none([r["finish_pct"] for r in combo]),
        "horse_rider_top3_rate_all": mean_or_none([r["top3"] for r in combo]), "horse_rider_count_all": len(combo),
        "jockey_known": int(bool(rider_key)),
    }


HORSE_FEATURES = [
    "dirt_wmedian", "dirt_wq25", "dirt_wq75", "dirt_recent_wmedian", "dirt_previous_365_730_median",
    "dirt_trend_365_vs_730", "dirt_peak_exact_condition", "dirt_exact_condition_count", "dirt_speed_count",
    "dirt_effective_count", "dirt_latest_days", "turf_recent_median_3yr", "turf_best_3yr",
    "turf_speed_count_3yr", "turf_latest_days", "age", "is_female", "is_gelding",
]
WEIGHT_FEATURES = ["current_weight", "weight_vs_field_median", "weight_vs_last_dirt", "weight_vs_past_dirt_median"]
RAW_JOCKEY_FEATURES = [
    "rider_finish_pct_all", "rider_top3_rate_all", "rider_count_all", "rider_finish_pct_365",
    "rider_top3_rate_365", "rider_count_365", "rider_finish_pct_exact_condition",
    "rider_top3_rate_exact_condition", "rider_count_exact_condition", "horse_rider_finish_pct_all",
    "horse_rider_top3_rate_all", "horse_rider_count_all", "jockey_known",
]
RESIDUAL_JOCKEY_FEATURES = [
    "rider_value_added_all", "rider_residual_count_all",
    "rider_value_added_365", "rider_residual_count_365",
    "rider_value_added_exact_condition", "rider_residual_count_exact_condition",
    "horse_rider_value_added", "horse_rider_residual_count", "jockey_known",
]
WEIGHT_DELTA_FEATURES = ["weight_vs_last_dirt", "weight_vs_past_dirt_median"]
MODEL_VARIANTS = {
    "馬能力のみ": HORSE_FEATURES,
    "馬能力＋実斤量": HORSE_FEATURES + WEIGHT_FEATURES,
    "馬能力＋騎手（生率・比較用）": HORSE_FEATURES + RAW_JOCKEY_FEATURES,
    "統合・生率（比較用）": HORSE_FEATURES + WEIGHT_FEATURES + RAW_JOCKEY_FEATURES,
    "統合・騎手価値追加＋実斤量差": HORSE_FEATURES + WEIGHT_DELTA_FEATURES + RESIDUAL_JOCKEY_FEATURES,
}


def encode_features(rows: list[dict], feature_names: list[str], fit_state: dict | None = None):
    import numpy as np
    x = np.asarray([[as_float(row.get(name)) if as_float(row.get(name)) is not None else np.nan
                     for name in feature_names] for row in rows], dtype=float)
    if fit_state is None:
        med = np.zeros(x.shape[1], dtype=float)
        std = np.ones(x.shape[1], dtype=float)
        for i in range(x.shape[1]):
            observed = x[np.isfinite(x[:, i]), i]
            if len(observed):
                med[i] = float(np.median(observed))
                sd = float(np.std(observed))
                std[i] = sd if sd > 1e-9 else 1.0
        fit_state = {"median": med, "std": std}
    missing = ~np.isfinite(x)
    x[missing] = np.take(fit_state["median"], np.where(missing)[1])
    z = (x - fit_state["median"]) / fit_state["std"]
    return np.column_stack([z, missing.astype(float)]), fit_state


def fit_logistic(rows: list[dict], feature_names: list[str], ridge: float = 2.0) -> dict:
    import numpy as np
    x, state = encode_features(rows, feature_names)
    y = np.asarray([int(row["label_top3"]) for row in rows], dtype=float)
    sample_weight = np.asarray([1.0 / max(int(row["field_size"]), 1) for row in rows], dtype=float)
    design = np.column_stack([np.ones(len(x)), x])
    beta = np.zeros(design.shape[1], dtype=float)
    penalty = np.eye(design.shape[1], dtype=float) * ridge
    penalty[0, 0] = 1e-8
    for _ in range(80):
        z = np.clip(design @ beta, -30.0, 30.0)
        p = 1.0 / (1.0 + np.exp(-z))
        grad = design.T @ (sample_weight * (p - y)) + penalty @ beta
        curvature = sample_weight * p * (1.0 - p)
        hessian = (design.T * curvature) @ design + penalty
        try:
            step = np.linalg.solve(hessian, grad)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(hessian, grad, rcond=None)[0]
        beta -= step
        if float(np.max(np.abs(step))) < 1e-7:
            break
    return {"beta": beta, "state": state, "feature_names": feature_names,
            "iterations": _ + 1, "train_rows": len(rows)}


def predict_logistic(model: dict, rows: list[dict]) -> list[float]:
    import numpy as np
    x, _ = encode_features(rows, model["feature_names"], model["state"])
    design = np.column_stack([np.ones(len(x)), x])
    return (design @ model["beta"]).astype(float).tolist()


def summarize_boxes(scores_by_race: dict[str, dict], races_by_id: dict[str, dict],
                    runner_info_by_race: dict[str, dict] | None = None) -> dict:
    stake = paid = hits = evaluated = 0
    race_details = []
    for race_id, scores in scores_by_race.items():
        race = races_by_id[race_id]
        ordered = sorted(scores.items(), key=lambda item: (-item[1], int(item[0])))
        selected = [int(no) for no, _score in ordered[:4]]
        if len(selected) < 4:
            continue
        selected_set = set(selected)
        tickets = [list(combo) for combo in itertools.combinations(sorted(selected), 3)]
        payout_valid = bool(race.get("payout_valid"))
        race_paid = (sum(amount for combo, amount in race["payout_pairs"].items()
                         if set(combo).issubset(selected_set)) if payout_valid else None)
        if payout_valid:
            evaluated += 1
            stake += 400
            paid += int(race_paid or 0)
            hits += int(bool(race_paid))
        runner_info = (runner_info_by_race or {}).get(race_id, {})
        selected_details = []
        for no, score in ordered[:4]:
            info = dict(runner_info.get(str(no), {}))
            info.update({"horse_no": int(no), "score_logit": round(float(score), 8)})
            selected_details.append(info)
        race_details.append({
            "race_id": race_id,
            "date": race.get("date"),
            "year": race.get("year"),
            "race_no": race.get("race_no"),
            "venue": race.get("venue"),
            "distance_m": race.get("distance"),
            "going": race.get("going"),
            "field_size": race.get("field_size"),
            "selected_horses": selected_details,
            "four_box_tickets": tickets,
            "payout_yen": race_paid,
            "hit": bool(race_paid) if payout_valid else None,
            "payout_valid": payout_valid,
            "payout_exclusion_reason": None if payout_valid else "払戻組み合わせ照合未完了",
            "winning_combos": [list(combo) for combo in race.get("winning_combos", [])],
            "official_payout_pairs": [
                {"horses": list(combo), "payout_yen": int(amount)}
                for combo, amount in sorted(race.get("payout_pairs", {}).items())
            ],
        })
    return {"races": evaluated, "tickets": evaluated * 4, "stake_yen": stake, "payout_yen": paid,
            "roi_pct": round(paid / stake * 100, 4) if stake else None,
            "profit_yen": paid - stake, "hits": hits,
            "hit_rate_pct": round(hits / evaluated * 100, 4) if evaluated else None,
            "_race_details": race_details}


def run_unified_backtest(years: list[int], progress: bool = False, output: Path | None = None,
                         refresh_extract_cache: bool = False, export_live: Path | None = None,
                         jockey_db: Path | None = None) -> dict:
    import numpy as np
    rider_names, name_to_id, official_rides, metadata = load_jockey_registry()
    metadata["official_rides"] = official_rides
    patch_payouts = load_patch_payout_pairs()
    all_dirt_rows: list[dict] = []
    audit = []
    race_objects: dict[str, dict] = {}
    extraction_cache = CACHE_DIR / "unified_speed_index_pdf_extract.json.gz"
    signature = extraction_input_signature(years)
    cached_extraction = None if refresh_extract_cache else read_extraction_cache(extraction_cache, signature)
    if cached_extraction:
        all_dirt_rows, audit, race_objects = cached_extraction
        if progress:
            print(f"PDF抽出キャッシュを再利用: {len(all_dirt_rows)} runner rows", flush=True)
    else:
        for year in range(min(years + [2017]), max(years) + 1):
            rows, year_audit, year_races = load_dirt_pdf_year(year, rider_names, name_to_id, metadata, patch_payouts)
            all_dirt_rows.extend(rows)
            audit.append(year_audit)
            race_objects.update(year_races)
            if progress:
                print(f"{year}: runners={len(rows)} target_races={year_audit['target_races']} ", flush=True)

    cached_payouts_verified = bool(cached_extraction) and all(
        item.get("class_known", 0) + item.get("class_unknown", 0) == item.get("pdf_races")
        and item.get("payout_missing") == 0
        and (int(item["year"]) < 2022
             or item.get("payout_patch_amount_multiset_equal") == item.get("payout_patch_checked"))
        for item in audit
    )
    if not cached_payouts_verified:
        refresh_payout_evidence(years, race_objects, patch_payouts, audit, progress)
    elif progress:
        print("抽出キャッシュ内のクラス・払戻照合済み記録を再利用", flush=True)
    for row in all_dirt_rows:
        race = race_objects[row["race_id"]]
        row["payout_pairs"] = race["payout_pairs"]
        row["payout_valid"] = race["payout_valid"]
        row["winning_combos"] = race["winning_combos"]
    if not cached_extraction:
        write_extraction_cache(extraction_cache, signature, all_dirt_rows, audit, race_objects)

    official_overlay = {}
    if jockey_db:
        with jockey_db.open("rb") as f:
            official_overlay["db_md5"] = hashlib.file_digest(f, "md5").hexdigest()
        con = readonly(jockey_db)
        try:
            verified = {(rid, no): (jid, day, finish, status) for rid, no, jid, day, finish, status
                        in con.execute("""SELECT ride.race_id,ride.horse_no,ride.jockey_id,ride.race_date,
                                                 ride.finish,ride.status FROM official_rides ride
                                          JOIN jockey_master USING(jockey_id)""")}
        finally:
            con.close()
        matched, reassigned, rejected = Counter(), Counter(), Counter()
        for row in all_dirt_rows:
            evidence = verified.get((row["race_id"], row["horse_no"]))
            if evidence is None:
                continue
            jid, day, finish, status = evidence
            year = row["year"]
            if (day, finish, status) != (row["date"], row["finish"], row["status"]):
                rejected[year] += 1
                continue
            key = "J:" + jid
            matched[year] += 1
            reassigned[year] += row["jockey_key"] != key
            row["jockey_key"] = key
            row["jockey_source"] = "jra_official_pdf_verified"
        if not matched:
            raise ValueError("騎手DBと公式PDF抽出の一致が0件です")
        official_overlay.update(matched=matched, reassigned=reassigned, rejected=rejected)
        if progress:
            print(f"公式騎乗DBを反映 {dict(matched)} | 騎手ID変更 {dict(reassigned)} | 差異保留 {dict(rejected)}", flush=True)

    # Exact-key enrichment may fill official class text for legacy PDF variants.
    con = readonly(RACE_DB)
    race_name_rows = con.execute(
        'SELECT race_id,race_name FROM "馬別既存履歴" WHERE race_scope="JRA" AND race_name IS NOT NULL'
    ).fetchall()
    con.close()
    race_names = {}
    for race_id, name in race_name_rows:
        if race_id and compact(name):
            race_names.setdefault(str(race_id), compact(name))
    for race in race_objects.values():
        if not race["class_known"] and race["race_id"] in race_names:
            race["class_known"] = True
            race["class_text"] = race_names[race["race_id"]]
            race["target"] = not any(x in race["class_text"] for x in ("新馬", "未勝利"))
    for row in all_dirt_rows:
        race = race_objects[row["race_id"]]
        row["target"] = race["target"]
        row["class_known"] = race["class_known"]
        row["payout_pairs"] = race["payout_pairs"]
        row["payout_valid"] = race["payout_valid"]
        row["winning_combos"] = race["winning_combos"]

    turf_rows = load_turf_history(metadata, rider_names, name_to_id)
    legacy_rows = load_legacy_pre2017(metadata, rider_names, name_to_id)
    geometry = load_course_geometry()
    # Winner times establish par only for the exact surface/course/distance/going cell.
    race_groups: dict[tuple, dict] = {}
    for row in all_dirt_rows:
        key = (row["race_id"], row["surface"])
        race_groups.setdefault(key, {"date": row["date"], "year": row["year"], "surface": row["surface"],
                                     "venue": row["venue"], "distance": row["distance"], "going": row["going"],
                                     "winner_time": row.get("winner_time")})
    # Dirt winners come directly from their official annual PDF race records.
    for row in all_dirt_rows:
        if row.get("winner_time") is not None:
            race_groups[(row["race_id"], "ダート")]["winner_time"] = row["winner_time"]
    turf_group_rows: dict[tuple, list[dict]] = defaultdict(list)
    for row in turf_rows + legacy_rows:
        if row["surface"] == "芝":
            turf_group_rows[(row["race_id"], "芝")].append(row)
        elif row["surface"] == "ダート" and row["year"] < 2017:
            race_groups.setdefault((row["race_id"], "ダート"), {
                "date": row["date"], "year": row["year"], "surface": "ダート", "venue": row["venue"],
                "distance": row["distance"], "going": row["going"], "winner_time": None,
            })
    for key, rows in turf_group_rows.items():
        winners = [r["seconds"] for r in rows if r.get("finish") == 1 and r.get("seconds") is not None]
        first = rows[0]
        race_groups.setdefault(key, {
            "date": first["date"], "year": first["year"], "surface": "芝", "venue": first["venue"],
            "distance": first["distance"], "going": first["going"],
            "winner_time": statistics.median(winners) if winners else None,
        })
    # Fill legacy winner times from winner rows when the sparse DB contains them.
    for row in legacy_rows:
        if row.get("finish") == 1 and row.get("seconds") is not None:
            item = race_groups.setdefault((row["race_id"], row["surface"]), {
                "date": row["date"], "year": row["year"], "surface": row["surface"], "venue": row["venue"],
                "distance": row["distance"], "going": row["going"], "winner_time": None,
            })
            if item.get("winner_time") is None:
                item["winner_time"] = row["seconds"]

    day_groups: dict[str, list[dict]] = defaultdict(list)
    for group in race_groups.values():
        if group.get("winner_time") is not None and group.get("distance"):
            day_groups[group["date"]].append(group)
    par_history: dict[tuple, list[tuple[str, float]]] = defaultdict(list)
    for day in sorted(day_groups):
        for group in day_groups[day]:
            key = (group["surface"], group["venue"], group["distance"], group["going"])
            recent = [seconds for d, seconds in par_history[key]
                      if 0 < (date.fromisoformat(day) - date.fromisoformat(d)).days <= 1826]
            group["par_n"] = len(recent)
            group["par"] = statistics.median(recent) if len(recent) >= 8 else None
        # Runs on the same date are excluded from each other's reference.
        for group in day_groups[day]:
            key = (group["surface"], group["venue"], group["distance"], group["going"])
            par_history[key].append((day, float(group["winner_time"])))
    for rows in turf_group_rows.values():
        group = race_groups.get((rows[0]["race_id"], "芝"))
        if not group or group.get("par") is None:
            for row in rows:
                row["speed_index"] = None
            continue
        par = float(group["par"])
        for row in rows:
            row["speed_index"] = (100.0 + 1000.0 * (par - float(row["seconds"])) / par
                                  if row.get("seconds") is not None and par else None)
    for row in legacy_rows:
        group = race_groups.get((row["race_id"], row["surface"]))
        par = group.get("par") if group else None
        row["speed_index"] = (100.0 + 1000.0 * (par - float(row["seconds"])) / par
                              if par and row.get("seconds") is not None else None)
    dirt_group_by_id = {race_id: group for (race_id, surface), group in race_groups.items() if surface == "ダート"}
    for row in all_dirt_rows:
        group = dirt_group_by_id.get(row["race_id"])
        par = group.get("par") if group else None
        row["speed_index"] = (100.0 + 1000.0 * (par - float(row["seconds"])) / par
                              if par and row.get("seconds") is not None and row.get("status") == "finished" else None)

    horse_runs: dict[str, list[dict]] = defaultdict(list)
    for row in all_dirt_rows + turf_rows + legacy_rows:
        if row.get("horse_id"):
            horse_runs[row["horse_id"]].append(row)
    for rows in horse_runs.values():
        rows.sort(key=lambda x: (x["date"], x["race_id"]))
    kernel_x, kernel_y, kernel_years = build_pair_training_rows(horse_runs, geometry)
    kernel_models_by_year = {
        year: fit_kernel_model(kernel_x, kernel_y, kernel_years, year)
        for year in range(2017, max(years) + 1)
    }
    rider_history, horse_rider_history, rider_signal_audit = build_rider_history(
        all_dirt_rows, horse_runs, kernel_models_by_year, geometry
    )

    # Build strict walk-forward features by target year. Each kernel only sees completed earlier years.
    feature_rows_by_year: dict[int, list[dict]] = {}
    for year in range(2019, max(years) + 1):
        kernel = kernel_models_by_year[year]
        target_races = [race for race in race_objects.values() if race["year"] == year and race["target"]]
        rows_for_year = [row for row in all_dirt_rows if row["year"] == year]
        grouped_rows: dict[str, list[dict]] = defaultdict(list)
        for row in rows_for_year:
            grouped_rows[row["race_id"]].append(row)
        feature_rows = []
        for race in target_races:
            race_rows = grouped_rows.get(race["race_id"], [])
            if not race_rows:
                continue
            for row in race_rows:
                features = make_runner_features(row, race_rows, horse_runs, rider_history,
                                                horse_rider_history, kernel, geometry)
                numeric_finish_value = row.get("finish")
                features.update({
                    "race_id": row["race_id"], "year": year, "horse_no": row["horse_no"],
                    "date": row["date"], "race_no": row["race_no"],
                    "field_size": row["field_size"], "label_top3": int(numeric_finish_value is not None and numeric_finish_value <= 3),
                    "payout_valid": row["payout_valid"], "weight_source": row["weight_source"],
                    "jockey_source": row["jockey_source"], "class_known": row["class_known"],
                    "horse_id": row["horse_id"], "jockey_key": row.get("jockey_key"),
                    "jockey_name": row.get("jockey_name"), "speed_index": row.get("speed_index"),
                })
                feature_rows.append(features)
        feature_rows_by_year[year] = feature_rows
        if progress:
            print(f"{year}: learned kernel pairs={kernel['n']} runners={len(feature_rows)}", flush=True)

    backtest_years = [year for year in years if year in feature_rows_by_year and year >= 2020]
    if export_live:
        import gzip, sqlite3
        year = max(years)
        name = "統合・騎手価値追加＋実斤量差"
        train = [r for y in sorted(feature_rows_by_year) if 2019 <= y < year
                 for r in feature_rows_by_year[y]]
        fitted = fit_logistic(train, MODEL_VARIANTS[name])
        payload = {"year": year, "through": max(r["date"] for r in all_dirt_rows),
                   "model": fitted, "kernel": kernel_models_by_year[year], "geometry": geometry,
                   "rider_names": name_to_id, "official_jockey_db": official_overlay}
        fields = ("date","venue","distance","going","speed_index","surface","weight")
        export_live.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=export_live.parent) as folder:
            temp = Path(folder) / "model.sqlite"
            db = sqlite3.connect(temp)
            try:
                db.executescript("CREATE TABLE meta(payload); CREATE TABLE history(kind,key,payload,PRIMARY KEY(kind,key));")
                db.execute("INSERT INTO meta VALUES(?)", (json.dumps(payload, default=lambda x: x.tolist()),))
                for kind, mapping in (("horse", horse_runs), ("rider", rider_history)):
                    for key, records in mapping.items():
                        data = [{k: r.get(k) for k in fields} for r in records] if kind == "horse" else records
                        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                        db.execute("INSERT INTO history VALUES(?,?,?)",
                                   (kind, key, gzip.compress(encoded, compresslevel=1)))
                db.commit()
            finally:
                db.close()
            temp.replace(export_live)
        return {}
    results = []
    coefficient_report = {}
    all_eval_race_ids: set[str] = set()
    race_audit_by_id: dict[str, dict] = {}
    for year in backtest_years:
        train_rows = [row for train_year in sorted(feature_rows_by_year) if 2019 <= train_year < year
                      for row in feature_rows_by_year[train_year]]
        test_rows = feature_rows_by_year[year]
        year_race_ids = {row["race_id"] for row in test_rows}
        all_eval_race_ids.update(year_race_ids)
        model_summaries = {}
        runner_info_by_race: dict[str, dict] = defaultdict(dict)
        for row in test_rows:
            runner_info_by_race[row["race_id"]][str(row["horse_no"])] = {
                "horse_id": row.get("horse_id"),
                "horse_condition_weighted_median": row.get("dirt_wmedian"),
                "horse_condition_q25": row.get("dirt_wq25"),
                "horse_condition_q75": row.get("dirt_wq75"),
                "horse_exact_condition_peak": row.get("dirt_peak_exact_condition"),
                "horse_history_count": row.get("dirt_speed_count"),
                "horse_effective_history_count": row.get("dirt_effective_count"),
                "horse_trend_365_vs_730": row.get("dirt_trend_365_vs_730"),
                "actual_carried_weight_kg": row.get("current_weight"),
                "weight_vs_last_dirt_kg": row.get("weight_vs_last_dirt"),
                "weight_vs_past_dirt_median_kg": row.get("weight_vs_past_dirt_median"),
                "weight_source": row.get("weight_source"),
                "jockey_id": row.get("jockey_key"),
                "jockey_name": row.get("jockey_name"),
                "jockey_value_added_all": row.get("rider_value_added_all"),
                "jockey_value_added_365": row.get("rider_value_added_365"),
                "jockey_value_added_exact_condition": row.get("rider_value_added_exact_condition"),
                "horse_jockey_value_added": row.get("horse_rider_value_added"),
                "jockey_residual_count_all": row.get("rider_residual_count_all"),
                "jockey_residual_count_365": row.get("rider_residual_count_365"),
                "jockey_residual_count_exact_condition": row.get("rider_residual_count_exact_condition"),
                "horse_jockey_residual_count": row.get("horse_rider_residual_count"),
            }
        for model_name, feature_names in MODEL_VARIANTS.items():
            model = fit_logistic(train_rows, feature_names)
            predictions = predict_logistic(model, test_rows)
            scores_by_race: dict[str, dict] = defaultdict(dict)
            for row, score in zip(test_rows, predictions):
                scores_by_race[row["race_id"]][str(row["horse_no"])] = float(score)
            model_summary = summarize_boxes(scores_by_race, race_objects, runner_info_by_race)
            race_details = model_summary.pop("_race_details")
            model_summaries[model_name] = model_summary
            if model_name in {"馬能力のみ", "統合・騎手価値追加＋実斤量差"}:
                for detail in race_details:
                    race_id = detail["race_id"]
                    race_audit = race_audit_by_id.setdefault(race_id, {
                        "race_id": race_id,
                        "date": detail["date"],
                        "year": detail["year"],
                        "race_no": detail["race_no"],
                        "venue": detail["venue"],
                        "distance_m": detail["distance_m"],
                        "going": detail["going"],
                        "field_size": detail["field_size"],
                        "payout_valid": detail["payout_valid"],
                        "payout_exclusion_reason": detail["payout_exclusion_reason"],
                        "winning_combos": detail["winning_combos"],
                        "official_payout_pairs": detail["official_payout_pairs"],
                        "models": {},
                    })
                    race_audit["models"][model_name] = {
                        "features_used": feature_names,
                        "selected_horses": detail["selected_horses"],
                        "four_box_tickets": detail["four_box_tickets"],
                        "payout_yen": detail["payout_yen"],
                        "hit": detail["hit"],
                    }
            if model_name in {"統合・生率（比較用）", "統合・騎手価値追加＋実斤量差"}:
                coeff_names = ["intercept"] + model["feature_names"] + [f"missing:{name}" for name in model["feature_names"]]
                coefficient_report[str(year)] = {
                    "train_rows": model["train_rows"], "train_years": sorted({r["year"] for r in train_rows}),
                    "iterations": model["iterations"],
                    "coefficients_standardized": {name: round(float(value), 8) for name, value in zip(coeff_names, model["beta"])},
                }
        common_races = min((v["races"] for v in model_summaries.values()), default=0)
        results.append({"year": year, "train_races": len({r["race_id"] for r in train_rows}),
                        "test_target_races": len(year_race_ids), "valid_payout_races": common_races,
                        "models": model_summaries})
        if progress:
            unified = model_summaries["統合・騎手価値追加＋実斤量差"]
            print(f"{year}: integrated ROI={unified['roi_pct']}% races={unified['races']}", flush=True)

    aggregate = {}
    for model_name in MODEL_VARIANTS:
        selected = [r["models"][model_name] for r in results]
        stake = sum(x["stake_yen"] for x in selected)
        paid = sum(x["payout_yen"] for x in selected)
        races = sum(x["races"] for x in selected)
        hits = sum(x["hits"] for x in selected)
        aggregate[model_name] = {"races": races, "stake_yen": stake, "payout_yen": paid,
                                 "roi_pct": round(paid / stake * 100, 4) if stake else None,
                                 "profit_yen": paid - stake, "hits": hits,
                                 "hit_rate_pct": round(hits / races * 100, 4) if races else None}
    output_data = {
        "model_name": "Unified Core Speed Index + Actual Carried Weight + Jockey Value Added",
        "method": {
            "core_speed": "Exact surface x venue x distance x going trailing 5-year median winning time; score=100+1000*(par-seconds)/par; minimum 8 prior race winners; no cross-condition par fallback.",
            "horse_history": "Per-horse weighted median, q25/q75, peak at exact condition, trend and evidence count from all prior scored dirt runs; weights come from a ridge model trained on historical same-horse run-to-run absolute index error using joint condition and elapsed-time features.",
            "jockey_and_weight": "Horse, actual carried-weight deltas, and jockey value-added (within-race finish residual against each mount's earlier dirt-speed median rank) enter one regularized logistic model; no fixed jockey share or separate 20% slot. Raw rider rates are only reported as a diagnostic comparator.",
            "no_future": "All horse and jockey evidence excludes the target race date itself; annual model and condition kernel train only on earlier target years.",
            "target": "JRA dirt, excluding new/maiden races from prediction and model labels; those races remain eligible as prior horse/rider history.",
            "bet": "Top four integrated scores, three-horse combination box, four 100-yen combinations per evaluated race.",
            "inputs_excluded": ["popularity", "odds", "post-race data from target race"],
            "geometry": "Joint venue/distance/going/direction/lap/straight/elevation similarity; corner count is unavailable as a verified pre-race field and was not fabricated.",
            "corner_note": "course_specs_raw has direction, lap, width, straight and elevation, but no corner count.",
        },
        "data_audit": {
            "annual_pdf_audit": audit,
            "pdf_input_signature": signature,
            "official_rider_db_2025": "Extracted jockey name is compared with official 2025 ride ID and roster name where the ride exists.",
            "payout_validation": "Payout text rows are de-duplicated by their own printed row coordinates. From 2022 onward, finish-derived combinations and the PDF payout-value multiset are checked against jra_patch_payout; its official combination-to-amount mapping is used for returns. Earlier years use finish combinations paired with the PDF's payout row order and are audited separately.",
            "class_detection": "Race headers include the condition row above starters. Maiden labels use 新馬 or 未勝利 not immediately followed by 馬; eligibility text such as 除未勝利馬 is not treated as a maiden class. Unknown class headers are excluded from prediction labels but their runs remain history.",
            "jockey_value_added_coverage": rider_signal_audit,
            "turf_history_rows": len(turf_rows), "legacy_pre2017_rows": len(legacy_rows),
            "horse_ids_in_official_dirt_rows": len({r["horse_id"] for r in all_dirt_rows}),
            "horse_id_fallback_rows": sum(r["horse_id"].startswith(("HNAME:", "UNKNOWN:")) for r in all_dirt_rows),
            "rider_names_available": len(rider_names), "riders_with_history": len(rider_history),
            "course_geometry_venues": len(geometry),
            "official_pdf_errors_by_year": {str(a["year"]): a["parser_errors"] for a in audit},
            "auxiliary_nonresult_pdfs_ignored_by_year": {
                str(a["year"]): a.get("auxiliary_pdf_files_ignored", 0) for a in audit
            },
        },
        "walk_forward": results,
        "aggregate": aggregate,
        "race_audit": [race_audit_by_id[key] for key in sorted(race_audit_by_id)],
        "kernel_coefficients": {
            str(year): {
                "n_pair_rows": kernel_models_by_year[year]["n"],
                "scale_abs_index_error": round(kernel_models_by_year[year]["scale"], 6),
                "trained": kernel_models_by_year[year]["trained"],
            } for year in backtest_years
        },
        "joint_model_coefficients": coefficient_report,
        "limitations": [
            "The prior official Ver2 and 104.69% result are not treated as verified baselines.",
            "Turf histories are included from the existing JRA turf table, which has lower historical coverage than the official dirt result PDFs; missing turf history is explicit and does not remove a runner.",
            "Pre-2022 dead-heat payout rows have no patch-table combination source; where multiple winning combinations occur, finish ranks and PDF payout row order are used and counted in the audit.",
            "This is an out-of-time research model, not an app change or a guarantee of future profit.",
        ],
    }
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(output_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return output_data


def _same_weight(left: float, right: str) -> bool:
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", nargs="+", type=int)
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--payout-only", action="store_true")
    parser.add_argument("--backtest", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--refresh-extract-cache", action="store_true")
    parser.add_argument("--export-live", type=Path)
    parser.add_argument("--jockey-db", type=Path, help="公式騎乗を追加照合する騎手DB")
    args = parser.parse_args()
    if args.export_live:
        years = args.years or list(range(2020, 2027))
        run_unified_backtest(years, progress=args.progress,
                             refresh_extract_cache=args.refresh_extract_cache, export_live=args.export_live,
                             jockey_db=args.jockey_db)
        print(args.export_live)
        return
    if args.backtest:
        years = args.years or list(range(2020, 2027))
        output = args.output or REPORT_DIR / "unified_speed_index_backtest.json"
        results = run_unified_backtest(years, progress=args.progress, output=output,
                                       refresh_extract_cache=args.refresh_extract_cache, jockey_db=args.jockey_db)
        print(json.dumps({"report": str(output), "aggregate": results["aggregate"],
                          "walk_forward": results["walk_forward"],
                          "data_audit": results["data_audit"]}, ensure_ascii=False, indent=2))
        return
    years = args.years or [2020, 2025]
    results = [audit_year(year, progress=args.progress, include_weights=not args.payout_only)
               for year in years]
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
