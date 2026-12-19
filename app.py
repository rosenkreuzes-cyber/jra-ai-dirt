"""Streamlit entry point for the integrated dirt speed and rider index."""
import datetime as dt
import itertools
import math
from functools import cache

import pandas as pd
import streamlit as st

import drive_db_store as store
import weekly_display_cache as display_cache
import race_services as races
from integrated_index import VERSION, score
from release171 import load_selection
from annual_policy import version_for
from wager_policy import trio_wager, wager_exclusion_reasons, course_extra_enabled, course_extra_fields

st.set_page_config(page_title="JRAダートAI", page_icon="🏇", layout="centered")
st.title("JRAダートAI")
now = lambda: dt.datetime.now(races.TRIO_JST)
try:
    initial_day = dt.date.fromisoformat(st.query_params.get("day", ""))
except (ValueError, TypeError):
    initial_day = display_cache.default_day(now().date())
day = st.date_input("開催日", value=initial_day)
st.caption(version_for(day, VERSION) + " ｜ 3連複・基本400円／指定コース追加1点100円（最大500円）")
day_key = day.isoformat()
if st.query_params.get("day") != day_key:
    st.query_params["day"] = day_key


@cache
def load_jockey_registry():
    return store.jockey_registry()


def fetch_cards():
    cards, errors = [], []
    try:
        registry = load_jockey_registry()
    except Exception:
        registry = {}
    with races.mobile_browser_session() as session:
        ids, log = races.mobile_discover_race_ids(day,session,1,12)
        if not ids:
            raise ValueError("開催を確認できません。"+" / ".join(log))
        progress = st.progress(0)
        for i,rid in enumerate(ids,1):
            try:
                url = f"https://race.netkeiba.com/race/shutuba.html?race_id={rid}"
                soup = races.mobile_get_soup(url,session=session)
                races.mobile_validate_race_page(soup,rid,day)
                race,entries,diagnosis = races.mobile_parse_shutuba(soup,rid,day)
                if not race["is_dirt_race"]:
                    continue
                race.update(entries=entries,race_date=day_key)
                if diagnosis:
                    problems = diagnosis.split("; ")
                    for entry in entries:
                        jid = entry.get("jockey_id")
                        source = entry.get("騎手取得元")
                        if not jid or source != f"騎手ID{jid}の氏名検証不可" or not registry.get(jid):
                            continue
                        problem = f"騎手名未取得:{entry['馬番']}番 {entry['馬名']}（{source}）"
                        if problem in problems:
                            problems.remove(problem)
                        entry.update(騎手=registry[jid], 騎手取得元=f"騎手DBのID照合({jid})")
                    race["jockey_missing_horses"] = [entry["馬名"] for entry in entries if not entry.get("騎手")]
                    if problems:
                        errors.append(rid+" "+"; ".join(problems))
                try:
                    market,source_time = races.trio_fetch_race(rid)
                    stamp=now()
                    race["market"] = {"observed":stamp.isoformat(),"provider":source_time,
                        "timing":races.trio_snapshot_kind(dict(race,race_date=day),stamp),
                        "combinations":{"-".join(map(str,k)):v for k,v in market.items()}}
                except Exception as exc:
                    errors.append(f"{rid} 3連複オッズ取得失敗 {exc}")
                cards.append(race)
            except Exception as exc:
                errors.append(f"{rid} 出走表 {exc}")
            finally:
                progress.progress(i/len(ids))
        progress.empty()
    if errors:
        st.warning("取得診断\n\n"+"\n\n".join(errors))
    return cards


def action(label, fn):
    if st.button(label):
        try:
            fn()
        except Exception as exc:
            st.error(f"{label}に失敗しました。{exc}")


def save_cards(cards):
    st.session_state[day_key]=cards
    st.session_state[f"unsaved:{day_key}"] = True
    store.write_records("integrated_days",[dict(race_id=day_key,race_date=day_key,cards=cards)])
    st.session_state.pop(f"unsaved:{day_key}", None)
    display_cache.invalidate(day_key)
    st.session_state[f"refresh:{day_key}"] = True
    st.success(f"Driveへ保存しました（{len(cards)}レース）")


def show_race_result(card, result):
    names = {entry["馬番"]: entry["馬名"] for entry in card["entries"]}
    for place, horse_no in enumerate(result["top3"], 1):
        st.write(f"{place}着　{horse_no}番　{names.get(horse_no, '馬名未確認')}")
    st.write(f"3連複払戻（100円あたり）　**{result['trio_payout_100yen']:,}円**")


def received_payout(prediction, result):
    winning_combo = tuple(sorted(result["top3"]))
    tickets = prediction.get("bets")
    if tickets is None:
        tickets = itertools.combinations(sorted(prediction["top4"]), 3)
    paid = 0
    if any(tuple(sorted(ticket)) == winning_combo for ticket in tickets):
        paid = result["trio_payout_100yen"] * prediction.get("bet_unit", 100) // 100
    extra = prediction.get("extra_bet")
    if extra and tuple(sorted(extra["horses"])) == winning_combo:
        paid += result["trio_payout_100yen"] * int(extra["stake"]) // 100
    return paid


def staged_prediction(record, rid, race_date):
    """Recover only the original, demonstrably pre-post automatic prediction."""
    prediction = record.get("prediction")
    if not isinstance(prediction, dict):
        return None
    if (str(record.get("race_id")) != str(rid)
            or str(record.get("race_date")) != str(race_date)
            or str(prediction.get("race_id")) != str(rid)
            or str(prediction.get("race_date")) != str(race_date)):
        return None
    try:
        confirmed = dt.datetime.fromisoformat(prediction["saved_at"])
        scheduled = dt.datetime.fromisoformat(record["scheduled_post"])
        if confirmed.tzinfo is None or scheduled.tzinfo is None:
            return None
        if scheduled.date().isoformat() != str(race_date) or confirmed >= scheduled:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return prediction


def merge_staged_predictions(predictions, staged, race_date):
    """Never replace an already archived, insert-only confirmed prediction."""
    merged = dict(predictions)
    for rid, record in staged.items():
        if rid not in merged and isinstance(record, dict):
            prediction = staged_prediction(record, rid, race_date)
            if prediction is not None:
                merged[rid] = prediction
    return merged


def is_purchase_prediction(prediction):
    return bool(prediction and prediction.get("eligible", True)
                and prediction.get("stake", 400) > 0)


def confirmed_hit(prediction, result):
    if not is_purchase_prediction(prediction) or not result:
        return False
    return received_payout(prediction, result) > 0


def reference_box_payout(top4, result):
    """The displayed four-horse BOX, not a confirmed or actual purchase."""
    four = tuple(int(n) for n in top4)
    winners = tuple(int(n) for n in result["top3"])
    if len(four) != 4 or len(set(four)) != 4 or min(four) < 1:
        raise ValueError("指数上位4頭が不完全")
    if len(winners) != 3 or len(set(winners)) != 3 or min(winners) < 1:
        raise ValueError("確定着順が不完全")
    payout = int(result["trio_payout_100yen"])
    if payout <= 0:
        raise ValueError("3連複払戻が未確定")
    return payout if set(winners) <= set(four) else 0


def reference_four(ranking):
    """Return four distinct, valid horse numbers from the displayed index."""
    if not ranking or len(ranking) < 4:
        return None
    try:
        four = [int(row["horse_no"]) for row in ranking[:4]]
        if len(set(four)) == 4 and min(four) > 0:
            return four
    except (KeyError, TypeError, ValueError):
        pass
    return None


def race_hit_label(saved, result, ranking, exclusions):
    """An official hit requires the original pre-post bet; references are labelled."""
    if not result:
        return ""
    if is_purchase_prediction(saved):
        return "3連複的中" if confirmed_hit(saved, result) else ""
    if saved:
        four = saved.get("top4")
        label = "研究用BOX的中" if exclusions else "参考BOX的中"
    else:
        four = reference_four(ranking)
        label = "研究用BOX的中（確定予想なし）" if exclusions else "参考BOX的中（確定予想なし）"
    return label if four and reference_box_payout(four, result) else ""


def prediction_pending_reason(record, rid, race_date, stale=False):
    """Show the actual archived collector status without implying a forecast exists."""
    if stale:
        return "保存先の更新確認に失敗（再確認してください）"
    if not record:
        return "発走10分前データ未確認"
    if record.get("prediction") and staged_prediction(record, rid, race_date) is None:
        return "自動確定記録の開催日・発走前時刻を検証できません"
    status = str(record.get("prediction_status") or "").strip()
    if status and status != "自動確定":
        return "自動収集時の記録：" + status
    if status == "自動確定":
        return "自動確定の状態記録あり・買い目本体未確認"
    return "10分前オッズあり・事前の確定予想なし（理由未記録）"


def cumulative_reference_rows(days, results, score_fn, exclusion_fn, on_progress=None):
    """Replay all saved result dates using saved cards, not the date selector."""
    cards_by_id = {}
    for saved_day, record in days.items():
        for card in record.get("cards", []):
            rid = str(card.get("netkeiba_race_id") or "")
            if rid:
                cards_by_id[(str(saved_day), rid)] = card
    rows, skipped = [], []
    ordered_results = sorted(results.items(),
                             key=lambda item: (str(item[1].get("race_date") or ""), str(item[0])))
    for i, (rid, result) in enumerate(ordered_results, 1):
        race_date = str(result.get("race_date") or "")
        try:
            card = cards_by_id.get((race_date, str(rid)))
            if not card:
                raise ValueError("保存済み出走表なし")
            if card.get("race_date") and str(card["race_date"]) != race_date:
                raise ValueError("開催日不一致")
            if not card.get("is_dirt_race"):
                raise ValueError("ダート競走未確認")
            ranking, _ = score_fn(dict(card, race_date=race_date))
            four = [r["horse_no"] for r in ranking[:4]]
            payout = reference_box_payout(four, result)
            rows.append(dict(race_date=race_date, race_id=str(rid),
                             race_name=card.get("race_name", str(rid)),
                             eligible=not exclusion_fn(dict(card, race_date=race_date)), stake=400, payout=payout))
        except Exception as exc:
            skipped.append(dict(race_date=race_date, race_id=str(rid), reason=str(exc)))
        finally:
            if on_progress:
                on_progress(i, len(ordered_results))
    return rows, skipped


def cumulative_daily(rows):
    totals = {}
    for row in rows:
        daily = totals.setdefault(row["race_date"], [0, 0, 0, 0])
        daily[0] += 1
        daily[1] += int(row["payout"] > 0)
        daily[2] += row["stake"]
        daily[3] += row["payout"]
    running = [0, 0, 0, 0]
    table = []
    for race_date, daily in sorted(totals.items()):
        running = [a+b for a,b in zip(running, daily)]
        table.append({"開催日": race_date, "当日R": daily[0], "当日的中": daily[1],
                      "当日回収率": 100*daily[3]/daily[2],
                      "累積R": running[0], "累積的中": running[1],
                      "累積的中率": 100*running[1]/running[0],
                      "累積購入額": running[2], "累積払戻": running[3],
                      "累積回収率": 100*running[3]/running[2],
                      "累積損益": running[3]-running[2]})
    return table


def show_cumulative_metrics(rows, heading):
    st.markdown("**" + heading + "**")
    if not rows:
        st.caption("集計対象なし")
        return
    count = len(rows)
    hits = sum(row["payout"] > 0 for row in rows)
    stake = sum(row["stake"] for row in rows)
    paid = sum(row["payout"] for row in rows)
    st.caption(f"{min(row['race_date'] for row in rows)} ～ {max(row['race_date'] for row in rows)}"
               f" ｜ {count}R・{hits}R的中 ｜ 購入額 {stake:,}円・払戻 {paid:,}円")
    cols = st.columns(3)
    cols[0].metric("累積的中率", f"{hits/count:.2%}")
    cols[1].metric("累積回収率", f"{paid/stake:.2%}")
    cols[2].metric("累積損益", f"{paid-stake:+,}円")
    with st.expander(heading + "・開催日別累積推移"):
        st.dataframe(pd.DataFrame(cumulative_daily(rows)), hide_index=True,
                     column_config={key: st.column_config.NumberColumn(format="%.2f%%")
                                    for key in ("当日回収率", "累積的中率", "累積回収率")})


def refresh_race_odds(card, snapshots):
    rid = races.trio_race_id(dict(card, race_date=day))
    if not rid or card.get("horse_numbers_unverified"):
        st.warning("レースIDと馬番を確認できる出走表が必要です")
        return
    current = snapshots.setdefault(rid, {})
    valid_numbers = {entry["馬番"] for entry in card["entries"]}
    for key, label, fetch in (("win", "単勝", races.win_fetch_race),
                              ("trio", "3連複", races.trio_fetch_race)):
        try:
            values, provider = fetch(rid)
            numbers = {number for combo in values for number in (combo if isinstance(combo, tuple) else [combo])}
            if not numbers or not numbers <= valid_numbers:
                raise ValueError("オッズの馬番が出走表と一致しません")
            stamp = now()
            current[key] = dict(observed=stamp.isoformat(), provider=provider,
                                timing=races.trio_snapshot_kind(dict(card, race_date=day), stamp),
                                combinations={"-".join(map(str, combo)) if isinstance(combo, tuple) else str(combo): value
                                              for combo, value in values.items()})
        except Exception as exc:
            st.warning(f"{label}の更新に失敗しました。{exc}")


def show_race_odds(bets, trio, research_only=False, reference_only=False):
    """Display only the selected trio combinations directly above the index table."""
    combinations = (trio or {}).get("combinations", {})
    buy_lines = []
    for combo in bets:
        key = "-".join(map(str, sorted(combo)))
        odds = combinations.get(key, {}).get("odds")
        buy_lines.append(f"{key}（{odds:g}倍）" if odds is not None else f"{key}（未取得）")
    if buy_lines:
        label = ("参考BOXの3連複オッズ（確定買い目ではありません）" if reference_only else
                 "研究用4頭BOXの3連複オッズ" if research_only else "買い目の3連複オッズ")
        st.write(f"**{label}**　" + " ／ ".join(buy_lines))
    if trio and trio.get("observed"):
        st.caption(f"3連複取得 {trio['observed'][11:19]} JST ｜ {trio['timing']}")


def ranking_table(ranking, top3, card, win):
    """Show win popularity and odds next to each horse's index without changing ranking."""
    win_values = (win or {}).get("combinations", {})
    entries = {int(entry["馬番"]): entry for entry in card["entries"]}

    def market_fields(horse_no):
        entry = entries.get(int(horse_no), {})
        item = win_values.get(str(horse_no)) or {}
        popularity = item.get("popularity")
        odds = item.get("odds")
        if popularity is None:
            popularity = entry.get("人気")
        if odds is None:
            odds = entry.get("オッズ")
        return popularity, odds

    rows = []
    for r in ranking:
        popularity, odds = market_fields(r["horse_no"])
        weight = r.get("weight")
        rows.append({"馬番": r["horse_no"], "馬名": r["name"],
                     "人気": int(popularity) if popularity is not None else None,
                     "指数": round(100 + 50 * math.tanh(r["score"] / 2), 2),
                     "騎手": r["jockey"],
                     "斤量": f"{float(weight):.1f}" if weight is not None else "—",
                     "単勝オッズ": float(odds) if odds is not None else None,
                     "馬の根拠走数": r["horse_runs"],
                     "騎手の根拠騎乗数": r["rider_rides"]})
    table = pd.DataFrame(rows)
    return table.style.apply(
        lambda row: ["background-color: #14532d; color: #dcfce7"] * len(row)
        if row["馬番"] in top3 else [""] * len(row), axis=1)


def recover_saved_going(cards):
    checked = now()
    updated = 0
    with races.mobile_browser_session() as session:
        for card in cards:
            try:
                updated += races.recover_past_going(card, day, checked, session)
            except Exception as exc:
                st.warning(f"{card['race_name']}の馬場を補完できませんでした。{exc}")
    if updated:
        save_cards(cards)
        st.success(f"事後確認で馬場を補完しました（{updated}レース）")
    return updated


def acquire():
    if st.session_state.get(f"unsaved:{day_key}"):
        cards = st.session_state[day_key]
        if not recover_saved_going(cards):
            save_cards(cards)
        return
    existing = store.read_records("integrated_days", race_date=day_key).get(day_key)
    if existing:
        st.session_state[day_key]=existing["cards"]
        display_cache.invalidate(day_key)
        st.session_state[f"refresh:{day_key}"] = True
        st.success("Driveから開催データを復元しました")
        recover_saved_going(existing["cards"])
    else:
        cards=fetch_cards()
        if cards:
            save_cards(cards)
        else:
            st.warning("取得できたダートレースは0件です")


action("出走表・過去成績を取得", acquire)
refresh_saved = st.button("保存済み確定予想・結果を再確認", key=f"refresh_confirmed:{day_key}")
try:
    refresh_requested = st.session_state.pop(f"refresh:{day_key}", False)
    bundle, stale_bundle = display_cache.load(day_key, force=refresh_saved or refresh_requested)
    if refresh_saved and not stale_bundle:
        st.caption("保存済み予想・結果を再確認しました（予想の新規作成はしていません）")
    if not st.session_state.get(f"unsaved:{day_key}"):
        st.session_state[day_key] = bundle["cards"]
    if stale_bundle:
        st.warning("Driveの更新確認ができないため保存済み表示を復元しました。新規確定保存は保留します。")
except Exception as exc:
    bundle, stale_bundle = {}, True
    st.warning(f"開催データの復元保留：{exc}")
cards=st.session_state.get(day_key,[])
if cards:
    def update_going():
        local=[dict(c,race_date=day) for c in cards]
        for card in local:
            observed = card.get("going_observed_at")
            if isinstance(observed, str):
                card["going_observed_at"] = dt.datetime.fromisoformat(observed)
        result=races.going_update_races(local,True)
        local = [dict(c, race_date=day_key) for c in local]
        for card in local:
            observed = card.get("going_observed_at")
            if isinstance(observed, dt.datetime):
                card["going_observed_at"] = observed.isoformat()
        if recover_saved_going(local):
            return
        if result["refreshed"]:
            save_cards(local)
        else:
            st.info("更新・補完できる馬場情報はありませんでした")
    action("当日のダート馬場を取得・反映",update_going)
    if st.session_state.pop(f"refresh:{day_key}", False):
        try:
            bundle, stale_bundle = display_cache.load(day_key, force=True)
        except Exception as exc:
            stale_bundle = True
            st.warning(f"開催データ更新確認保留：{exc}")
    registry = None
    race_list = st.container()
    prediction_controls = st.container()

    def save_results():
        results = []
        for card in cards:
            race = dict(card, race_date=day)
            key = races.race_key(day, race)
            try:
                record = races.result_get_public(key, card, [race])
                results.append(dict(record, race_id=card["netkeiba_race_id"], race_date=day_key))
            except Exception as exc:
                st.warning(f"{card['race_name']}　{exc}")
        if results:
            count = store.write_records("integrated_results", results, overwrite=False)
            display_cache.invalidate(day_key)
            st.session_state[f"refresh:{day_key}"] = True
            st.success(f"Driveに結果を新規保存しました（{count}件）")

    action("当日の全ダートレース結果を一括取得", save_results)
    if st.session_state.pop(f"refresh:{day_key}", False):
        try:
            bundle, stale_bundle = display_cache.load(day_key, force=True)
        except Exception as exc:
            stale_bundle = True
            st.warning(f"結果の更新確認保留：{exc}")
    saved_results = bundle.get("results", {})
    staged = bundle.get("staged", {})
    saved_predictions = merge_staged_predictions(bundle.get("predictions", {}), staged, day_key)
    automatic_odds = dict(bundle.get("odds", {}))
    automatic_odds.update(staged)
    predictions=[]
    odds_snapshots = st.session_state.setdefault(f"race_odds:{day_key}", {})
    for rid, snapshots in bundle.get("manual_odds", {}).items():
        odds_snapshots.setdefault(rid, snapshots)
    rankings_changed = False
    ordered = [(races.race_post_time(card), card) for card in cards]
    ordered.sort(key=lambda item: (item[0] or dt.time.max, item[1]["course"], item[1]["race_no"]))

    # Display-only alerts: no prediction or Drive writes, no full-page polling.
    @st.fragment(run_every=15)
    def race_start_alerts():
        current = now()
        if day != current.date():
            return
        enabled = st.checkbox("購入対象レースの発走10分前通知", value=True,
                              key=f"t10_alert_enabled:{day_key}")
        if not enabled:
            return
        notified = st.session_state.setdefault(f"t10_alert_seen:{day_key}", set())
        for post, card in ordered:
            if post is None or wager_exclusion_reasons(dict(card, race_date=day_key)):
                continue
            rid = card["netkeiba_race_id"]
            if rid in saved_results:
                continue
            start_at = dt.datetime.combine(day, post, tzinfo=races.TRIO_JST)
            seconds = (start_at - current).total_seconds()
            if 0 < seconds <= 600:
                key = (rid, start_at.isoformat())
                message = f"{card['race_name']}　{post:%H:%M}発走（残り約{math.ceil(seconds / 60)}分）"
                if key not in notified:
                    st.toast(message, icon="🔔")
                    notified.add(key)
                st.warning(message + "　買い目・最新オッズを確認してください")
    race_start_alerts()

    for post_time, c in ordered:
        start_label = post_time.strftime("%H:%M") if post_time is not None else "発走時刻未確認"
        exclusions = wager_exclusion_reasons(dict(c, race_date=day_key))
        rid = c["netkeiba_race_id"]
        result = saved_results.get(rid)
        saved = saved_predictions.get(rid)
        # Never reclassify an immutable confirmed decision by today's rules.
        if saved:
            if saved.get("eligible", True):
                exclusions = []
            elif saved.get("exclusion_reasons"):
                exclusions = list(saved["exclusion_reasons"])
            elif not exclusions:
                exclusions = ["保存済み研究対象"]
        race_label = f"{start_label}　{c['race_name']}"
        if exclusions:
            race_label = f":blue[{race_label}　研究対象]"
        # Score once before building the expander, so its collapsed title
        # can reflect the very same four horses shown inside the race.
        inputs171 = []
        ranking, through, score_error = None, None, None
        try:
            # Previously confirmed forecasts are immutable, including their ranking.
            if saved and saved.get("ranking"):
                ranking, through = saved["ranking"], saved.get("history_through", "")
            else:
                cached = display_cache.cached_ranking(bundle, c, version_for(c["race_date"], VERSION)) if result else None
                if cached is not None:
                    ranking, through = cached
                else:
                    if stale_bundle:
                        raise ValueError("更新未確認のため再採点を保留")
                    if registry is None:
                        registry = load_jockey_registry()
                    ranking, through = score(c, registry, inputs171=inputs171)
                    if result:
                        display_cache.remember_ranking(bundle, c, version_for(c["race_date"], VERSION), ranking, through)
                        rankings_changed = True
        except Exception as exc:
            score_error = exc
        if result:
            try:
                hit_label = race_hit_label(saved, result, ranking, exclusions)
                if hit_label:
                    race_label = f"🎯 {race_label}　{hit_label}"
            except (KeyError, TypeError, ValueError) as exc:
                st.warning(f"{c['race_name']} 的中判定保留：{exc}")
        with race_list.expander(race_label):
            eligible = not exclusions
            if exclusions:
                st.info("購入対象外　" + "・".join(exclusions))
            automatic = automatic_odds.get(rid, {})
            start = dt.datetime.combine(day, post_time, tzinfo=races.TRIO_JST) if post_time is not None else None
            if start is None or automatic.get("scheduled_post") != start.isoformat():
                automatic = {}
            if automatic:
                st.caption("発走10分前の単勝・3連複を自動取得済み")
            elif st.button("このレースの単勝・3連複オッズを更新", key=f"refresh_odds:{rid}"):
                refresh_race_odds(c, odds_snapshots)
                bundle["manual_odds"] = odds_snapshots
                rankings_changed = True
            latest = odds_snapshots.get(rid, {})
            trio = automatic.get("trio") or latest.get("trio", c.get("market"))
            win = automatic.get("win") or latest.get("win")
            try:
                if score_error is not None:
                    raise score_error
                timing = races.trio_snapshot_kind(dict(c, race_date=day), now())
                market = trio if timing == "発走前取得" else None
                if saved:
                    four, bets, unit = saved["top4"], saved.get("bets", []), saved.get("bet_unit", 0)
                    extra_fields = dict(extra_bet=saved.get("extra_bet"), stake=saved.get("stake", 400),
                                        course_extra_enabled=saved.get("course_extra_enabled", False))
                else:
                    try:
                        if result or stale_bundle:
                            raise ValueError("事前の確定予想なし")
                        VERSION171, select_live = load_selection(c["race_date"])
                        four, bets, unit = select_live(c, inputs171, through, automatic, now())
                        extra_fields = course_extra_fields(c, ranking, bets, unit, automatic,
                            course_extra_enabled(c["race_date"], store.setting("JRA_COURSE_EXTRA")))
                    except Exception as pending:
                        # Display-only reference, including completed races. Do not invent
                        # a stage12 forecast from today's score or count it as confirmed.
                        preview_four = reference_four(ranking)
                        if result or stale_bundle:
                            st.warning("確定予想なし・採点保留　" +
                                       prediction_pending_reason(automatic, rid, day_key, stale_bundle))
                        else:
                            st.warning(f"採点保留　{pending}")
                            if automatic:
                                st.caption(prediction_pending_reason(automatic, rid, day_key))
                        if preview_four:
                            preview_bets = list(itertools.combinations(sorted(preview_four), 3))
                            prefix = "事後参考" if result or (start is not None and now() >= start) else "暫定参考"
                            st.info(f"{prefix}（指数上位4頭BOX）　" + "・".join(map(str, preview_four)))
                            st.caption("第12段階の確定買い目とは異なります。確定保存・確定成績の集計対象外です。")
                            show_race_odds(preview_bets, trio, reference_only=True)
                        if result:
                            show_race_result(c, result)
                            if preview_four:
                                paid = reference_box_payout(preview_four, result)
                                st.write(f"参考4頭BOXの払戻　**{paid:,}円**（各100円・事後参考）")
                        st.dataframe(ranking_table(ranking, set(result["top3"]) if result else set(), c, win),
                                     hide_index=True, column_config={
                                         "人気": st.column_config.NumberColumn(format="%d位"),
                                         "指数": st.column_config.NumberColumn(format="%.2f"),
                                         "単勝オッズ": st.column_config.NumberColumn(format="%.1f倍")})
                        continue
                if saved and saved.get("eligible", True):
                    if exclusions:
                        st.caption("以下は保存済みの確定買い目です")
                    chosen = saved.get("bets") or list(itertools.combinations(sorted(saved["top4"]), 3))
                    if saved.get("bet_unit") == 400 and len(chosen) == 1:
                        st.write("確定買い目　3連複1点・400円　" + "－".join(map(str, chosen[0])))
                        st.caption("確定時の指数上位4頭　" + "・".join(map(str, saved["top4"])))
                    elif len({n for t in chosen for n in t}) > 4:
                        st.write("確定買い目　3連複4点・各100円　" + " ／ ".join("－".join(map(str,t)) for t in chosen))
                    else:
                        st.write("確定買い目　4頭BOX・各100円　" + "・".join(map(str, saved["top4"])))
                elif eligible and len({n for t in bets for n in t}) > 4:
                    st.write("3連複4点・各100円　" + " ／ ".join("－".join(map(str,t)) for t in bets))
                elif eligible and unit == 400:
                    st.write("3連複1点・400円　" + "－".join(map(str, bets[0])))
                    odds = market["combinations"]["-".join(map(str, bets[0]))]["odds"]
                    st.caption(f"取得時の3連複1番人気・{odds:g}倍")
                    st.caption("指数上位4頭　" + "・".join(map(str, four)))
                else:
                    label = "4頭BOX" if eligible else "研究対象"
                    if timing == "発走時刻以降・事後参考":
                        label += "（事後参考）"
                    st.write(label+"　"+"・".join(map(str,four)))
                display_bets = (chosen if saved and saved.get("eligible", True)
                                else bets if bets else list(itertools.combinations(sorted(four), 3)))
                extra = extra_fields["extra_bet"]
                if extra and (saved.get("eligible", True) if saved else eligible):
                    rank_text = "・".join(map(str, extra["ranks"]))
                    horses_text = "－".join(map(str, extra["horses"]))
                    st.write(f"**高配当追加1点・100円**　{horses_text}（指数{rank_text}位）")
                    st.caption(f"合計購入額 {extra_fields['stake']:,}円（基本買い目は維持）")
                    display_bets = list(display_bets) + [extra["horses"]]
                show_race_odds(display_bets, trio, research_only=not (saved.get("eligible", True) if saved else eligible))
                if result:
                    show_race_result(c, result)
                    if is_purchase_prediction(saved):
                        paid = received_payout(saved, result)
                        st.write(f"確定買い目の払戻　**{paid:,}円**")
                    else:
                        reference_paid = reference_box_payout(four, result)
                        st.write(f"{'研究用' if not eligible else '参考'}4頭BOXの払戻　"
                                 f"**{reference_paid:,}円**（事後参考・各100円）")
                st.caption(f"{c['target_going']} ｜ 履歴収録 {through} まで ｜ 指数は100基準の順位用スコア")
                st.dataframe(ranking_table(ranking, set(result["top3"]) if result else set(), c, win),
                             hide_index=True, column_config={
                                 "人気": st.column_config.NumberColumn(format="%d位"),
                                 "指数": st.column_config.NumberColumn(format="%.2f"),
                                 "単勝オッズ": st.column_config.NumberColumn(format="%.1f倍"),
                             })
                if eligible and timing == "発走前取得" and not saved and not stale_bundle:
                    predictions.append(dict(race_id=c["netkeiba_race_id"],race_date=day_key,model=VERSION171,acquired_at=automatic["win"]["observed"],
                        top4=four,bets=bets,ranking=ranking,
                        going=c["target_going"],going_source=c.get("going_source"),
                        going_checked_at=c.get("going_checked_at"),going_observed_at=c.get("going_observed_at"),
                        history_through=through,**extra_fields,
                        bet_unit=unit if eligible else 0, eligible=eligible, exclusion_reasons=exclusions,
                        saved_at=now().isoformat(),market=market if market and market["timing"]=="発走前取得" else None,
                        win_market=win if win and win["timing"]=="発走前取得" else None))
            except Exception as exc:
                st.warning(f"採点保留　{exc}")
                if result:
                    show_race_result(c, result)
    if rankings_changed and bundle.get("day") and not stale_bundle:
        try:
            display_cache.save(bundle)
        except Exception as exc:
            st.warning(f"表示キャッシュの保存保留：{exc}")
    def lock_predictions():
        if stale_bundle:
            raise ValueError("最新データの確認後に確定してください")
        confirmed = now()
        still_open = {c["netkeiba_race_id"] for c in cards
                      if not wager_exclusion_reasons(dict(c, race_date=day_key))
                      and races.trio_snapshot_kind(dict(c, race_date=day), confirmed) == "発走前取得"}
        pending = [dict(p, saved_at=confirmed.isoformat()) for p in predictions if p["race_id"] in still_open]
        count=store.write_records("integrated_predictions",pending,overwrite=False)
        display_cache.invalidate(day_key)
        st.session_state[f"refresh:{day_key}"] = True
        st.success(f"Driveに発走前予想を新規保存しました（{count}件）")
    if predictions:
        with prediction_controls:
            action("発走前の買い目を確定保存",lock_predictions)


def show_totals():
    pred = store.read_records("integrated_predictions")
    results = store.read_records("integrated_results")
    archived_count = len(pred)
    recovered_count = 0
    stage_errors = []
    # Recover only race dates with a result but no archived prediction.
    # No post-race rescoring or production DB writes.
    missing_days = sorted({str(results[rid].get("race_date") or "")
                           for rid in results.keys() - pred.keys()} - {""})
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if missing_days and bucket:
        try:
            with store._session() as cloud_session:
                for race_date in missing_days:
                    try:
                        staged = store.load_t10_stage(cloud_session, bucket, race_date)
                        before = len(pred)
                        pred = merge_staged_predictions(pred, staged, race_date)
                        recovered_count += len(pred) - before
                    except Exception as exc:
                        stage_errors.append(f"{race_date}: {exc}")
        except Exception as exc:
            stage_errors.append(str(exc))
    elif missing_days:
        stage_errors.append("自動確定予想の一時保存先が未設定です")
    if stage_errors:
        st.warning("一部の自動確定予想を確認できませんでした。"
                   + " / ".join(stage_errors))
    ids = {key for key in pred.keys() & results.keys()
           if is_purchase_prediction(pred[key])
           and pred[key].get("race_date") == results[key].get("race_date")}
    result_only = len(results.keys() - pred.keys())
    prediction_only = sum(is_purchase_prediction(pred[key])
                          for key in pred.keys() - results.keys())
    excluded = sum(not is_purchase_prediction(pred[key])
                   for key in pred.keys() & results.keys())
    st.caption(f"結果保存 {len(results)}R ｜ Drive確定予想 {archived_count}R"
               f" ｜ 自動確定予想の復元 {recovered_count}R")
    st.caption(f"集計対象 {len(ids)}R ｜ 結果のみ {result_only}R"
               f" ｜ 結果未取得 {prediction_only}R ｜ 購入対象外 {excluded}R")
    st.subheader("長期累積成績（全保存開催日）")
    st.caption("開催日の選択とは無関係に、保存済みの全日付を集計します。"
               "参考成績は現行指数の4頭BOX・各100円で再計算したもので、"
               "発走前の確定買い目とは区別します。")
    days = store.read_records("integrated_days")
    reference_rows, skipped = [], []
    if results:
        progress = st.progress(0.0, text="全開催日の参考成績を集計中")
        try:
            registry = load_jockey_registry()
            reference_rows, skipped = cumulative_reference_rows(
                days, results, lambda card: score(card, registry),
                wager_exclusion_reasons,
                lambda done, total: progress.progress(done/total,
                                                     text=f"全開催日を集計 {done}/{total}R"))
        except Exception as exc:
            st.warning(f"参考成績を再計算できませんでした。{exc}")
        finally:
            progress.empty()
    show_cumulative_metrics([r for r in reference_rows if r["eligible"]],
                            "購入対象・累積参考成績（4頭BOX）")
    show_cumulative_metrics(reference_rows, "全ダート・累積研究成績（4頭BOX）")
    st.caption(f"保存結果 {len(results)}R ｜ 再計算成功 {len(reference_rows)}R"
               f" ｜ 未集計 {len(results)-len(reference_rows)}R")
    if skipped:
        with st.expander("未集計レースの理由"):
            st.dataframe(pd.DataFrame(skipped), hide_index=True)
    confirmed_rows = []
    for key in ids:
        try:
            confirmed_rows.append(dict(race_date=results[key]["race_date"],
                                       stake=pred[key].get("stake", 400),
                                       payout=received_payout(pred[key], results[key])))
        except (KeyError, TypeError, ValueError) as exc:
            st.warning(f"確定買い目の集計保留 {key}: {exc}")
    show_cumulative_metrics(confirmed_rows, "発走前確定買い目・累積成績")
    if not confirmed_rows:
        st.caption("発走前確定予想は確認できていません。上の参考成績とは混合しません。")

action("長期成績を表示",show_totals)

