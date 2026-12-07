# Voice: bring your own transcription keys

The bot turns Telegram voice notes into text before the model ever sees them, and can
speak answers back. None of that is wired to a shared account — each owner issues their
own keys and points the config at them. This file is the whole recipe.

## What transcribes what

The intake layer (`core/voice.py`) tries providers in order and falls through on failure:

1. **Native Premium session** — if a telethon user-session is configured, Telegram's own
   speech-to-text is used first (free, no third-party key). See `NATIVE_TRANSCRIBE_*`
   in `.env.example` and `transcribe_native.py`.
2. **Groq Whisper** — fast hosted `whisper-large-v3`. Needs a Groq key.
3. **AssemblyAI** — used for longer audio and when speaker labels (diarization) help.
   Needs an AssemblyAI key.
4. **Local Whisper** — `infra/transcribe-whisper.py` runs `faster-whisper` on CPU with
   **no key at all**. Slower, but fully offline. Good default if you issue no keys.

Speech **output** (optional) is a separate path (Zvukogram / Edge-TTS); see the
`ZVUKOGRAM_*` and `EDGE_TTS_BIN` entries in `.env.example`. It is not required to run.

## Issue a Groq key (recommended, free tier)

1. Sign in at <https://console.groq.com>.
2. **API Keys → Create API Key**, copy it once (shown only once).
3. Put it in a file the bot user can read, nothing else can:
   ```bash
   install -m 600 /dev/stdin /etc/tg-bot/groq.key <<<'gsk_your_key_here'
   ```
4. Point the config at it and pick the model:
   ```
   GROQ_KEY_FILE=/etc/tg-bot/groq.key
   GROQ_MODEL=whisper-large-v3
   ```

Note: Groq rejects the raw Telegram `.oga` container. The intake layer copies the file
to `.ogg` before upload — keep that behaviour if you touch `core/voice.py`.

## Issue an AssemblyAI key (optional, for long audio + speaker labels)

1. Sign in at <https://www.assemblyai.com>.
2. Copy the key from the dashboard.
3. Store it the same way:
   ```bash
   install -m 600 /dev/stdin /etc/tg-bot/assemblyai.key <<<'your_key_here'
   ```
4. Config:
   ```
   ASSEMBLYAI_KEY_FILE=/etc/tg-bot/assemblyai.key
   ```

## No key at all

Leave both `*_KEY_FILE` entries unset. Install the local engine and the bot falls back
to it automatically:

```bash
pip install faster-whisper
# first run downloads the model; CPU int8, no GPU needed
python3 infra/transcribe-whisper.py sample.ogg
```

## Verify

Send the bot a short voice note. Expect a `[VOICE_TRANSCRIPT]` line in the turn. On
failure the intake layer emits `[VOICE_FAIL]` instead — check the key file is readable
by the bot user and the model name is valid. Keys are read from files, never baked into
the prompt, and the memory rule forbids ever writing a key back into notes.
