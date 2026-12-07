"""pult.py — пульт бота: движок, модель и усилие кнопками (08.10.2026).

Слово хозяина стенда 08.10.2026 17:23: «нужен пульт с выбором модели… Это будет общее
ядро… У троих есть выбор, у остальных только Опус. Но можно выбрать модель, усилия.
Делай пульт».

Как устроено:
- Команда `/model` (она же `/pult`) присылает сообщение с кнопками. Тап правит выбор
  и перерисовывает то же сообщение, нового хода модели не заводит.
- Движок: строка «Клод / Кодекс» есть только там, где лежит переходник Кодекса
  (`engine.codex_available()`). У остальных ботов её нет, движок всегда Клод.
- Модель и усилие пишутся в тот же файл, откуда ядро их и так читает:
  у Клода `settings_json` профиля, у Кодекса `bot-codex/model.json`
  (`engine.bin_and_settings`). Остальные поля файла (крюки, followup) не трогаются.
- Применяется со следующего сообщения: `claude_run` видит, что у живого резидента
  модель или усилие не те, гасит его в начале хода и поднимает новый с той же беседой.
"""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path

import engine
import meters
from botctx import CACHE_DIR, PROFILE, chat_title, log, topic_label
import pult_speed

CLAUDE_MODELS = [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5")]
CODEX_MODELS = [("gpt-6.2-sol", "GPT-6.2 Sol")]
EFFORTS = {
    "claude": ["low", "medium", "high", "xhigh", "max"],
    "codex": ["low", "medium", "high"],
}
EFFORT_RU = {"low": "низкое", "medium": "среднее", "high": "высокое",
             "xhigh": "очень высокое", "max": "максимум"}
ENGINE_RU = {"claude": "Клод", "codex": "Кодекс"}
COMMANDS = ("/model", "/pult")
_MODEL_SETTINGS_LOCK = threading.Lock()


def models(eng):
    return CODEX_MODELS if eng == "codex" else CLAUDE_MODELS


def _path(eng):
    return Path(engine.bin_and_settings(eng)[1])


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return {}


def _write(path, cfg):
    path = Path(path)
    tmp = path.with_name(path.name + ".pult-tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    try:
        os.chmod(tmp, path.stat().st_mode & 0o777)
    except FileNotFoundError:
        pass
    tmp.replace(path)


def scoped_profile():
    return Path(PROFILE.get("secrets_dir") or "").name in pult_speed.PROFILES


def speed_available():
    return scoped_profile() and engine.codex_available()


def _conversation_choices(owner):
    default = str(owner or PROFILE.get("owner_uid") or "")
    topics = pult_speed.read(CACHE_DIR / "topics.json")
    keys = set(topics)
    for path in (*engine.SESSIONS.values(), CACHE_DIR / "chats.json"):
        keys.update(pult_speed.read(path))
    keys = [key for key in sorted(keys) if pult_speed.KEY.fullmatch(key) and key != default]
    choices = [(default, "Моя личка")]
    for key in keys:
        chat, _, thread = key.partition(":t")
        name = chat_title(int(chat)) or ("Личка " + chat if not chat.startswith("-") else "Группа " + chat)
        if chat == default:
            name = "Моя личка"
        if thread:
            name += " · " + topic_label(int(chat), int(thread))
        choices.append((key, name))
    return choices


def state(conversation=None):
    """(движок, модель, усилие) как их сейчас увидит следующий ход."""
    eng = engine.stored(conversation)
    cfg = _read(_path(eng))
    return eng, cfg.get("model") or "", cfg.get("effort") or "medium"


def model_label(eng, model):
    base = (model or "").split("[", 1)[0]
    for mid, name in models(eng):
        if base == mid:
            return name
    return model or "по умолчанию"


def render(conversation=None):
    """Текст и клавиатура пульта."""
    eng, model, effort = state(conversation)
    text = (f"🎛 Пульт\n\n"
            f"Движок: {ENGINE_RU[eng]}\n"
            f"Модель: {model_label(eng, model)}\n"
            f"Усилие: {EFFORT_RU.get(effort, effort)}\n\n"
            f"Меняется со следующего сообщения, беседа сохраняется.")
    rows = []
    if engine.codex_available():
        rows.append([{"text": ("✓ " if eng == e else "") + ENGINE_RU[e],
                      "callback_data": f"pult:e:{e}"} for e in ("claude", "codex")])
    base = (model or "").split("[", 1)[0]
    ms = models(eng)
    if len(ms) > 1:
        rows.append([{"text": ("✓ " if base == mid else "") + name,
                      "callback_data": f"pult:m:{i}"} for i, (mid, name) in enumerate(ms)])
    effs = EFFORTS[eng]
    btns = [{"text": ("✓ " if effort == f else "") + EFFORT_RU[f],
             "callback_data": f"pult:f:{f}"} for f in effs]
    rows.extend(btns[i:i + 3] for i in range(0, len(btns), 3))
    if conversation is not None and speed_available() and eng == "codex":
        fast = pult_speed.enabled(CACHE_DIR, engine._key_str(conversation))
        rows.append([{"text": "⚡ Выключить Fast" if fast else "⚡ Включить Fast",
                      "callback_data": "pult:s:standard" if fast else "pult:s:fast"}])
    rows.append([{"text": "✖ закрыть", "callback_data": "pult:x"}])
    return text, {"inline_keyboard": rows}


def apply(data, conversation=None):
    """Разобрать `pult:...` и записать выбор. Возвращает True, если пульт надо
    перерисовать, False, если его закрыли. Чужое и битое молча пропускает."""
    parts = (data or "").split(":")
    if len(parts) < 2 or parts[0] != "pult":
        return True
    kind, val = parts[1], (parts[2] if len(parts) > 2 else "")
    if kind == "x":
        return False
    if kind == "e":
        if val in ENGINE_RU and engine.codex_available() and engine.stored(conversation) != val:
            if conversation is not None:
                engine.set_for(conversation, val, reason="pult")
            else:
                engine.set_engine(val, reason="pult")
        return True
    eng = engine.stored(conversation)
    if kind == "s":
        if conversation is not None and speed_available() and eng == "codex" and val in ("fast", "standard"):
            legacy = None if _model_only() else engine._bridge().with_name("session-service-tiers.json")
            pult_speed.set_speed(CACHE_DIR, engine._key_str(conversation), val == "fast", legacy)
        return True
    path = _path(eng)
    cfg = _read(path)
    if kind == "m":
        ms = models(eng)
        if not val.isdigit() or int(val) >= len(ms):
            return True
        new = ms[int(val)][0]
        old = cfg.get("model") or ""
        # Хвост вроде «[1m]» (большое окно) при смене модели переносим как был.
        tail = old[len(old.split("[", 1)[0]):] if eng == "claude" else ""
        cfg["model"] = new + tail
    elif kind == "f":
        if val not in EFFORTS[eng]:
            return True
        cfg["effort"] = val
    else:
        return True
    _write(path, cfg)
    log(f"pult: {eng} {kind}={val} → {path}")
    return True


# --- Мини-приложение (08.10.2026, слово хозяина стенда 17:27: «супер отдельная кнопка, которая
# открывает мини-ап и никаких слэш-команд») ---
# Кнопка у поля ввода (setChatMenuButton, тип web_app) открывает PAGE_HTML. Страница шлёт
# на `api` строку initData, которую ей выдал сам Telegram, и действие в том же виде, что
# у кнопок сообщения («pult:f:high»). Подпись initData проверяется токеном бота, так что
# подделать вход без токена нельзя; дальше ядро пускает только тех, кто в allowlist.
INIT_DATA_MAX_AGE = 24 * 3600


def check_init_data(init_data, token, max_age=INIT_DATA_MAX_AGE, now=None):
    """Пользователь из initData мини-приложения, если подпись Telegram верна и не
    протухла. Иначе None. Алгоритм из документации Telegram (WebAppData)."""
    try:
        pairs = urllib.parse.parse_qsl(init_data or "", keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    got = data.pop("hash", "")
    if not got or not token:
        return None
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        return None
    try:
        if (now or time.time()) - int(data.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(data.get("user") or "{}")
    except (ValueError, TypeError):
        return None
    return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None


def _bar(used):
    used = max(0.0, min(1.0, float(used or 0)))
    return round(used * 100)


def meters_view(chat_id):
    """Полоски для страницы: [{title, pct, note}], сначала расход, потом контекст."""
    snap = meters.snapshot(chat_id, codex=engine.codex_available())
    rows = []
    c = snap.get("claude") or {}
    for key, title in (("five_hour", "Клод, 5 часов"), ("seven_day", "Клод, неделя")):
        w = c.get(key)
        if w:
            rows.append({"group": "Расход", "title": title, "pct": _bar(w.get("used")),
                         "resets": w.get("resets") or 0})
    cx = snap.get("codex")
    if cx and cx.get("week"):
        w = cx["week"]
        rows.append({"group": "Расход", "title": "Кодекс, неделя", "pct": _bar(w.get("used")),
                     "resets": w.get("resets") or 0})
    ctx = snap.get("ctx")
    if ctx and ctx.get("tokens"):
        win = ctx.get("window") or 0
        rows.append({"group": "Контекст",
                     "title": f"Беседа, {ENGINE_RU.get(ctx.get('engine'), '')}".rstrip(", "),
                     "pct": _bar(ctx["tokens"] / win) if win else None,
                     "tokens": ctx["tokens"], "window": win})
    return rows


# Доски «Лимиты · Деньги · Машина» (18.10.2026, слово хозяина стенда 23:21: «чтобы они были
# красивые, функциональные… метрики должны быть там реальные»). Цифры собирает внешний сборщик
# (у хозяина стенда `.claude/pult/dash/collect.py` хранилища) в <cache_dir>/dash.json; ядро только
# читает файл и, если он старше минуты, будит сборщик по ссылке ~/.config/claude-tg/dash-collect.
# Нет файла, значит нет и досок: у ботов друзей страница остаётся прежней.
DASH_FILE = meters.METERS_FILE.parent / "dash.json"
DASH_CMD = Path.home() / ".config" / "claude-tg" / "dash-collect"
DASH_STALE = 60


def dash_refresh():
    """Кнопка «обновить»: пересобрать цифры сейчас, мимо всех кэшей, и дождаться."""
    if not DASH_CMD.exists():
        return
    try:
        import subprocess
        subprocess.run(["python3", str(DASH_CMD)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=45, env=dict(os.environ, DASH_FORCE="1"))
    except (OSError, subprocess.SubprocessError) as e:
        log(f"pult dash refresh error: {e}")


def dash_view():
    try:
        age = time.time() - DASH_FILE.stat().st_mtime
    except OSError:
        age = None
    if DASH_CMD.exists() and (age is None or age > DASH_STALE):
        try:
            import subprocess
            subprocess.Popen(["python3", str(DASH_CMD)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log(f"pult dash collect error: {e}")
    if age is None:
        return None
    try:
        return json.loads(DASH_FILE.read_text())
    except (OSError, ValueError):
        return None


DASH_SEARCH = Path.home() / ".config" / "claude-tg" / "dash-search"
DASH_DOC = Path.home() / ".config" / "claude-tg" / "dash-doc"
DASH_SAVE = Path.home() / ".config" / "claude-tg" / "dash-save"


def dash_doc(path):
    """Текст заметки для чтения прямо в пульте: внешний скрипт отдаёт JSON {path, text}
    и сам решает, что закрыто. Нет скрипта, значит нет документа."""
    if not DASH_DOC.exists():
        return {"error": "чтение документов не настроено"}
    try:
        import subprocess
        r = subprocess.run(["python3", str(DASH_DOC), path[:400]], capture_output=True, text=True, timeout=15)
        return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log(f"pult dash doc error: {e}")
        return {"error": "документ не открылся"}


def dash_save(req):
    """Сохранение документа из вкладки «Показ» (19.10.2026, слово хозяина стенда 14:30: «чтоб он
    был редактируемый»). Внешний скрипт получает JSON {path, text, mt} и сам решает, что можно
    писать и не затёр ли кто файл после открытия. Нет скрипта, значит запись закрыта."""
    if not DASH_SAVE.exists():
        return {"error": "запись документов не настроена"}
    try:
        import subprocess
        r = subprocess.run(["python3", str(DASH_SAVE)], input=json.dumps(req, ensure_ascii=False),
                           capture_output=True, text=True, timeout=15)
        return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log(f"pult dash save error: {e}")
        return {"error": "не сохранилось"}


def dash_search(q):
    """Смысловой поиск для вкладки «Мозг»: внешний скрипт отдаёт JSON со списком находок.
    Нет скрипта, значит пусто."""
    if not DASH_SEARCH.exists():
        return []
    try:
        import subprocess
        r = subprocess.run(["python3", str(DASH_SEARCH), q[:200]], capture_output=True, text=True, timeout=25)
        found = json.loads(r.stdout or "[]")
        return found if isinstance(found, list) else []
    except Exception as e:
        log(f"pult dash search error: {e}")
        return []


def _model_only():
    return Path(PROFILE.get("secrets_dir") or "").name == "claude-tg-beta"


def webapp_state(chat_id=None, conversation=None, choices=None):
    """Состояние для страницы: что выбрано и из чего выбирать."""
    eng, model, effort = state(conversation)
    base = (model or "").split("[", 1)[0]
    return {
        "dash": None if _model_only() else dash_view(),
        "meters": {} if _model_only() else meters_view(chat_id),
        "conversation": engine._key_str(conversation) if conversation is not None else None,
        "conversations": choices or [],
        "engine": eng,
        "engines": ([[e, ENGINE_RU[e]] for e in ("claude", "codex")]
                    if engine.codex_available() else []),
        "model": base,
        "model_label": model_label(eng, model),
        "models": [[i, mid, name] for i, (mid, name) in enumerate(models(eng))],
        "fast_available": speed_available(),
        "fast_enabled": bool(eng == "codex" and speed_available() and conversation is not None
                             and pult_speed.enabled(CACHE_DIR, engine._key_str(conversation))),
        "effort": effort,
        "efforts": [[f, EFFORT_RU[f]] for f in EFFORTS[eng]],
    }


def webapp_api(body, token, allowed):
    """Обработка запроса страницы. body: dict {initData, action?}.
    Возвращает (код, ответ)."""
    user = check_init_data((body or {}).get("initData", ""), token)
    if user is None:
        return 401, {"ok": False, "error": "bad initData"}
    if user["id"] not in allowed:
        return 403, {"ok": False, "error": "not allowed"}
    choices = _conversation_choices(user["id"]) if scoped_profile() else []
    conversation = None
    if choices:
        key = body.get("conversation") or choices[0][0]
        if not isinstance(key, str) or key not in dict(choices):
            return 400, {"ok": False, "error": "unknown conversation"}
        conversation = pult_speed.chat_key(key)
    if _model_only() and any(body.get(field) for field in ("q", "doc", "save")):
        return 404, {"ok": False, "error": "not available"}
    q = (body or {}).get("q")
    if isinstance(q, str) and q.strip():
        return 200, {"ok": True, "found": dash_search(q.strip())}
    doc = (body or {}).get("doc")
    if isinstance(doc, str) and doc.strip():
        return 200, {"ok": True, "doc": dash_doc(doc.strip())}
    save = (body or {}).get("save")
    if isinstance(save, dict) and isinstance(save.get("text"), str):
        res = dash_save({k: save.get(k) for k in ("path", "text", "mt")})
        log(f"pult webapp: uid={user['id']} save {str(save.get('path'))[:80]} → {'ok' if res.get('ok') else res.get('error')}")
        return 200, {"ok": True, "saved": res}
    if (body or {}).get("refresh") is True and not _model_only():
        dash_refresh()
    action = (body or {}).get("action") or ""
    if action:
        if not isinstance(action, str) or not action.startswith("pult:") or action == "pult:x":
            return 400, {"ok": False, "error": "bad action"}
        if action.startswith("pult:s:"):
            if not speed_available() or conversation is None or engine.stored(conversation) != "codex":
                return 400, {"ok": False, "error": "Быстрый режим доступен в Codex"}
            if action not in ("pult:s:fast", "pult:s:standard"):
                return 400, {"ok": False, "error": "bad speed"}
        with _MODEL_SETTINGS_LOCK:
            apply(action, conversation)
        log(f"pult webapp: uid={user['id']} {action} conversation={conversation}")
    return 200, {"ok": True, "state": webapp_state(user["id"], conversation, choices)}


PAGE_HTML = (Path(__file__).with_name("pult_page.html")).read_text(encoding="utf-8")
