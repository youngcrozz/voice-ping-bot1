"""Discord-бот: пингует текстовый канал, когда кто-то заходит в пустой голосовой канал.

Правила:
  * пинг (@everyone или роль из ROLE_ID) — только если до захода в голосовом канале
    не было других живых участников;
  * если в канале уже кто-то сидит — бот по умолчанию молчит; при NOTIFY_WHEN_OCCUPIED=1
    пишет сообщение без пинга;
  * индивидуальный кулдаун на пользователя (COOLDOWN_SECONDS, по умолчанию 180 с)
    защищает от повторных пингов при случайных перезаходах.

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


def env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on", "да"}:
        return True
    if raw in {"0", "false", "no", "off", "нет"}:
        return False
    log.warning("%s=%r — не похоже на да/нет, беру значение по умолчанию: %s", name, raw, default)
    return default


DISCORD_TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
TEXT_CHANNEL_ID = env_int("TEXT_CHANNEL_ID", 0)
ROLE_ID = env_int("ROLE_ID", 0)  # 0 или пусто = пингуем @everyone
COOLDOWN_SECONDS = max(0, env_int("COOLDOWN_SECONDS", 180))
# Тихий режим для занятых каналов: 0 (по умолчанию) — молчать, 1 — писать без пинга.
NOTIFY_WHEN_OCCUPIED = env_bool("NOTIFY_WHEN_OCCUPIED", False)

# Время последнего срабатывания уведомления для каждого пользователя (time.monotonic()).
# Ключ — member.id, поэтому кулдаун у каждого свой и не блокирует остальных.
_last_alert_at: dict[int, float] = {}

intents = discord.Intents.default()
intents.voice_states = True  # не привилегированный интент, включается без Developer Portal

bot = discord.Client(intents=intents)


def build_ping_message(member: discord.Member, channel: discord.VoiceChannel | discord.StageChannel) -> str:
    mention = f"<@&{ROLE_ID}>" if ROLE_ID else "@everyone"
    return f"{mention} Игрок {member.display_name} зашел в голосовой канал {channel.name}!"


def build_quiet_message(member: discord.Member, channel: discord.VoiceChannel | discord.StageChannel) -> str:
    return f"Игрок {member.display_name} присоединился к {channel.name}"


def humans_in(channel: discord.VoiceChannel | discord.StageChannel) -> list[discord.Member]:
    """Живые участники канала (боты не считаются)."""
    return [m for m in channel.members if not m.bot]


def is_channel_empty_before_join(
    channel: discord.VoiceChannel | discord.StageChannel,
) -> bool:
    """True, если кроме зашедшего в канале нет других живых участников.

    Основная проверка: len([m for m in after.channel.members if not m.bot]) == 1.
    Дополнительно сверяемся с голосовыми состояниями сервера: сразу после перезапуска
    бота часть сидящих в войсе людей может ещё не быть в кеше участников
    (привилегированный интент members боту не нужен), и тогда считаем канал занятым,
    чтобы не пинговать впустую.
    """
    if len(humans_in(channel)) != 1:
        return False

    guild = getattr(channel, "guild", None)
    voice_states = getattr(guild, "_voice_states", None)
    if isinstance(voice_states, dict):
        cached_ids = {m.id for m in channel.members}
        present_ids = {
            user_id
            for user_id, state in voice_states.items()
            if getattr(state, "channel", None) is not None and state.channel.id == channel.id
        }
        if present_ids - cached_ids:
            # В канале есть кто-то, кого нет в кеше, — наверняка человек, не пингуем.
            return False
    return True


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
    channel = after.channel

    # 3. Индивидуальный кулдаун: во время него не отправляем ничего, чтобы не спамить.
    #    Другой пользователь свой кулдаун не расходует и получает уведомление как обычно.
    last = _last_alert_at.get(member.id)
    if last is not None and now - last < COOLDOWN_SECONDS:
        left = COOLDOWN_SECONDS - (now - last)
        log.info(
            "Кулдаун пользователя %s, осталось %.0f с — пропускаю вход в «%s»",
            member.display_name, left, channel.name,
        )
        return

    # 4. Пустой канал до захода -> пинг. В занятом канале — тихий режим:
    #    по умолчанию молчим, при NOTIFY_WHEN_OCCUPIED=1 пишем без пинга.
    if is_channel_empty_before_join(channel):
        text = build_ping_message(member, channel)
        mentions = discord.AllowedMentions(everyone=True, roles=True)
        kind = "пинг"
    elif NOTIFY_WHEN_OCCUPIED:
        text = build_quiet_message(member, channel)
        mentions = discord.AllowedMentions.none()
        kind = "тихое уведомление"
    else:
        log.info(
            "В канале «%s» уже есть люди — молчу про вход %s",
            channel.name, member.display_name,
        )
        return

    # 5. Ищем текстовый канал для уведомлений.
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

    # 6. Кулдаун ставим ДО отправки: два одновременных захода одного пользователя
    #    не дадут два уведомления.
    _last_alert_at[member.id] = now
    try:
        await target.send(text, allowed_mentions=mentions)
    except discord.HTTPException as exc:
        # Не отправилось — возвращаем прежнюю метку, чтобы не «сжигать» кулдаун.
        if last is None:
            _last_alert_at.pop(member.id, None)
        else:
            _last_alert_at[member.id] = last
        log.error("Не удалось отправить уведомление в канал %s: %s", TEXT_CHANNEL_ID, exc)
        return

    log.info("%s отправлено: %s -> «%s»", kind, member.display_name, channel.name)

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
        "Настройки: канал=%s, роль=%s, кулдаун=%s с, уведомления в занятом канале=%s",
        TEXT_CHANNEL_ID, ROLE_ID or "@everyone", COOLDOWN_SECONDS,
        "включены (без пинга)" if NOTIFY_WHEN_OCCUPIED else "выключены (молчим)",
    )
    try:
        bot.run(DISCORD_TOKEN, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord не принял DISCORD_TOKEN. Проверь токен (Developer Portal -> Bot -> Reset Token).")


if __name__ == "__main__":
    main()
