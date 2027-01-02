import os
import json
import sys
import time

import requests

# ================= CONFIGURAÇÃO =================
FOOTBALL_API_KEY = os.getenv("FOOTBALL_API_KEY", "")
# Base correta da 5DollarFootballAPI (o subdomínio "api." é obrigatório).
FOOTBALL_BASE_URL = "https://api.5dollarfootballapi.com/v1"
ENDPOINT_PATH = "/fixtures"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# 5 ligas europeias, filtradas pelo nome retornado por esta API.
# (Os IDs numéricos de outra API, como 39/140/78/135/61, não valem aqui.)
# Nomes normalizados (sem espaços nem país entre parênteses), porque a
# API retorna, por exemplo, "Bundesliga (Alemanha)" e "Serie A (Itália)".
# IDs oficiais das cinco ligas na página de cobertura da API.
LEAGUE_IDS_FILTER = {
    4160026622,  # Premier League (Inglaterra)
    4212821298,  # La Liga (Espanha)
    3405541143,  # Serie A (Itália)
    686337048,   # Bundesliga (Alemanha)
    3614399544,  # Ligue 1 (França)
}
LEAGUE_NAMES_FILTER = {
    "premierleague",
    "laliga",
    "bundesliga",
    "seriea",
    "ligue1",
}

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

# Checagem rápida: o workflow roda a cada 5 minutos, mas quando um jogo
# está perto ou dentro de uma janela de alerta, o bot checa a cada
# 1 minuto até a janela fechar ou o alerta sair. Fora das janelas,
# ele não gasta consultas extras da API.
FAST_POLL_SECONDS = 60
MAX_POLLS_PER_RUN = 20
# O agendamento do GitHub Actions atrasa muito (rodou só a cada ~6h,
# mesmo com cron de 5 min). Por isso, no workflow o bot fica acordado
# por BOT_RUNTIME_MINUTES, checando a cada BOT_CYCLE_SECONDS.
BOT_RUNTIME_MINUTES = float(os.environ.get("BOT_RUNTIME_MINUTES", "0"))
BOT_CYCLE_SECONDS = int(os.environ.get("BOT_CYCLE_SECONDS", "240"))
HT_FAST_FROM_MINUTE = 32
FT_FAST_FROM_MINUTE = 75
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
        "disable_web_page_preview": True,
    }
    r = requests.post(url, json=payload, timeout=15)
    r.raise_for_status()


def normalize_league_name(name):
    base = str(name).split("(")[0].lower()
    return "".join(ch for ch in base if ch.isalnum())


def pair_from(container, key):
    """Lê um par {"home": x, "away": y} de um dicionário da API."""
    if not isinstance(container, dict):
        return None, None
    val = container.get(key)
    if isinstance(val, dict):
        h, a = val.get("home"), val.get("away")
        if isinstance(h, (int, float)) and isinstance(a, (int, float)):
            return h, a
    return None, None


def parse_minute(match):
    """Nesta API o minuto vem em status_code (ex.: "67", "half", "full")."""
    raw = match.get("status_code")
    if raw is None:
        raw = match.get("minute") or match.get("elapsed")
    try:
        return int(str(raw).strip().rstrip("'"))
    except (TypeError, ValueError):
        return None


class ApiError(Exception):
    pass


class RateLimited(ApiError):
    pass


def fetch_live_fixtures(headers):
    fixtures = []
    page = 1
    while True:
        resp = requests.get(
            f"{FOOTBALL_BASE_URL}{ENDPOINT_PATH}",
            headers=headers,
            params={
                "status": "live",
                "include": "stats",
                "per_page": 50,
                "page": page,
            },
            timeout=20,
        )
        if resp.status_code == 429:
            raise RateLimited("Limite de consultas da API atingido (HTTP 429).")
        if resp.status_code != 200:
            # Falha de verdade: o Actions precisa ficar vermelho, não verde.
            raise ApiError(f"HTTP {resp.status_code} -> {resp.text[:300]}")

        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(data, list):
            raise ApiError(f"Resposta inesperada: {str(payload)[:300]}")

        fixtures.extend(data)
        pagination = payload.get("pagination") or {}
        if not pagination.get("has_more"):
            return fixtures
        page += 1


def check_once(headers, sent_alerts, history):
    """Uma checagem completa. Retorna (jogos, nas janelas, alertas, checar de novo em 1 min?)."""
    fixtures = fetch_live_fixtures(headers)
    alerts_sent = 0
    checked = 0
    fast_candidates = set()

    for match in fixtures:
        league = match.get("league") or {}
        league_name = league.get("name", "Liga") if isinstance(league, dict) else "Liga"
        league_id = league.get("id") if isinstance(league, dict) else None
        if league_id not in LEAGUE_IDS_FILTER and normalize_league_name(league_name) not in LEAGUE_NAMES_FILTER:
            continue

        minute = parse_minute(match)
        if minute is None:
            continue
        fixture_id = str(match.get("id") or "")
        if not fixture_id:
            continue

        # Jogo perto ou dentro de uma janela, ainda sem alerta:
        # vale checar de novo em 1 minuto em vez de esperar 5.
        if HT_FAST_FROM_MINUTE <= minute <= HT_MAX_MINUTE and f"{fixture_id}_HT" not in sent_alerts:
            fast_candidates.add(f"{fixture_id}_HT")
        if FT_FAST_FROM_MINUTE <= minute <= FT_MAX_MINUTE and f"{fixture_id}_FT" not in sent_alerts:
            fast_candidates.add(f"{fixture_id}_FT")

        in_ht = HT_MIN_MINUTE <= minute <= HT_MAX_MINUTE
        in_ft = FT_MIN_MINUTE <= minute <= FT_MAX_MINUTE
        if not (in_ht or in_ft):
            continue
        checked += 1

        # Escanteios vêm direto no jogo; o restante, em "statistics".
        hc, ac = pair_from(match, "corners")
        stats = match.get("statistics") or {}
        hs, as_ = pair_from(stats, "shots_on_target")
        h_off, a_off = pair_from(stats, "shots_off_target")
        h_poss, a_poss = pair_from(stats, "possession")
        h_da, a_da = pair_from(stats, "dangerous_attacks")

        if hc is None or ac is None or hs is None or as_ is None:
            print(f"[AVISO] Jogo {fixture_id} sem escanteios/chutes ao gol ainda.")
            continue

        hc, ac, hs, as_ = int(hc), int(ac), int(hs), int(as_)
        h_shots = int(hs + h_off) if h_off is not None else None
        a_shots = int(as_ + a_off) if a_off is not None else None

        total_corners = hc + ac
        total_shots_on_target = hs + as_

        prev = history.get(fixture_id, {})
        has_prev = "corners" in prev
        delta_corners = total_corners - prev["corners"] if has_prev else 0
        delta_shots = (
            (h_shots or 0) + (a_shots or 0) - prev.get("shots", 0) if has_prev else 0
        )
        delta_da = (
            (h_da or 0) + (a_da or 0) - prev.get("da", 0) if has_prev else 0
        )

        history[fixture_id] = {
            "corners": total_corners,
            "shots": (h_shots or 0) + (a_shots or 0),
            "da": (h_da or 0) + (a_da or 0),
        }

        if in_ht:
            header = "🚨 Janela 34-40' — pressão de escanteios no 1º tempo"
            alert_key = f"{fixture_id}_HT"
            match_ok = (
                total_corners >= HT_MIN_CORNERS
                and total_shots_on_target >= HT_MIN_SHOTS_ON_TARGET
            )
        else:
            header = "🚨 Janela 77-87' — pressão de escanteios no fim do jogo"
            alert_key = f"{fixture_id}_FT"
            match_ok = (
                total_corners >= FT_MIN_CORNERS
                and total_shots_on_target >= FT_MIN_SHOTS_ON_TARGET
            )

        if match_ok and alert_key not in sent_alerts:
            teams = match.get("teams") or {}
            home_name = (teams.get("home") or {}).get("name", "Casa")
            away_name = (teams.get("away") or {}).get("name", "Fora")
            goals = match.get("goals") or {}
            hg = goals.get("home") if goals.get("home") is not None else "?"
            ag = goals.get("away") if goals.get("away") is not None else "?"

            tempo = "1º tempo" if in_ht else "2º tempo"
            titulo = "ESCANTEIOS HT" if in_ht else "ESCANTEIOS FT"
            linhas = [
                f"🤖 ⛳️ {titulo} ⛳️",
                "",
                f"🏟️ {home_name} {hg}-{ag} {away_name}",
                f"🏆 {league_name}",
                f"⏱️ {minute}' · {tempo}",
                "",
                "🔥 PRESSÃO & DOMÍNIO",
            ]
            if h_da is not None and a_da is not None and (h_da + a_da) > 0:
                sup_h = round(100 * h_da / (h_da + a_da))
                linhas.append(f"⚖️ Sup.: {sup_h}% x {100 - sup_h}%")
            if h_poss is not None and a_poss is not None:
                linhas.append(f"📈 Posse: {int(h_poss)}% x {int(a_poss)}%")
            linhas.append(f"🥅 No gol: {hs} x {as_}")
            if h_shots is not None and a_shots is not None:
                linhas.append(f"👟 Finaliz.: {h_shots} x {a_shots}")
            if h_da is not None and a_da is not None and minute > 0:
                linhas.append(
                    f"🚀 Ataques perigosos: {int(h_da)} x {int(a_da)} "
                    f"({round(h_da / minute, 1)}/min x {round(a_da / minute, 1)}/min)"
                )
            linhas.append(f"⛳ Esc.: {hc} x {ac} (total {total_corners})")
            if has_prev:
                linhas.append(
                    f"⏱️ Últimos ciclos: +{max(0, delta_corners)} esc., "
                    f"+{max(0, int(delta_da))} ataques perigosos, "
                    f"+{max(0, delta_shots)} chutes"
                )
            linhas += ["", "Football data by 5DollarFootballAPI"]
            msg = "\n".join(linhas)

            try:
                send_telegram(msg)
            except requests.RequestException as exc:
                # Não marca como enviado: tenta de novo no próximo ciclo.
                print(f"[ERRO TELEGRAM] Jogo {fixture_id}: {exc}")
                continue
            sent_alerts.add(alert_key)
            fast_candidates.discard(alert_key)
            alerts_sent += 1

    save_json(STATE_FILE, sorted(sent_alerts))
    save_json(HISTORY_FILE, history)
    return len(fixtures), checked, alerts_sent, bool(fast_candidates)


def run():
    missing = [
        name
        for name, value in (
            ("FOOTBALL_API_KEY", FOOTBALL_API_KEY),
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
        )
        if not value
    ]
    if missing:
        print(f"Faltam Secrets no GitHub: {', '.join(missing)}")
        sys.exit(1)

    headers = {"Authorization": f"Bearer {FOOTBALL_API_KEY}"}
    sent_alerts = set(load_json(STATE_FILE, []))
    history = load_json(HISTORY_FILE, {})
    total_alerts = 0
    deadline = time.time() + BOT_RUNTIME_MINUTES * 60

    while True:
        for poll in range(1, MAX_POLLS_PER_RUN + 1):
            try:
                fixtures_count, checked, alerts_sent, needs_fast_poll = check_once(
                    headers, sent_alerts, history
                )
            except RateLimited as exc:
                save_json(STATE_FILE, sorted(sent_alerts))
                save_json(HISTORY_FILE, history)
                print(f"[AVISO] {exc}")
                break
            except ApiError as exc:
                save_json(STATE_FILE, sorted(sent_alerts))
                save_json(HISTORY_FILE, history)
                print(f"[ERRO API] {exc}")
                if BOT_RUNTIME_MINUTES <= 0:
                    sys.exit(1)
                break

            total_alerts += alerts_sent
            print(
                f"[OK] Checagem {poll}: jogos ao vivo: {fixtures_count}, "
                f"nas janelas: {checked}, alertas enviados: {alerts_sent}"
            )
            if not needs_fast_poll or poll == MAX_POLLS_PER_RUN:
                break
            print(f"[OK] Jogo em janela: nova checagem em {FAST_POLL_SECONDS}s.")
            time.sleep(FAST_POLL_SECONDS)

        remaining = deadline - time.time()
        if BOT_RUNTIME_MINUTES <= 0 or remaining <= 0:
            break
        wait = min(BOT_CYCLE_SECONDS, remaining)
        print(f"[OK] Próximo ciclo em {int(wait)}s.")
        time.sleep(wait)

    print(f"[OK] Ciclo concluído. Alertas enviados no total: {total_alerts}")

if __name__ == "__main__":
    run()
