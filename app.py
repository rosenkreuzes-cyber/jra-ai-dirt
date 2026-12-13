"""Streamlit entry point for the integrated dirt speed and rider index."""
import datetime as dt
import itertools
import math
from functools import cache

import pandas as pd
import streamlit as st

import drive_db_store as store
import race_services as races
from integrated_index import VERSION, score
from wager_policy import trio_wager, wager_exclusion_reasons

st.set_page_config(page_title="JRAダートAI", page_icon="🏇", layout="centered")
st.title("JRAダートAI")
st.caption(VERSION + " ｜ 3連複・各レース400円")
now = lambda: dt.datetime.now(races.TRIO_JST)
day = st.date_input("開催日", value=now().date())
day_key = day.isoformat()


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
    if any(tuple(sorted(ticket)) == winning_combo for ticket in tickets):
        return result["trio_payout_100yen"] * prediction.get("bet_unit", 100) // 100
    return 0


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


def show_race_odds(bets, trio, research_only=False):
    """Display only the selected trio combinations directly above the index table."""
    combinations = (trio or {}).get("combinations", {})
    buy_lines = []
    for combo in bets:
        key = "-".join(map(str, sorted(combo)))
        odds = combinations.get(key, {}).get("odds")
        buy_lines.append(f"{key}（{odds:g}倍）" if odds is not None else f"{key}（未取得）")
    if buy_lines:
        label = "研究用4頭BOXの3連複オッズ" if research_only else "買い目の3連複オッズ"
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
    existing = store.read_records("integrated_days").get(day_key)
    if existing:
        st.session_state[day_key]=existing["cards"]
        st.success("Driveから開催データを復元しました")
        recover_saved_going(existing["cards"])
    else:
        cards=fetch_cards()
        if cards:
            save_cards(cards)
        else:
            st.warning("取得できたダートレースは0件です")


action("出走表・過去成績を取得", acquire)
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
    try:
        registry=load_jockey_registry()
    except Exception as exc:
        st.error(f"騎手DBを読めません。{exc}")
        registry=None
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
            st.success(f"Driveに結果を新規保存しました（{count}件）")

    action("当日の全ダートレース結果を一括取得", save_results)
    try:
        saved_results = {key: result for key, result in store.read_records("integrated_results").items()
                         if result.get("race_date") == day_key}
    except Exception as exc:
        st.warning(f"Driveから確定結果を読み込めませんでした。{exc}")
        saved_results = {}
    try:
        saved_predictions = {key: prediction for key, prediction in store.read_records("integrated_predictions").items()
                             if prediction.get("race_date") == day_key}
    except Exception as exc:
        st.warning(f"Driveから確定予想を読み込めませんでした。{exc}")
        saved_predictions = {}
    predictions=[]
    odds_snapshots = st.session_state.setdefault(f"race_odds:{day_key}", {})
    automatic_odds = {}
    try:
        automatic_odds = store.read_records("integrated_t10_odds", race_date=day_key)
    except Exception as exc:
        st.warning(f"Driveの自動取得オッズを読み込めませんでした。{exc}")
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if bucket:
        try:
            # Archive may have failed even though T-10 capture succeeded.
            # Historical days must also read the original staging object.
            with store._session() as cloud_session:
                staged = store.load_t10_stage(cloud_session, bucket, day_key)
            automatic_odds.update(staged)
            saved_predictions = merge_staged_predictions(saved_predictions, staged, day_key)
        except Exception as exc:
            st.warning(f"自動確定予想の一時保存を読み込めませんでした。{exc}")
    ordered = [(races.race_post_time(card), card) for card in cards]
    ordered.sort(key=lambda item: (item[0] or dt.time.max, item[1]["course"], item[1]["race_no"]))
    for post_time, c in ordered:
        start_label = post_time.strftime("%H:%M") if post_time is not None else "発走時刻未確認"
        exclusions = wager_exclusion_reasons(c)
        rid = c["netkeiba_race_id"]
        result = saved_results.get(rid)
        saved = saved_predictions.get(rid)
        race_label = f"{start_label}　{c['race_name']}"
        if exclusions:
            race_label = f":blue[{race_label}　研究対象]"
        if confirmed_hit(saved, result):
            race_label = f"🎯 {race_label}　3連複的中"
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
            latest = odds_snapshots.get(rid, {})
            trio = automatic.get("trio") or latest.get("trio", c.get("market"))
            win = automatic.get("win") or latest.get("win")
            try:
                if registry is None:
                    raise ValueError("騎手DBの接続を確認してください")
                ranking,through=score(c,registry)
                four=[r["horse_no"] for r in ranking[:4]]
                timing = races.trio_snapshot_kind(dict(c, race_date=day), now())
                market = trio if timing == "発走前取得" else None
                bets, unit = trio_wager(four, market) if eligible else ([], 0)
                if saved and saved.get("eligible", True):
                    if exclusions:
                        st.caption("以下は保存済みの確定買い目です")
                    chosen = saved.get("bets") or list(itertools.combinations(sorted(saved["top4"]), 3))
                    if saved.get("bet_unit") == 400 and len(chosen) == 1:
                        st.write("確定買い目　3連複1点・400円　" + "－".join(map(str, chosen[0])))
                        st.caption("確定時の指数上位4頭　" + "・".join(map(str, saved["top4"])))
                    else:
                        st.write("確定買い目　4頭BOX・各100円　" + "・".join(map(str, saved["top4"])))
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
                show_race_odds(display_bets, trio, research_only=not eligible)
                if result:
                    show_race_result(c, result)
                    if is_purchase_prediction(saved):
                        paid = received_payout(saved, result)
                        st.write(f"確定買い目の払戻　**{paid:,}円**")
                    elif not saved and eligible:
                        st.caption("結果取得済み・発走前の確定買い目未確認（長期成績の集計対象外）")
                st.caption(f"{c['target_going']} ｜ 履歴収録 {through} まで ｜ 指数は100基準の順位用スコア")
                st.dataframe(ranking_table(ranking, set(result["top3"]) if result else set(), c, win),
                             hide_index=True, column_config={
                                 "人気": st.column_config.NumberColumn(format="%d位"),
                                 "指数": st.column_config.NumberColumn(format="%.2f"),
                                 "単勝オッズ": st.column_config.NumberColumn(format="%.1f倍"),
                             })
                if eligible and timing == "発走前取得" and not saved:
                    predictions.append(dict(race_id=c["netkeiba_race_id"],race_date=day_key,model=VERSION,
                        top4=four,bets=bets,ranking=ranking,
                        going=c["target_going"],history_through=through,stake=400 if eligible else 0,
                        bet_unit=unit if eligible else 0, eligible=eligible,
                        saved_at=now().isoformat(),market=market if market and market["timing"]=="発走前取得" else None,
                        win_market=win if win and win["timing"]=="発走前取得" else None))
            except Exception as exc:
                st.warning(f"採点保留　{exc}")
                if result:
                    show_race_result(c, result)
    def lock_predictions():
        confirmed = now()
        still_open = {c["netkeiba_race_id"] for c in cards
                      if not wager_exclusion_reasons(c)
                      and races.trio_snapshot_kind(dict(c, race_date=day), confirmed) == "発走前取得"}
        pending = [dict(p, saved_at=confirmed.isoformat()) for p in predictions if p["race_id"] in still_open]
        count=store.write_records("integrated_predictions",pending,overwrite=False)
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
    if not ids:
        st.info("集計できる確定買い目と結果の組み合わせがありません。"
                "結果のみのレースは発走前の確定保存を確認できていません。")
        return
    won = [received_payout(pred[k], results[k]) for k in ids]
    stake = sum(pred[k].get("stake", 400) for k in ids)
    st.metric("的中率", f"{sum(bool(x) for x in won)/len(ids):.2%}")
    st.metric("回収率", f"{sum(won)/stake:.2%}")
    st.metric("損益", f"{sum(won)-stake:+,}円")

action("長期成績を表示",show_totals)
