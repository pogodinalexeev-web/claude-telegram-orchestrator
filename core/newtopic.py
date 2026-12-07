"""Кнопка «➕ новый тред» (19.10.2026, слово хозяина: «закреплённое сообщение с кнопкой
сделать новый тред»).

Закреп в общем виде лички несёт кнопку с callback_data="newtopic". Нажатие заводит
тему с временным именем «Тред ДД.ММ ЧЧ:ММ» и ставит ей метку autoname. Первое
сообщение хозяина в такой теме становится её названием (editForumTopic), метка
снимается. Беседа у темы своя с первой реплики: ключ "<chat>:t<тема>" уже есть
в ядре (botctx.ckey/tkey), отдельно ничего заводить не надо.

Закреп ставится один раз: `python3 newtopic.py pin <chat_id>` из папки ядра.
"""
import json
import sys
from datetime import datetime

from botctx import MSK, _TOPICS_LOCK, _topics_load, _topics_save, log, remember_topic_title
from tgapi import api

CALLBACK = "newtopic"
KEYBOARD = json.dumps({"inline_keyboard": [[{"text": "➕ новый тред", "callback_data": CALLBACK}]]})
PIN_TEXT = ("🧵 Новая тема разговора отдельной беседой: жми кнопку, "
            "первое сообщение в треде станет его названием.")


def _set_autoname(chat_id, thread_id, on):
    with _TOPICS_LOCK:
        d = _topics_load()
        rec = d.setdefault(f"{chat_id}:t{int(thread_id)}", {})
        if on:
            rec["autoname"] = True
        else:
            rec.pop("autoname", None)
        _topics_save(d)


def _is_autoname(chat_id, thread_id):
    with _TOPICS_LOCK:
        return bool(_topics_load().get(f"{chat_id}:t{int(thread_id)}", {}).get("autoname"))


def create(chat_id):
    """Нажатие кнопки: завести тему и позвать в неё. Закреп свою кнопку не теряет."""
    name = "Тред " + datetime.now(MSK).strftime("%d.%m %H:%M")
    res = api("createForumTopic", chat_id=chat_id, name=name)
    if not res.get("ok"):
        log(f"newtopic: createForumTopic отказ: {res.get('description')}")
        api("sendMessage", chat_id=chat_id, message_thread_id=None,
            text=f"❌ Тред не завёлся: {res.get('description') or 'без причины'}")
        return None
    tid = res["result"]["message_thread_id"]
    remember_topic_title(chat_id, tid, name)
    _set_autoname(chat_id, tid, True)
    api("sendMessage", chat_id=chat_id, message_thread_id=tid,
        text="🧵 О чём тред? Первое сообщение станет его названием.")
    log(f"newtopic: тема {tid} «{name}» заведена")
    return tid


def maybe_autoname(msg):
    """Первое сообщение в теме с меткой autoname даёт ей название. Ход не трогает."""
    try:
        chat = msg.get("chat") or {}
        chat_id, tid = chat.get("id"), msg.get("message_thread_id")
        if not (chat_id and tid) or chat.get("type") != "private":
            return
        if not _is_autoname(chat_id, tid):
            return
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            if not msg.get("voice"):
                return
            text = "Голосовое " + datetime.now(MSK).strftime("%d.%m %H:%M")
        title = " ".join(text.split())
        if len(title) > 60:
            title = title[:57].rstrip() + "…"
        res = api("editForumTopic", chat_id=chat_id, message_thread_id=tid, name=title)
        _set_autoname(chat_id, tid, False)
        if res.get("ok"):
            remember_topic_title(chat_id, tid, title)
            log(f"newtopic: тема {tid} названа «{title}»")
        else:
            log(f"newtopic: editForumTopic отказ: {res.get('description')}")
    except Exception as e:
        log(f"newtopic: maybe_autoname err: {e}")


def pin(chat_id):
    res = api("sendMessage", chat_id=chat_id, message_thread_id=None, text=PIN_TEXT, reply_markup=KEYBOARD)
    if not res.get("ok"):
        print("send:", res)
        return
    mid = res["result"]["message_id"]
    print("send ok", mid)
    print("pin:", api("pinChatMessage", chat_id=chat_id, message_id=mid, disable_notification=True))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "pin":
        pin(int(sys.argv[2]))
    else:
        print("usage: newtopic.py pin <chat_id>")
