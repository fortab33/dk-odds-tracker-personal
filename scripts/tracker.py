import os
from datetime import datetime, timezone
import requests

SHARPAPI_KEY = os.environ["SHARPAPI_KEY"]
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_SECRET_KEY"]

# Dostosuj bazowy URL do swojego endpointu SharpAPI
API_BASE_URL = os.getenv("SHARPAPI_BASE_URL", "https://api.sharpapi.io/api/v1/odds?limit=5")

SB_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
    "Prefer": "return=representation",
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def send_ntfy(topic: str, title: str, message: str, priority: str = "default"):
    if not topic:
        return
    try:
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={
                "Title": title,
                "Priority": priority,
                "Tags": "chart_with_upwards_trend",
            },
            timeout=10,
        )
    except Exception as e:
        print(f"ntfy error: {e}")


def get_settings() -> dict:
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/tracker_settings?id=eq.1&select=*",
        headers=SB_HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else {}


def get_monthly_usage(billing_month: str) -> int:
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/api_usage_log?billing_month=eq.{billing_month}&select=credits_used",
        headers=SB_HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    return sum(row.get("credits_used", 0) for row in r.json())


def log_api_usage(endpoint: str, credits_used: int, billing_month: str):
    requests.post(
        f"{SUPABASE_URL}/rest/v1/api_usage_log",
        headers=SB_HEADERS,
        json={
            "endpoint": endpoint,
            "credits_used": credits_used,
            "billing_month": billing_month,
        },
        timeout=15,
    )


def log_alert(event_id: str, event_title: str, market_key: str, outcome_name: str, alert_type: str, message: str):
    requests.post(
        f"{SUPABASE_URL}/rest/v1/alerts_log",
        headers=SB_HEADERS,
        json={
            "event_id": event_id,
            "event_title": event_title,
            "market_key": market_key,
            "outcome_name": outcome_name,
            "alert_type": alert_type,
            "message": message,
        },
        timeout=15,
    )


def update_settings(patch: dict):
    patch["updated_at"] = now_utc().isoformat()
    requests.patch(
        f"{SUPABASE_URL}/rest/v1/tracker_settings?id=eq.1",
        headers=SB_HEADERS,
        json=patch,
        timeout=15,
    )


def fetch_events_with_books_count(sport_key: str, billing_month: str) -> list[dict]:
    # Lekkie zapytanie po listę wydarzeń / liczbę bukmacherów przed pobraniem pełnych rynków
    url = f"{API_BASE_URL}/sports/{sport_key}/events"
    resp = requests.get(
        url,
        params={"api_key": SHARPAPI_KEY},
        timeout=20,
    )
    resp.raise_for_status()
    log_api_usage(f"/sports/{sport_key}/events", 1, billing_month)
    data = resp.json()
    return data if isinstance(data, list) else data.get("data", [])


def fetch_draftkings_odds(sport_key: str, markets: list[str], billing_month: str) -> list[dict]:
    url = f"{API_BASE_URL}/sports/{sport_key}/odds"
    resp = requests.get(
        url,
        params={
            "api_key": SHARPAPI_KEY,
            "bookmakers": "draftkings",
            "markets": ",".join(markets),
        },
        timeout=20,
    )
    resp.raise_for_status()
    log_api_usage(f"/sports/{sport_key}/odds", len(markets), billing_month)
    data = resp.json()
    return data if isinstance(data, list) else data.get("data", [])


def compute_no_vig(outcomes: list[dict]) -> dict[str, tuple[float, float]]:
    # outcomes: [{"name": ..., "price": ...}]
    inv_probs = {}
    for o in outcomes:
        price = float(o["price"])
        if price > 1.0:
            inv_probs[o["name"]] = 1.0 / price
    total_inv = sum(inv_probs.values())
    result = {}
    for name, p in inv_probs.items():
        fair_prob = p / total_inv if total_inv > 0 else 0.0
        fair_odds = (1.0 / fair_prob) if fair_prob > 0 else 0.0
        result[name] = (round(fair_odds, 4), round(fair_prob * 100.0, 2))
    return result


def get_previous_history(event_id: str, market_key: str, outcome_name: str) -> list[dict]:
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/odds_history"
        f"?event_id=eq.{event_id}&market_key=eq.{market_key}&outcome_name=eq.{requests.utils.quote(outcome_name)}"
        f"&order=recorded_at.asc&limit=500",
        headers=SB_HEADERS,
        timeout=15,
    )
    if r.status_code != 200:
        return []
    return r.json()


def main():
    current_time = now_utc()
    billing_month = current_time.strftime("%Y-%m")
    settings = get_settings()
    if not settings:
        print("Brak rekordu w tracker_settings")
        return

    # 1. Sprawdzenie limitów API i ostrzeżeń
    monthly_limit = int(settings.get("monthly_api_limit", 500))
    warn_at_pct = int(settings.get("warn_at_pct", 80))
    stop_at_pct = int(settings.get("stop_at_pct", 95))
    used_credits = get_monthly_usage(billing_month)
    usage_pct = (used_credits / monthly_limit * 100.0) if monthly_limit > 0 else 0.0
    ntfy_topic = settings.get("ntfy_topic", "")

    if usage_pct >= stop_at_pct:
        msg = f"Osiągnięto {usage_pct:.1f}% limitu API ({used_credits}/{monthly_limit}). Odpytywanie wstrzymane."
        print(msg)
        if settings.get("stop_95_sent_month") != billing_month:
            send_ntfy(ntfy_topic, "STOP LIMIT API", msg, priority="urgent")
            log_alert("SYSTEM", "API Quota", "quota", "limit", "QUOTA_STOP", msg)
            update_settings({"stop_95_sent_month": billing_month})
        return

    if usage_pct >= warn_at_pct and settings.get("warn_80_sent_month") != billing_month:
        msg = f"Uwaga: wykorzystano {usage_pct:.1f}% limitu API ({used_credits}/{monthly_limit}) w {billing_month}."
        send_ntfy(ntfy_topic, "Ostrzeżenie limitu API", msg, priority="high")
        log_alert("SYSTEM", "API Quota", "quota", "warning", "QUOTA_WARN", msg)
        update_settings({"warn_80_sent_month": billing_month})

    # 2. Godziny ciszy (jeśli ustawione)
    q_start = settings.get("quiet_hours_start")
    q_end = settings.get("quiet_hours_end")
    if q_start is not None and q_end is not None:
        hour = current_time.hour
        in_quiet = (q_start <= hour < q_end) if q_start < q_end else (hour >= q_start or hour < q_end)
        if in_quiet:
            print("Godziny ciszy — pomijam odpytanie.")
            return

    # 3. Sprawdzenie interwału odpytań z frontendu
    interval_min = max(5, int(settings.get("polling_interval_min", 15)))
    last_run_str = settings.get("last_run_at")
    if last_run_str:
        last_run = datetime.fromisoformat(last_run_str.replace("Z", "+00:00"))
        elapsed_min = (current_time - last_run).total_seconds() / 60.0
        if elapsed_min < interval_min:
            print(f"Za wcześnie ({elapsed_min:.1f} min < {interval_min} min).")
            return

    min_books = int(settings.get("min_books_count", 20))
    sports = settings.get("active_sports") or []
    markets = settings.get("important_markets") or ["h2h"]
    use_no_vig = bool(settings.get("use_no_vig", True))
    step_thr = float(settings.get("step_threshold", 0.10))
    delta_thr_pct = float(settings.get("delta_threshold_pct", 5.0))
    alert_minmax = bool(settings.get("alert_on_min_max", True))

    update_settings({"last_run_at": current_time.isoformat()})

    for sport in sports:
        try:
            events = fetch_events_with_books_count(sport, billing_month)
        except Exception as e:
            print(f"Błąd pobierania wydarzeń dla {sport}: {e}")
            continue

        qualified_ids = set()
        books_map = {}
        for ev in events:
            ev_id = str(ev.get("id", ""))
            b_count = int(ev.get("books_count") or ev.get("bookmakers_count") or 0)
            books_map[ev_id] = b_count
            if b_count >= min_books:
                qualified_ids.add(ev_id)

        if not qualified_ids:
            continue

        try:
            odds_items = fetch_draftkings_odds(sport, markets, billing_month)
        except Exception as e:
            print(f"Błąd pobierania kursów DraftKings dla {sport}: {e}")
            continue

        for item in odds_items:
            ev_id = str(item.get("id", ""))
            if ev_id not in qualified_ids:
                continue

            title = item.get("title") or f"{item.get('home_team', '')} vs {item.get('away_team', '')}".strip()
            commence_time = item.get("commence_time")
            b_count = books_map.get(ev_id, min_books)

            # Wyciągamy wyłącznie bukmachera draftkings
            dk_book = None
            for bm in item.get("bookmakers", []):
                if str(bm.get("key", "")).lower() == "draftkings":
                    dk_book = bm
                    break
            if not dk_book:
                continue

            for mkt in dk_book.get("markets", []):
                mkt_key = mkt.get("key", "")
                if mkt_key not in markets:
                    continue

                outcomes = mkt.get("outcomes", [])
                fair_map = compute_no_vig(outcomes) if use_no_vig else {}

                for out in outcomes:
                    name = out.get("name", "")
                    raw_odds = float(out.get("price", 0.0))
                    if raw_odds <= 1.0:
                        continue

                    fair_odds, imp_prob = fair_map.get(name, (raw_odds, round(100.0 / raw_odds, 2)))
                    active_val = fair_odds if use_no_vig else raw_odds

                    prev_rows = get_previous_history(ev_id, mkt_key, name)

                    # Zapis do historii
                    requests.post(
                        f"{SUPABASE_URL}/rest/v1/odds_history",
                        headers=SB_HEADERS,
                        json={
                            "event_id": ev_id,
                            "sport_key": sport,
                            "event_title": title,
                            "commence_time": commence_time,
                            "books_count": b_count,
                            "market_key": mkt_key,
                            "outcome_name": name,
                            "raw_odds": raw_odds,
                            "fair_odds": fair_odds,
                            "implied_prob": imp_prob,
                            "recorded_at": current_time.isoformat(),
                        },
                        timeout=15,
                    )

                    if not prev_rows:
                        continue

                    prev_vals = [
                        float(r["fair_odds"]) if (use_no_vig and r.get("fair_odds")) else float(r["raw_odds"])
                        for r in prev_rows
                    ]
                    prev_val = prev_vals[-1]
                    open_val = prev_vals[0]

                    # 1. STEP
                    if abs(active_val - prev_val) >= step_thr:
                        msg = f"{title} [{mkt_key} - {name}]: STEP {prev_val:.2f} -> {active_val:.2f} (DK)"
                        send_ntfy(ntfy_topic, "Alert STEP (DraftKings)", msg)
                        log_alert(ev_id, title, mkt_key, name, "STEP", msg)

                    # 2. DELTA względem otwarcia (%)
                    if open_val > 0:
                        delta_pct = abs((active_val - open_val) / open_val) * 100.0
                        if delta_pct >= delta_thr_pct:
                            msg = f"{title} [{mkt_key} - {name}]: DELTA {delta_pct:.1f}% od otwarcia ({open_val:.2f} -> {active_val:.2f})"
                            send_ntfy(ntfy_topic, "Alert DELTA (DraftKings)", msg)
                            log_alert(ev_id, title, mkt_key, name, "DELTA", msg)

                    # 3. MIN / MAX
                    if alert_minmax:
                        if active_val < min(prev_vals):
                            msg = f"{title} [{mkt_key} - {name}]: NOWE MIN {active_val:.2f} (poprzednie min: {min(prev_vals):.2f})"
                            send_ntfy(ntfy_topic, "Nowe MIN kursu", msg)
                            log_alert(ev_id, title, mkt_key, name, "MIN", msg)
                        elif active_val > max(prev_vals):
                            msg = f"{title} [{mkt_key} - {name}]: NOWE MAX {active_val:.2f} (poprzednie max: {max(prev_vals):.2f})"
                            send_ntfy(ntfy_topic, "Nowe MAX kursu", msg)
                            log_alert(ev_id, title, mkt_key, name, "MAX", msg)


if __name__ == "__main__":
    main()
