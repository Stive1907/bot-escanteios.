import os
import json
import requests

# ================= CONFIGURAÇÃO =================
FOOTBALL_API_KEY = os.getenv("FOOTBALL_API_KEY", "")
FOOTBALL_BASE_URL = "https://5dollarfootballapi.com"
ENDPOINT_PATH = "/v1/fixtures"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# 5 ligas europeias: Premier League (39), La Liga (140), Bundesliga (78), Serie A (135), Ligue 1 (61)
LEAGUE_IDS_FILTER = {39, 140, 78, 135, 61}

# Regras do 1º Tempo
HT_MIN_MINUTE = 34
HT_MAX_MINUTE = 40
HT_MIN_CORNERS = 3
HT_MIN_SHOTS_ON_TARGET = 4

# Regras do 2º Tempo
FT_MIN_MINUTE = 77
FT_MAX_MINUTE = 87
FT_MIN_CORNERS = 7
FT_MIN_SHOTS_ON_TARGET = 8

STATE_FILE = "alertas_enviados.json"
HISTORY_FILE = "historico_jogos.json"
# ================================================


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    r = requests.post(url, json=payload, timeout=15)
    r.raise_for_status()


def extract_stat_pair(fixture, keys):
    stats = fixture.get("statistics") or fixture.get("stats") or {}
    if isinstance(stats, dict):
        for k in keys:
            val = stats.get(k)
            if isinstance(val, dict):
                h, a = val.get("home"), val.get("away")
                if isinstance(h, (int, float)) and isinstance(a, (int, float)):
                    return int(h), int(a)
    return None, None


def extract_fixtures(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "fixtures", "response", "matches"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def run():
    if not FOOTBALL_API_KEY or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Faltam chaves de ambiente (Secrets).")
        return

    headers = {
        "Authorization": f"Bearer {FOOTBALL_API_KEY}",
        "X-API-Key": FOOTBALL_API_KEY,
    }
    resp = requests.get(
        f"{FOOTBALL_BASE_URL}{ENDPOINT_PATH}",
        headers=headers,
        params={"status": "live", "include": "stats"},
        timeout=20,
    )
    if resp.status_code != 200:
        print(f"[ERRO API] HTTP {resp.status_code} -> {resp.text[:300]}")
        return

    raw_json = resp.json()
    fixtures = extract_fixtures(raw_json)
    if not fixtures:
        print("[OK] Nenhum jogo ao vivo.")
        return

    sent_alerts = set(load_json(STATE_FILE, []))
    history = load_json(HISTORY_FILE, {})
    alerts_sent = 0

    for match in fixtures:
        league = match.get("league") or {}
        league_id = league.get("id") if isinstance(league, dict) else match.get("league_id")
        if LEAGUE_IDS_FILTER and league_id not in LEAGUE_IDS_FILTER:
            continue

        minute = int(match.get("minute") or match.get("elapsed") or 0)
        fixture_id = str(match.get("id") or match.get("fixture_id") or "")

        in_ht = HT_MIN_MINUTE <= minute <= HT_MAX_MINUTE
        in_ft = FT_MIN_MINUTE <= minute <= FT_MAX_MINUTE
        if not (in_ht or in_ft):
            continue

        hc, ac = extract_stat_pair(match, ["corners", "corner_kicks", "total_corners"])
        hs, as_ = extract_stat_pair(match, ["shots_on_target", "shots_on_goal", "on_target"])
        h_shots, a_shots = extract_stat_pair(match, ["shots", "total_shots"])
        h_poss, a_poss = extract_stat_pair(match, ["possession"])
        h_da, a_da = extract_stat_pair(match, ["dangerous_attacks", "attacks_dangerous"])

        if hc is None or ac is None or hs is None or as_ is None:
            continue

        total_corners = hc + ac
        total_shots_on_target = hs + as_

        prev = history.get(fixture_id, {})
        delta_corners = (total_corners - prev["corners"]) if "corners" in prev else 0
        delta_shots = ((h_shots or 0) + (a_shots or 0) - prev["shots"]) if "shots" in prev else 0
        delta_da = ((h_da or 0) + (a_da or 0) - prev["da"]) if "da" in prev else 0

        history[fixture_id] = {
            "corners": total_corners,
            "shots": (h_shots or 0) + (a_shots or 0),
            "da": (h_da or 0) + (a_da or 0),
        }

        if in_ht:
            header = "🚨 Janela 34-40' — pressão de escanteios no 1º tempo"
            alert_key = f"{fixture_id}_HT"
            match_ok = total_corners >= HT_MIN_CORNERS and total_shots_on_target >= HT_MIN_SHOTS_ON_TARGET
        else:
            header = "🚨 Janela 77-87' — pressão de escanteios no fim do jogo"
            alert_key = f"{fixture_id}_FT"
            match_ok = total_corners >= FT_MIN_CORNERS and total_shots_on_target >= FT_MIN_SHOTS_ON_TARGET

        if match_ok and alert_key not in sent_alerts:
            home_obj = match.get("home_team") or match.get("home")
            away_obj = match.get("away_team") or match.get("away")
            home_name = home_obj.get("name", "Casa") if isinstance(home_obj, dict) else (match.get("home_name") or "Casa")
            away_name = away_obj.get("name", "Fora") if isinstance(away_obj, dict) else (match.get("away_name") or "Fora")
            league_name = league.get("name") if isinstance(league, dict) else (match.get("league_name") or "Liga")

            score = match.get("score") or {}
            hg = score.get("home", match.get("goals_home", "?"))
            ag = score.get("away", match.get("goals_away", "?"))

            poss_line = f"Posse: {h_poss}% x {a_poss}%\n" if h_poss is not None and a_poss is not None else ""
            shots_total_line = f" (total {h_shots} x {a_shots})" if h_shots is not None and a_shots is not None else ""

            if h_da is not None and a_da is not None and minute > 0:
                rate_h = round(h_da / minute, 1)
                rate_a = round(a_da / minute, 1)
                da_line = f"Ataques perigosos: {h_da} x {a_da} ({rate_h}/min x {rate_a}/min)\n"
            else:
                da_line = ""

            delta_line = f"Últimos ciclos: +{max(0, delta_corners)} escanteios, +{max(0, delta_da)} ataques perigosos, +{max(0, delta_shots)} chutes\n"

            msg = (
                f"{header}\n\n"
                f"{home_name} {hg}x{ag} {away_name} · {league_name} · {minute}'\n"
                f"Escanteios: {total_corners} ({hc}x{ac})\n"
                f"{poss_line}"
                f"Chutes ao gol: {hs} x {as_}{shots_total_line}\n"
                f"{da_line}"
                f"{delta_line}\n"
                f"Football data by 5DollarFootballAPI"
            )

            send_telegram(msg)
            sent_alerts.add(alert_key)
            alerts_sent += 1

    save_json(STATE_FILE, sorted(list(sent_alerts)))
    save_json(HISTORY_FILE, history)
    print(f"[OK] Ciclo concluído. Alertas enviados: {alerts_sent}")


if __name__ == "__main__":
    run()
