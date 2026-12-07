"""ResidentClaude — долгоживущий процесс `claude -p --input-format stream-json`.

Идея: вместо `subprocess.Popen` на каждый ход бота держать один процесс на chat_id.
Холодный старт (~6с на VPS) платится один раз при создании, второй и последующие
ходы — без оверхеда Node.js + загрузки claude-binary + MCP-серверов.

Жизненный цикл:
  rc = ResidentClaude(system_prompt=..., model="claude-opus-4-7", cwd=...)
  rc.start()                       # spawn Popen, дождаться init-события
  events = rc.send_and_collect("привет")  # генератор JSON-событий до result
  rc.is_alive() -> bool
  rc.close()                       # закрыть stdin, дождаться выхода
  rc.kill()                        # SIGKILL (для кнопки СТОП)

После kill() инстанс мёртв — нужен новый ResidentClaude (с --resume старого sid если
надо сохранить историю).
"""

import json
import os
import queue
import subprocess
import threading
import time
from typing import Iterator, Optional

# Общее ядро скиллов (08.10.2026, слово хозяина стенда: «общее ядро скиллов, которые всем
# подгружаются… после перезапуска бота»). Папка-дополнение Claude Code, одна на
# всех ботов сервера; что лежит в её skills/, видно каждому боту как lab-skills:<имя>.
# Нет папки или её манифеста — флага нет, бот живёт как жил.
PLUGIN_DIRS_DEFAULT = "/opt/lab-skills"


def shared_plugin_dirs() -> list:
    raw = os.environ.get("TGBOT_PLUGIN_DIRS", PLUGIN_DIRS_DEFAULT)
    return [d for d in raw.split(":")
            if d and os.path.isfile(os.path.join(d, ".claude-plugin", "plugin.json"))]


class ResidentClaude:
    def __init__(
        self,
        claude_bin: str,
        system_prompt: str,
        cwd: str,          # без значения по умолчанию: забыть = писать в чужую папку
        model: str = "claude-opus-4-7",
        resume_sid: Optional[str] = None,
        env_extra: Optional[dict] = None,
        disallowed_tools: str = "",
        permission_mode: str = "bypassPermissions",
        effort: str = "medium",
        name: Optional[str] = None,
    ):
        self.claude_bin = claude_bin
        self.system_prompt = system_prompt
        self.model = model
        self.effort = effort
        self.cwd = cwd
        self.resume_sid = resume_sid
        self.env_extra = env_extra or {}
        self.disallowed_tools = disallowed_tools
        self.permission_mode = permission_mode
        # 08.10.2026: имя беседы в списке Claude Code (`claude --name`, в jsonl запись
        # custom-title). Ставится только резиденту темы, у прочих флага нет.
        self.name = name

        self.proc: Optional[subprocess.Popen] = None
        self.session_id: Optional[str] = resume_sid
        self.started_at: Optional[float] = None
        self._lock = threading.Lock()
        self._interrupt_seq = 0

        # 2026-07-02: единый читатель stdout. Раньше stdout читал только
        # send_and_collect — ходы, начатые самим harness'ом (будильники
        # фоновых агентов), копились в трубе и вываливались с отставанием
        # при следующем сообщении хозяина. Теперь читает ОДИН поток всегда;
        # «ничейные» ходы отдаются сразу через self.on_stray.
        self._q: Optional[queue.Queue] = None
        self._consumer_active = False
        self._turn_open = False          # читатель сейчас внутри ничейного хода
        self._stray_buf: list = []
        self._last_line_at = time.time()
        self.on_stray = None             # callback(list_of_events) — ставит бот
        # 22.10.2026 (слово хозяина стенда 15:42–15:45: «убери все костыли… только досыл»): счёт
        # сообщений. Движок с --replay-user-messages возвращает каждое наше сообщение
        # эхом (isReplay) в тот момент, когда берёт его в работу. Разговор кончился,
        # когда пришёл result и все записанные нами сообщения (первое + досланные)
        # уже подтверждены. Ни таймеров ожидания, ни «чужих» ходов.
        self.replay = False              # движок подтверждает сообщения эхом
        self._state = threading.Lock()   # счёт и флаг консюмера меняются только под ним
        self._written = 0                # сколько наших сообщений записано в этом разговоре
        self._acked = 0                  # сколько из них движок подтвердил
        self._results = 0                # result-ов в разговоре (для движка без эха)
        self._results_need = 1
        self._end_on_result = False      # ⏹СТОП: разговор кончается на ближайшем result

    def _build_cmd(self) -> list:
        cmd = [
            self.claude_bin, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", self.model,
            "--effort", self.effort,
            "--verbose",
            "--include-partial-messages",
        ]
        # Клод отдаёт эхо сам флагом CLI. Codex bridge с 11.11.2026 синтезирует
        # такое же user/isReplay после принятого turn/start или turn/steer.
        engine = getattr(self, "engine", "claude")
        native_replay = engine == "claude"
        self.replay = native_replay or engine in ("codex", "api")
        if native_replay:
            cmd += ["--replay-user-messages"]
        cmd += [
            "--append-system-prompt", self.system_prompt,
            "--permission-mode", self.permission_mode,
        ]
        if self.disallowed_tools:
            cmd += ["--disallowedTools", self.disallowed_tools]
        if self.resume_sid:
            cmd += ["--resume", self.resume_sid]
        if getattr(self, "name", None):
            cmd += ["--name", self.name]
        for d in shared_plugin_dirs():
            cmd += ["--plugin-dir", d]
        return cmd

    def start(self) -> None:
        """Spawn the Popen. Не блокируется на init-событие — claude молчит на stdout,
        пока не получит первый user-message в stdin. init/session_id придут потоком
        в первый send_and_collect()."""
        # Метка для крюков внутри claude: git-синхру ведёт ядро бота (pull до хода,
        # commit+push после), sync-pull.sh при этой метке выходит сразу — иначе на
        # каждый ход шёл двойной git (замер 28.08: крюк 7с под срезанной квотой).
        env = {**os.environ, **self.env_extra, "CLAUDE_TG_BOT": "1"}
        self.proc = subprocess.Popen(
            self._build_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.cwd,
            bufsize=1,
            text=True,
        )
        self.started_at = time.time()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        """Единственный читатель stdout. Активный ход → события в очередь
        консюмеру; ничейный ход (никто не ждёт) → копим и на result отдаём
        через on_stray НЕМЕДЛЕННО. Ничего не копится в трубе."""
        while True:
            try:
                line = self.proc.stdout.readline()
            except Exception:
                break
            if not line:
                if self.proc.poll() is not None:
                    q = self._q
                    if q is not None:
                        q.put(None)   # разбудить консюмера: процесс умер
                    break
                continue
            self._last_line_at = time.time()
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                self.session_id = ev.get("session_id") or self.session_id
            etype = ev.get("type")
            stray_done = None
            with self._state:
                q = self._q if self._consumer_active else None
                if q is not None:
                    if etype == "user" and ev.get("isReplay"):
                        self._acked += 1
                    elif etype == "result":
                        self._results += 1
                        if self.replay:
                            done = self._end_on_result or self._acked >= self._written
                        else:
                            done = self._end_on_result or self._results >= self._results_need
                        if done:
                            # консюмера гасит сам читатель: всё, что придёт после, ничейное
                            self._consumer_active = False
                            ev = {**ev, "_burst_end": True}
                else:
                    # 25.09.2026: ход считается начатым только по событию модели. Раньше
                    # флаг ставило ЛЮБОЕ событие между ходами (служебный шум без result),
                    # флаг залипал, и следующий нормальный ход целиком уходил в «ничейные».
                    if etype in ("assistant", "stream_event", "user"):
                        self._turn_open = True
                    elif not self._turn_open and etype != "result":
                        try:
                            import sys as _s
                            print(f"[resident] idle event без хода: type={etype} "
                                  f"subtype={ev.get('subtype')}", file=_s.stderr, flush=True)
                        except Exception:
                            pass
                    self._stray_buf.append(ev)
                    if etype == "result":
                        self._turn_open = False
                        if ev.get("session_id"):
                            self.session_id = ev["session_id"]
                        stray_done, self._stray_buf = self._stray_buf, []
            if q is not None:
                q.put(ev)
            elif stray_done is not None:
                cb = self.on_stray
                if cb:
                    try:
                        cb(stray_done)
                    except Exception:
                        pass

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send_and_collect(
        self,
        text: str,
        turn_timeout: float = 0.0,
        silence_timeout: float = 600.0,
    ) -> Iterator[dict]:
        """Шлёт user-message и yield-ит JSON-события до строки type=result.
        Не thread-safe: один турн в один момент времени.

        Сторож (watchdog) в отдельном потоке убивает процесс, только если тот
        молчит (ни байта на stdout) дольше silence_timeout. Нулевой
        turn_timeout отключает старый часовой рубеж; положительное значение
        оставлено для адресных тестов и специальных вызовов.
        Без сторожа таймаут не срабатывал: голый readline() блокирующий, и пока
        claude молчит (застрял в зависшем вызове инструмента), цикл не доходит до
        проверки времени — бот сидел немой до самого конца часового лимита."""
        if not self.is_alive():
            raise RuntimeError("claude process not alive")

        # Ничейный ход, идущий прямо сейчас (будильник фоновой задачи), становится
        # частью нашего разговора: его начало отдаём первым, наше сообщение движок
        # вольёт в него или возьмёт следом, счёт сообщений покажет, где конец.
        q = queue.Queue()
        msg = {"type": "user", "message": {"role": "user", "content": text}}
        with self._state:
            prefix = self._stray_buf if self._turn_open else []
            self._stray_buf = []
            self._results_need = 2 if self._turn_open else 1
            self._turn_open = False
            self._written, self._acked, self._results = 1, 0, 0
            self._end_on_result = False
            self._q = q
            self._consumer_active = True
            with self._lock:
                self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()

        t0 = time.time()
        # Сброс отметки тишины (26.08.2026, инцидент «дневной брифинг умер за 3 минуты»):
        # _last_line_at общая на процесс, а не на ход. Резидент, простоявший ночь, приходил
        # в новый ход с отметкой десятичасовой давности — сторож на первой же проверке
        # видел «молчит дольше silence_timeout» и убивал процесс ДО начала работы.
        # Считаем тишину от момента отправки запроса, а не от прошлой активности.
        self._last_line_at = t0
        stop_watchdog = threading.Event()

        def _watchdog():
            while not stop_watchdog.wait(5.0):
                now = time.time()
                if ((turn_timeout and now - t0 > turn_timeout)
                        or now - self._last_line_at > silence_timeout):
                    # убиваем процесс: stdout закроется, читатель положит None
                    self.kill()
                    return

        wd = threading.Thread(target=_watchdog, daemon=True)
        wd.start()

        # Страховка на случай, если движок не подтвердил досланное эхом (не должно
        # быть, но висеть 10 минут до сторожа хуже): после result тишина 30 с, конец.
        UNACKED_GRACE = 30.0
        after_result = None
        try:
            for ev in prefix:
                yield ev
            while True:
                try:
                    ev = q.get(timeout=1.0)
                except queue.Empty:
                    if after_result is not None and time.time() - after_result > UNACKED_GRACE:
                        try:
                            import sys as _s
                            print(f"[resident] result без эха досланного {UNACKED_GRACE:.0f} с, "
                                  f"разговор закрыт ({self._acked}/{self._written})",
                                  file=_s.stderr, flush=True)
                        except Exception:
                            pass
                        return
                    if self.proc.poll() is not None:
                        if turn_timeout and time.time() - t0 > turn_timeout:
                            raise TimeoutError(f"turn exceeded {turn_timeout}s")
                        if time.time() - self._last_line_at > silence_timeout:
                            raise TimeoutError(f"no output for {silence_timeout}s (stuck)")
                        raise RuntimeError("claude died mid-turn")
                    continue
                if ev is None:
                    # читатель сообщил: процесс умер
                    if turn_timeout and time.time() - t0 > turn_timeout:
                        raise TimeoutError(f"turn exceeded {turn_timeout}s")
                    if time.time() - self._last_line_at > silence_timeout:
                        raise TimeoutError(f"no output for {silence_timeout}s (stuck)")
                    raise RuntimeError("claude died mid-turn")
                burst_end = ev.pop("_burst_end", False)
                after_result = time.time() if ev.get("type") == "result" else None
                yield ev
                if ev.get("type") == "result" and ev.get("session_id"):
                    self.session_id = ev["session_id"]
                if burst_end:
                    return
        finally:
            stop_watchdog.set()
            with self._state:
                if self._q is q:
                    self._consumer_active = False
                    self._q = None

    def inject(self, text: str) -> bool:
        """Досыл: дописать сообщение хозяина в идущий разговор, не прерывая. Движок
        берёт его на ближайшей границе (после инструмента вливает в тот же ход, после
        финального текста ведёт следующим ходом), счёт эха держит разговор открытым до
        ответа на него. Для Codex переходник подтверждает turn/steer синтетическим
        user/isReplay. False: разговора нет или движок не поддерживает эхо, тогда
        зовущий ждёт замок и заводит обычный ход."""
        if not self.is_alive() or not self.replay:
            return False
        msg = {"type": "user", "message": {"role": "user", "content": text}}
        with self._state:
            if not self._consumer_active:
                return False
            with self._lock:
                try:
                    self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                    self.proc.stdin.flush()
                except Exception:
                    return False
            self._written += 1
            return True

    def interrupt(self) -> None:
        """Послать protocol-interrupt (control_request) текущему ходу.
        Процесс ОСТАЁТСЯ жив (в отличие от kill): прерванный ход завершается
        result'ом с subtype=error_during_execution / is_error=True и пустым text.
        Используется кнопкой ⏹СТОП: процесс жив, следующий ход без холодного старта."""
        if not self.is_alive():
            return
        with self._state:
            self._end_on_result = True   # досланное, не взятое в работу, не держит разговор
        self._interrupt_seq += 1
        req = {
            "type": "control_request",
            "request_id": f"int-{self._interrupt_seq}",
            "request": {"subtype": "interrupt"},
        }
        with self._lock:
            try:
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()
            except Exception:
                pass

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.kill()
            except Exception:
                pass

    def close(self, wait: float = 5.0) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=wait)
        except Exception:
            self.kill()


if __name__ == "__main__":   # ручная проверка: python3 resident_claude.py [папка]
    import os
    import shutil
    import sys
    HOME = os.path.expanduser("~")
    CLAUDE = shutil.which("claude") or f"{HOME}/.local/bin/claude"
    WORKDIR = sys.argv[1] if len(sys.argv) > 1 else HOME
    SYSTEM_PROMPT = "Ты — тестовый ассистент. Отвечай очень коротко, одним словом если возможно."
    rc = ResidentClaude(
        claude_bin=CLAUDE,
        system_prompt=SYSTEM_PROMPT,
        model="claude-haiku-4-5-20251001",
        cwd=WORKDIR,
        env_extra={
            "HOME": HOME,
            "PATH": f"{os.path.dirname(CLAUDE)}:{os.environ.get('PATH', '')}",
        },
        disallowed_tools="Bash(rm:-rf /) Bash(rm:-rf /*) Bash(reboot:*) Bash(shutdown:*) Edit(/etc/**) Write(/etc/**)",
    )

    print(f"[{0:.1f}s] starting...")
    t0 = time.time()
    rc.start()
    print(f"[{time.time()-t0:.1f}s] init done, session_id={rc.session_id}")

    for i, prompt in enumerate(["скажи раз", "скажи два", "скажи три"], 1):
        print(f"\n[turn {i}] send: {prompt}")
        t1 = time.time()
        reply = ""
        for ev in rc.send_and_collect(prompt):
            if ev.get("type") == "result":
                reply = ev.get("result", "")
                break
        dt = time.time() - t1
        print(f"[turn {i}] done in {dt:.1f}s, reply={reply!r}, alive={rc.is_alive()}")

    print(f"\ntotal: {time.time()-t0:.1f}s")
    rc.close()
    print("closed.")
