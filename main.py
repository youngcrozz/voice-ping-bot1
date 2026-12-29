"""Discord-бот: пингует текстовый канал, когда кто-то заходит в голосовой канал.

Запуск:
    python main.py

Настройки берутся из переменных окружения, а локально — ещё и из файла .env
рядом со скриптом (см. .env.example).
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

import discord
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
# На хостинге переменные задаются в панели; .env используется только если он есть рядом.
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("voice-notify")


def env_int(name: str, default: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r — не похоже на число, беру значение по умолчанию: %s", name, raw, default)
        return default


DISCORD_TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
TEXT_CHANNEL_ID = env_int("TEXT_CHANNEL_ID", 0)
ROLE_ID = env_int("ROLE_ID", 0)  # 0 или пусто = пингуем @everyone
COOLDOWN_SECONDS = max(0, env_int("COOLDOWN_SECONDS", 10))

# Время последнего срабатывания пинга для каждого пользователя (time.monotonic()).
# Ключ — member.id, поэтому кулдаун у каждого свой и не блокирует остальных.
_last_alert_at: dict[int, float] = {}

intents = discord.Intents.default()
intents.voice_states = True  # не привилегированный интент, включается без Developer Portal

bot = discord.Client(intents=intents)


def build_message(member: discord.Member, channel: discord.VoiceChannel | discord.StageChannel) -> str:
    mention = f"<@&{ROLE_ID}>" if ROLE_ID else "@everyone"
    return f"{mention} Игрок {member.display_name} зашел в голосовой канал {channel.name}!"


@bot.event
async def on_ready() -> None:
    log.info("Бот запущен как %s (серверов: %d)", bot.user, len(bot.guilds))


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    # 1. Только обычные пользователи, не боты.
    if member.bot:
        return

    # 2. Только вход снаружи: (before.channel is None) и (after.channel is not None).
    #    Переход между каналами, мут, деаф, стрим и выход из войса сюда не проходят.
    if before.channel is not None or after.channel is None:
        return

    now = time.monotonic()

    # 3. Кулдаун индивидуальный: во время него не отправляем ничего, чтобы не спамить пингами.
    #    Другой пользователь свой кулдаун не расходует и пингуется как обычно.
    last = _last_alert_at.get(member.id)
    if last is not None and now - last < COOLDOWN_SECONDS:
        left = COOLDOWN_SECONDS - (now - last)
        log.info(
            "Кулдаун пользователя %s, осталось %.0f с — пропускаю уведомление о входе в «%s»",
            member.display_name, left, after.channel.name,
        )
        return

    # 4. Ищем текстовый канал для уведомлений.
    target = bot.get_channel(TEXT_CHANNEL_ID)
    if target is None:
        try:
            target = await bot.fetch_channel(TEXT_CHANNEL_ID)
        except discord.HTTPException as exc:
            log.error("Не удалось получить канал %s: %s", TEXT_CHANNEL_ID, exc)
            return
    if not hasattr(target, "send"):
        log.error("ID %s — это не текстовый канал (получен %s)", TEXT_CHANNEL_ID, type(target).__name__)
        return

    # 5. Кулдаун ставим ДО отправки: два одновременных захода одного пользователя
    #    не дадут два пинга.
    _last_alert_at[member.id] = now
    try:
        await target.send(
            build_message(member, after.channel),
            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
        )
    except discord.HTTPException as exc:
        # Не отправилось — возвращаем прежнюю метку, чтобы не «сжигать» кулдаун.
        if last is None:
            _last_alert_at.pop(member.id, None)
        else:
            _last_alert_at[member.id] = last
        log.error("Не удалось отправить уведомление в канал %s: %s", TEXT_CHANNEL_ID, exc)
        return

    log.info("Уведомление отправлено: %s -> «%s»", member.display_name, after.channel.name)

    # Изредка чистим словарь от давно истёкших записей, чтобы он не рос бесконечно.
    if len(_last_alert_at) > 500:
        for user_id in [uid for uid, ts in _last_alert_at.items() if now - ts >= COOLDOWN_SECONDS]:
            _last_alert_at.pop(user_id, None)


def main() -> None:
    if not DISCORD_TOKEN:
        sys.exit("Не задан DISCORD_TOKEN. Укажи его в переменных окружения хостинга или в .env")
    if not TEXT_CHANNEL_ID:
        sys.exit("Не задан TEXT_CHANNEL_ID. Укажи ID текстового канала для уведомлений")

    log.info(
        "Настройки: канал=%s, роль=%s, кулдаун=%s с",
        TEXT_CHANNEL_ID, ROLE_ID or "@everyone", COOLDOWN_SECONDS,
    )
    try:
        bot.run(DISCORD_TOKEN, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord не принял DISCORD_TOKEN. Проверь токен (Developer Portal -> Bot -> Reset Token).")


if __name__ == "__main__":
    main()
