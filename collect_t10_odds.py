"""Cloud Run Job for race-specific odds at the scheduled T−10 minute (JST)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import heapq
import json
import sqlite3
import time
from pathlib import Path

import drive_db_store as store
import race_services as races
from integrated_index import MODEL_PATH, score
from release171 import load_selection
from annual_policy import planned
from race_settlement import access_limited
from prepost_going import complete as complete_prepost_going, confirmed as confirmed_prepost_going
from wager_policy import wager_exclusion_reasons, course_extra_enabled, course_extra_fields

MINUTE = dt.timedelta(minutes=1)
LEAD = 10 * MINUTE
RESULT_POLL_ATTEMPTS = 8
RESULT_POLL_INTERVAL = 5 * MINUTE
RESULT_POLL_BUDGET = 45 * MINUTE


def now():
    return dt.datetime.now(races.TRIO_JST)


def post_time(day, page):
    # The post time comes only from the race header, never from results or odds.
    import re
    import unicodedata
    header = unicodedata.normalize("NFKC", races.mobile_visible_text(page.select_one(".RaceData01")))
    match = re.search(r"(\d{1,2}):(\d{2})\s*発走|発走\s*(\d{1,2}):(\d{2})", header)
    if match is None:
        raise ValueError("発走時刻未確認")
    hour, minute = (int(value) for value in match.groups() if value is not None)
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=races.TRIO_JST)


def get_dirt_page(day, race_id, http):
    url = f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
    page = races.mobile_get_soup(url, session=http, tries=1)
    races.mobile_validate_race_page(page, race_id, day)
    surface, _, _ = races.mobile_race_surface(page)
    if surface == "不明":
        raise ValueError("コース区分未確認")
    return (post_time(day, page), page) if surface == "ダート" else (None, None)


def parse_card(page, day, race_id):
    card, entries, _ = races.mobile_parse_shutuba(page, race_id, day)
    return dict(card, entries=entries, race_date=day.isoformat())


def fetch_market(fetch, race_id):
    values, provider = fetch(race_id)
    observed = now()
    combinations = {"-".join(map(str, key)) if isinstance(key, tuple) else str(key): value
                    for key, value in values.items()}
    return observed, dict(observed=observed.isoformat(), provider=provider,
                          timing="発走前取得", combinations=combinations)


def capture(day, expected, race_id):
    with races.mobile_browser_session() as http:
        start, page = get_dirt_page(day, race_id, http)
        checked_at = now()
    if start is None:
        return None, None
    due = start - LEAD
    if now() < due:
        return (due, race_id), None
    if now() >= due + MINUTE:
        print(f"対象時刻経過 {race_id} 予定={expected:%H:%M} 再確認={due:%H:%M}", flush=True)
        return None, None
    with ThreadPoolExecutor(max_workers=2) as pool:
        win_job = pool.submit(fetch_market, races.win_fetch_race, race_id)
        trio_job = pool.submit(fetch_market, races.trio_fetch_race, race_id)
        win_at, win = win_job.result()
        trio_at, trio = trio_job.result()
    if not all(due <= stamp < due + MINUTE for stamp in (win_at, trio_at)):
        print(f"10分前の取得枠を超過 {race_id}", flush=True)
        return None, None
    record = dict(race_id=race_id, race_date=day.isoformat(), scheduled_post=start.isoformat(),
                  target_at=due.isoformat(), win=win, trio=trio)
    try:
        card = parse_card(page, day, race_id)
        if card.get("target_going") and card.get("going_source") and "事後" not in card["going_source"]:
            if not card.get("going_checked_at"):
                card["going_checked_at"] = checked_at.isoformat()
            card["going_source_url"] = f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
        record["card"] = card
        record["prediction_status"] = "馬場確認・採点待ち"
        for field in ("target_going", "going_source", "going_checked_at", "going_observed_at", "going_source_url"):
            if field in card:
                record[field] = card[field]
    except Exception as exc:
        record["prediction_status"] = "出走表確認失敗"
        print(f"出走表の解析失敗 {race_id} {exc}", flush=True)
    return None, record


def make_prediction(record, registry):
    card = record["card"]
    exclusions = wager_exclusion_reasons(card)
    inputs = []
    ranking, through = score(card, registry, inputs171=inputs)
    version, select_live = load_selection(card["race_date"])
    top4, bets, unit = select_live(card, inputs, through, record, now())
    extra = course_extra_fields(card, ranking, bets, unit, record,
                                course_extra_enabled(card["race_date"], store.setting("JRA_COURSE_EXTRA")))
    confirmed = now()
    if confirmed >= dt.datetime.fromisoformat(record["scheduled_post"]):
        raise ValueError("発走時刻を過ぎたため確定保留")
    return dict(race_id=record["race_id"], race_date=record["race_date"], model=version,
                acquired_at=record["win"]["observed"],
                top4=top4, ranking=ranking, bets=bets, bet_unit=unit,
                eligible=not exclusions, exclusion_reasons=exclusions, **extra,
                going=card["target_going"], history_through=through,
                saved_at=confirmed.isoformat(), market=record["trio"], win_market=record["win"],
                origin="cloud_t10")


def archive(records):
    if records:
        odds = [{k: v for k, v in row.items() if k not in {"card", "prediction"}}
                for row in records.values()]
        predictions = [row["prediction"] for row in records.values() if row.get("prediction")]
        counts = store.write_record_batches([
            ("integrated_t10_odds", odds, False),
            ("integrated_predictions", predictions, False)])
        print(f"Drive新規保存 オッズ {counts['integrated_t10_odds']}件 / "
              f"自動確定・研究記録 {counts['integrated_predictions']}件", flush=True)


def _collect_result_rows(day, cards, stop_before=None):
    """Collect verified rows without modifying Drive (shared by live/repair jobs).

    A rate-limit or time budget stops the whole scan instead of requesting more
    races; already verified rows can still be safely committed in one batch.
    """
    existing = store.read_records("integrated_results", race_date=day)
    existing_details = store.read_records("integrated_runner_results", race_date=day)
    summaries, details = [], []
    stop = False
    for race_id, card in cards.items():
        if race_id in existing and race_id in existing_details:
            continue
        # Leave time for one large Drive upload before the first T-10 deadline.
        if stop_before and now() >= stop_before:
            print("時間予算保護のため結果取得を中断し次回再開します", flush=True)
            stop = True
            break
        race = dict(card, race_date=day)
        try:
            summary, detail, reason = races.result_get_public_with_runners(
                races.race_key(day, race), card, [race])
            if race_id in existing:
                before = existing[race_id]
                if (summary["top3"] != before.get("top3") or
                        summary["trio_payout_100yen"] != before.get("trio_payout_100yen")):
                    print(f"確定済み結果との不一致。履歴追加保留 {race_id}", flush=True)
                    continue
            else:
                summaries.append(dict(summary, race_id=race_id, race_date=day.isoformat()))
            if detail is not None and race_id not in existing_details:
                details.append(detail)
            elif reason:
                print(f"全出走馬履歴の追加保留 {race_id}: {reason}", flush=True)
        except Exception as exc:
            print(f"結果取得保留 {race_id} {exc}", flush=True)
            if access_limited(exc):
                print("接続先の制限を受けたため、残りの結果取得を停止します", flush=True)
                stop = True
                break
        time.sleep(2)
    return summaries, details, len(existing.keys() & cards.keys()), len(existing_details.keys() & cards.keys()), stop


def _store_result_rows(summaries, details):
    """A single append-only Drive upload for payouts and runner/rider history."""
    if not summaries and not details:
        return {"integrated_results": 0, "integrated_runner_results": 0}
    counts = store.write_record_batches([
        ("integrated_results", summaries, False),
        ("integrated_runner_results", details, False)])
    print(f"Drive結果の新規保存 {counts['integrated_results']}件 / "
          f"全馬・騎手履歴 {counts['integrated_runner_results']}レース", flush=True)
    return counts


def collect_results(day, cards):
    """Today's result acquisition follows actual venue-final settlement.
    Historical backfills retain one-pass behavior. Never overwrite facts.
    """
    if not cards:
        return
    current = now()
    if day > current.date():
        raise ValueError("未来日の結果取得はできません")
    live = day == current.date()
    if live:
        from race_settlement import wait_for_final
        wait_for_final(day)
    deadline = now() + RESULT_POLL_BUDGET if live else None
    if live:
        deadline = min(deadline, dt.datetime.combine(day + dt.timedelta(days=1),
                       dt.time.min, tzinfo=races.TRIO_JST))
    attempts = RESULT_POLL_ATTEMPTS if live else 1
    for attempt in range(attempts):
        summaries, details, old_summaries, old_details, stop = _collect_result_rows(
            day, cards, stop_before=deadline)
        _store_result_rows(summaries, details)
        if not live:
            print(f"結果確認 {old_summaries + len(summaries)}/{len(cards)}件、"
                  f"全馬履歴 {old_details + len(details)}/{len(cards)}件", flush=True)
            return
        # Confirm actual committed rows, not just fetched rows or upload counts.
        summary_ids = set(store.read_records("integrated_results", race_date=day)) & set(cards)
        detail_ids = set(store.read_records("integrated_runner_results", race_date=day)) & set(cards)
        print(f"結果確認 {len(summary_ids)}/{len(cards)}件、"
              f"全馬履歴 {len(detail_ids)}/{len(cards)}件", flush=True)
        if summary_ids == detail_ids == set(cards):
            print(f"DAY_DIRT_RESULTS_COMPLETE {day} {len(cards)}R", flush=True)
            return
        # The scan stops on provider access restriction or budget exhaustion.
        # Do not retry in this execution; the next scheduled job may retry.
        if stop or attempt + 1 == attempts:
            break
        if now() + RESULT_POLL_INTERVAL >= deadline:
            break
        print(f"確定結果・全馬履歴不足：{RESULT_POLL_INTERVAL.total_seconds()/60:g}分後再確認", flush=True)
        time.sleep(RESULT_POLL_INTERVAL.total_seconds())
    raise RuntimeError(f"当日確定結果・全馬履歴未完了 {day}：補助履歴は更新せず再試行へ")


def model_history_through():
    with sqlite3.connect(MODEL_PATH.resolve().as_uri() + "?mode=ro", uri=True) as db:
        return json.loads(db.execute("SELECT payload FROM meta").fetchone()[0])["through"]


def repair_pending(stop_before=None):
    """Repair all known prior dirt-race days, with one version-checked upload.

    The Cloud Run collector runs this automatically before T-10. Incomplete
    races are left pending, never guessed or marked complete on fetch failures.
    """
    start = model_history_through()
    pending = store.pending_history_cards(start, now().date())
    count = sum(map(len, pending.values()))
    if not pending:
        print(f"Drive未補完全馬履歴 0件（起点 {start}）", flush=True)
        return 0
    print(f"Drive未補完全馬履歴 {len(pending)}開催日 / {count}レース", flush=True)
    summaries, details = [], []
    for day, cards in sorted(pending.items()):
        day_summaries, day_details, _, _, stopped = _collect_result_rows(
            day, cards, stop_before=stop_before)
        summaries.extend(day_summaries)
        details.extend(day_details)
        if stopped:
            break
    _store_result_rows(summaries, details)
    remaining = store.pending_history_cards(start, now().date())
    missing = sum(map(len, remaining.values()))
    print(f"Drive履歴補完: 成功{len(details)}レース / 未補完{missing}レース", flush=True)
    return missing


def drive_write_preflight():
    """Read-only operational check. Does not claim a test upload succeeded."""
    result = store.drive_write_preflight()
    print(f"Drive更新事前確認 OK: file_id={result['file_id']} "
          f"version={result['version']} size={result['size']} "
          f"free_tmp_bytes={result['free_tmp_bytes']}", flush=True)
    return result


def backfill_results(day):
    if day >= now().date():
        raise ValueError("当日・未来日のバックフィルは実行しません")
    stored = store.read_records("integrated_days", race_date=day)
    record = stored.get(day.isoformat())
    if not record or not record.get("cards"):
        raise RuntimeError(f"{day} のDrive保存済み出走表がありません。推測して追加しません")
    cards = {str(card["netkeiba_race_id"]): card for card in record["cards"]
             if card.get("netkeiba_race_id") and card.get("is_dirt_race")}
    print(f"{day} 保存済み出走表から{len(cards)}レースを照合", flush=True)
    collect_results(day, cards)

def run(day, archive_only=False):
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if not bucket:
        raise RuntimeError("ODDS_STAGING_BUCKET を設定してください")
    with store._session() as session, store.bucket_lock(session, bucket, f"locks/t10-{day}"):
        records = store.load_t10_stage(session, bucket, day)
        if archive_only:
            archive(records)
            return
        try:
            registry = store.jockey_registry()
        except Exception as exc:
            registry = {}
            print(f"騎手名DBの照合を保留。出走表の騎手IDを使用します {exc}", flush=True)
        cards = {}
        with races.mobile_browser_session() as http:
            ids, log = races.mobile_discover_race_ids(day, http, 1, 12)
            if not ids:
                raise RuntimeError("開催レースID未確認 " + " / ".join(log))
            queue = []
            for race_id in ids:
                try:
                    start, page = get_dirt_page(day, race_id, http)
                    if start:
                        if race_id not in records:
                            heapq.heappush(queue, (start - LEAD, race_id))
                        cards[race_id] = parse_card(page, day, race_id)
                except Exception as exc:
                    print(f"出走表確認失敗 {race_id} {exc}", flush=True)
        print(f"{day} 取得予定 {len(queue)}レース", flush=True)
        if str(store.setting("JRA_HISTORY_AUTO_REPAIR") or "1").strip().lower() not in {"0", "false", "off"}:
            # Never delay the pre-race snapshots to repair historical results.
            earliest = min((due for due, _ in queue), default=now() + dt.timedelta(hours=2))
            deadline = min(now() + dt.timedelta(minutes=18), earliest - dt.timedelta(minutes=12))
            if deadline > now() + dt.timedelta(minutes=2):
                try:
                    remaining = repair_pending(stop_before=deadline)
                    if remaining:
                        print(f"履歴補完未完了{remaining}レース。未検証履歴の推定使用はしません", flush=True)
                except Exception as exc:
                    print(f"自動履歴補完保留（オッズ取得は継続）: {exc}", flush=True)
            else:
                print("T-10取得が近いため開始前の履歴補完を次回へ延期", flush=True)
        while queue:
            due, race_id = heapq.heappop(queue)
            wait = (due - now()).total_seconds()
            if wait > 0:
                time.sleep(wait)
            batch = [(due, race_id)]
            while queue and queue[0][0] <= now():
                batch.append(heapq.heappop(queue))
            captured = []
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [(rid, pool.submit(capture, day, when, rid)) for when, rid in batch]
                for rid, future in futures:
                    try:
                        reschedule, record = future.result()
                    except Exception as exc:
                        print(f"オッズ取得失敗 {rid} {exc}", flush=True)
                        continue
                    if reschedule:
                        heapq.heappush(queue, reschedule)
                    if record:
                        records[rid] = record
                        captured.append((rid, record))
                        print(f"単勝・3連複取得 {rid} {record['trio']['observed']}", flush=True)
            if captured:
                # Persist original odds before potentially slow going inquiries or scoring.
                store.save_t10_stage(session, bucket, day, records)
                to_score = [record for _,record in captured if record.get("card")]
                try:
                    complete_prepost_going(to_score, races, now)
                except Exception as exc:
                    print("PREPOST_GOING_BATCH_ERROR",type(exc).__name__,str(exc)[:150],flush=True)
                for rid, record in captured:
                    if not record.get("card"):
                        continue
                    cards[rid] = record["card"]
                    try:
                        if not confirmed_prepost_going(record, races, now):
                            raise ValueError("未確認：馬場（出走表・当日馬場情報・JRA照合）")
                        record["prediction"] = make_prediction(record, registry)
                        record["prediction_status"] = "自動確定"
                        print("PREPOST_PREDICTION_SAVED",rid,record["prediction"]["saved_at"],flush=True)
                    except Exception as exc:
                        record["prediction_status"] = f"採点保留 {exc}"
                        print(f"{rid} {record['prediction_status']}", flush=True)
                    # Preserve the recovered going and prediction even if the next race fails.
                    store.save_t10_stage(session, bucket, day, records)
        for rid, record in records.items():
            if record.get("card"):
                cards.setdefault(rid, record["card"])
        try:
            archive(records)
            if cards:
                store.write_records("integrated_days", [dict(race_id=day.isoformat(),
                                    race_date=day.isoformat(), cards=list(cards.values()))], overwrite=False)
        finally:
            collect_results(day, cards)
            if str(store.setting("JRA_AUTO_AUX") or "0") == "1":
                from refresh_aux import refresh
                refresh(day)


def audit_history(days):
    """Read-only completeness report for scheduled and backfilled races."""
    for day in sorted(set(days)):
        stored = store.read_records("integrated_days", race_date=day).get(day.isoformat(), {})
        race_ids = {str(c.get("netkeiba_race_id")) for c in stored.get("cards", [])
                    if c.get("is_dirt_race") and c.get("netkeiba_race_id")}
        summaries = store.read_records("integrated_results", race_date=day)
        details = store.read_records("integrated_runner_results", race_date=day)
        complete = race_ids & set(details)
        starters = sum(sum(bool(row.get("started", True)) for row in details[rid]["runners"])
                       for rid in complete)
        print(f"{day}: 対象{len(race_ids)} / 払戻{len(race_ids & set(summaries))} / "
              f"全馬履歴{len(complete)} / 走者履歴{starters} / "
              f"未補完{','.join(sorted(race_ids - complete)) or 'なし'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--archive-date", type=dt.date.fromisoformat,
                       help="指定日の取得済みオッズだけをDriveへ再反映 (YYYY-MM-DD)")
    modes.add_argument("--backfill-results", nargs="+", type=dt.date.fromisoformat,
                       metavar="YYYY-MM-DD", help="Drive保存済み出走表から全馬詳細結果を補完")
    modes.add_argument("--audit-history", nargs="+", type=dt.date.fromisoformat,
                       metavar="YYYY-MM-DD", help="Drive上の結果・全馬履歴の保存件数を読み取り専用監査")
    modes.add_argument("--repair-pending", action="store_true",
                       help="過去の保存済み出走表を照合し不足する全馬・騎手結果をDriveへ一括補完")
    modes.add_argument("--drive-write-preflight", action="store_true",
                       help="サービスアカウントのDrive更新権限・容量・DB整合性を読み取り専用診断")
    modes.add_argument("--refresh-aux", type=dt.date.fromisoformat, help="開催終了後の両補助履歴を一括更新")
    modes.add_argument("--retry-aux-today", action="store_true", help="当日開催終了後の結果・補助履歴再試行")
    args = parser.parse_args()
    if args.retry_aux_today:
        if not planned(now().date()):
            print("予定開催日外：再試行なし", flush=True); return
        from refresh_aux import retry_today
        retry_today()
    elif args.refresh_aux:
        from refresh_aux import refresh
        refresh(args.refresh_aux)
    elif args.backfill_results:
        for day in sorted(set(args.backfill_results)):
            backfill_results(day)
    elif args.audit_history:
        audit_history(args.audit_history)
    elif args.drive_write_preflight:
        drive_write_preflight()
    elif args.repair_pending:
        if repair_pending():
            raise SystemExit("一部の履歴が未補完です。原因を確認し次回再実行してください")
    else:
        if args.archive_date is None and not planned(now().date()):
            print("予定開催日外：取得なし", flush=True); return
        run(args.archive_date or now().date(), archive_only=args.archive_date is not None)


if __name__ == "__main__":
    main()

