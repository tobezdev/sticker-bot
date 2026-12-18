import asyncio
import io
import json
import logging
import os
import pathlib
from datetime import UTC, date, datetime

import discord
import dotenv
from discord.ext import tasks
from PIL import Image, ImageOps, UnidentifiedImageError

from config import (
    BOT_ADMIN_ROLE_ID,
    CROSS_EMOJI_ID,
    STICKERS_CHANNEL_ID,
    STICKERS_GUILD_ID,
    TICK_EMOJI_ID,
)

ROOT = pathlib.Path(__file__).parent.parent
STICKERS_DIR = ROOT / "stickers"
STICKER_SIZE = (160, 160)
STORAGE_ALERT_BYTES = 8 * 1024**3
STORAGE_LIMIT_BYTES = 10 * 1024**3
STORAGE_ALERT_STATE_FILE = ROOT / ".sticker-storage-alert-dates.json"

_STORAGE_ALERT_LOCK = asyncio.Lock()
_STICKER_WRITE_LOCK = asyncio.Lock()
_last_storage_alert_dates: dict[str, date] = {}
_monitor_sticker_storage_last_run: datetime | None = None

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("sticker_bot")
logger.setLevel(logging.INFO)
dotenv.load_dotenv(ROOT / ".env")


def _is_valid_sticker_name(name: str) -> bool:
    invalid_characters = '<>:"/\\|?*'
    reserved_names = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }

    return (
        bool(name)
        and name not in {".", ".."}
        and not name.endswith((" ", "."))
        and not any(
            ord(character) < 32 or character in invalid_characters for character in name
        )
        and name.split(".", maxsplit=1)[0].upper() not in reserved_names
    )


def _convert_image_to_png(image_data: bytes) -> bytes:
    with Image.open(io.BytesIO(image_data)) as image:
        if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) > 1:
            raise ValueError("Animated images are not supported.")

        image.load()
        converted_image = ImageOps.exif_transpose(image).convert("RGBA")
        converted_image.thumbnail(STICKER_SIZE, Image.Resampling.LANCZOS)
        sticker_canvas = Image.new("RGBA", STICKER_SIZE, (0, 0, 0, 0))
        position = (
            (STICKER_SIZE[0] - converted_image.width) // 2,
            (STICKER_SIZE[1] - converted_image.height) // 2,
        )
        sticker_canvas.alpha_composite(converted_image, dest=position)

        png_data = io.BytesIO()
        sticker_canvas.save(png_data, format="PNG")
        return png_data.getvalue()


def _write_new_sticker(path: pathlib.Path, image_data: bytes) -> None:
    with path.open("xb") as sticker_file:
        sticker_file.write(image_data)


async def _reject_message(message: discord.Message, reason: str) -> None:
    await message.add_reaction(discord.PartialEmoji(name="cross", id=CROSS_EMOJI_ID))
    await message.reply(reason, delete_after=90)


intents = discord.Intents.default()
intents.message_content = True


bot = discord.Bot(
    owner_id=969254887621820526,
    auto_sync_commands=True,
    default_command_contexts={discord.InteractionContextType.guild},
    default_command_integration_types={discord.IntegrationType.user_install},
    intents=intents,
)


@bot.event
async def on_ready() -> None:
    logger.info(
        "Connected to Discord: user=%s user_id=%s",
        bot.user,
        bot.user.id if bot.user else None,
    )
    logger.info(
        "Configured target: guild_id=%s channel_id=%s message_content_intent=%s",
        STICKERS_GUILD_ID,
        STICKERS_CHANNEL_ID,
        bot.intents.message_content,
    )

    guild = bot.get_guild(STICKERS_GUILD_ID)
    if guild is None:
        logger.error("Target guild is not available in the bot's guild cache.")
    else:
        logger.info("Target guild found: name=%r id=%s", guild.name, guild.id)

    channel = bot.get_channel(STICKERS_CHANNEL_ID)
    if channel is None:
        logger.error("Target channel is not available in the bot's channel cache.")
    else:
        logger.info(
            "Target channel found: name=%r id=%s",
            getattr(channel, "name", None),
            channel.id,
        )

    if not bot.intents.message_content:
        logger.error(
            "Message Content Intent is disabled in code; .s commands cannot be read."
        )
    else:
        logger.info(
            "Message Content Intent enabled in code; confirm it is also enabled "
            "in the Discord Developer Portal."
        )

    if not monitor_sticker_storage.is_running():
        monitor_sticker_storage.start()


@bot.event
async def on_connect() -> None:
    if bot.auto_sync_commands:
        await bot.sync_commands()


@bot.application_command(
    name="send-sticker",
    description="Show a saved sticker image.",
    options=[
        discord.Option(
            str,
            "Saved sticker filename without the .png extension",
            name="id",
        )
    ],
    integration_types={
        discord.IntegrationType.guild_install,
        discord.IntegrationType.user_install,
    },
    contexts={discord.InteractionContextType.guild},
)
async def send_sticker(
    ctx: discord.ApplicationContext,
    id: str,
) -> None:
    sticker_id = id
    if ctx.guild is None or ctx.guild.id != STICKERS_GUILD_ID:
        logger.warning(
            "Rejected send-sticker outside configured guild: author_id=%s guild_id=%s",
            ctx.author.id,
            ctx.guild.id if ctx.guild else None,
        )
        await ctx.respond(
            "This command is only available in the configured server.",
            ephemeral=True,
        )
        return

    if not _is_valid_sticker_name(sticker_id):
        await ctx.respond("That sticker ID is invalid.", ephemeral=True)
        return

    sticker_path = STICKERS_DIR / f"{sticker_id}.png"
    if not sticker_path.is_file():
        await ctx.respond("No saved sticker with that ID was found.", ephemeral=True)
        return

    try:
        image_data = await asyncio.to_thread(sticker_path.read_bytes)
        sticker_data = await asyncio.to_thread(_convert_image_to_png, image_data)
    except (
        OSError,
        UnidentifiedImageError,
        ValueError,
        Image.DecompressionBombError,
    ):
        logger.exception("Could not read or render saved sticker: %s", sticker_path)
        await ctx.respond("This saved sticker could not be displayed.", ephemeral=True)
        return

    sticker_file = discord.File(
        io.BytesIO(sticker_data),
        filename=f"{sticker_id}.png",
    )
    try:
        await ctx.respond(file=sticker_file)
    finally:
        sticker_file.close()


@bot.application_command(
    name="dashboard",
    description="Show sticker storage and monitor status.",
    integration_types={
        discord.IntegrationType.guild_install,
        discord.IntegrationType.user_install,
    },
    contexts={discord.InteractionContextType.guild},
)
async def dashboard(ctx: discord.ApplicationContext) -> None:
    if ctx.guild is None or ctx.guild.id != STICKERS_GUILD_ID:
        await ctx.respond(
            "This command is only available in the configured server.",
            ephemeral=True,
        )
        return

    if ctx.guild.get_role(BOT_ADMIN_ROLE_ID) is None:
        logger.error(
            "Dashboard admin role %s is unavailable in guild %s.",
            BOT_ADMIN_ROLE_ID,
            STICKERS_GUILD_ID,
        )
        await ctx.respond(
            "The dashboard admin role is not configured in this server.",
            ephemeral=True,
        )
        return

    if not isinstance(ctx.author, discord.Member) or not any(
        role.id == BOT_ADMIN_ROLE_ID for role in ctx.author.roles
    ):
        logger.warning(
            "Rejected unauthorized dashboard request: author_id=%s guild_id=%s",
            ctx.author.id,
            ctx.guild.id,
        )
        await ctx.respond(
            "Only members with the bot admin role can use this command.",
            ephemeral=True,
        )
        return

    try:
        sticker_count, storage_size = await asyncio.to_thread(_dashboard_storage_stats)
    except OSError:
        logger.exception("Could not read sticker storage for dashboard.")
        await ctx.respond(
            "Dashboard storage information is currently unavailable.",
            ephemeral=True,
        )
        return

    last_run = _monitor_sticker_storage_last_run
    last_run_text = (
        f"{discord.utils.format_dt(last_run, style='F')} "
        f"({discord.utils.format_dt(last_run, style='R')})"
        if last_run is not None
        else "Not run yet"
    )
    storage_mib = storage_size / 1024**2
    storage_limit_mib = STORAGE_LIMIT_BYTES / 1024**2
    warning_threshold_mib = STORAGE_ALERT_BYTES / 1024**2
    monitor_status = (
        "Running" if monitor_sticker_storage.is_running() else "Not running"
    )
    await ctx.respond(
        f"Stickers stored: {sticker_count}\n"
        f"Storage: {storage_mib:.2f} MiB / {storage_limit_mib:.2f} MiB "
        f"(warning at {warning_threshold_mib:.2f} MiB)\n"
        f"Storage monitor: {monitor_status}\n"
        f"Last monitor run: {last_run_text}",
        ephemeral=True,
    )


def _delete_saved_stickers() -> int:
    if not STICKERS_DIR.exists():
        return 0

    sticker_files = [
        path
        for path in STICKERS_DIR.iterdir()
        if path.is_file() and path.suffix.lower() == ".png"
    ]
    for path in sticker_files:
        path.unlink()
    return len(sticker_files)


def _directory_size(path: pathlib.Path) -> int:
    if not path.exists():
        return 0

    return sum(
        file_path.stat().st_size for file_path in path.rglob("*") if file_path.is_file()
    )


def _dashboard_storage_stats() -> tuple[int, int]:
    if not STICKERS_DIR.exists():
        return 0, 0

    sticker_count = sum(
        path.is_file() and path.suffix.lower() == ".png"
        for path in STICKERS_DIR.iterdir()
    )
    return sticker_count, _directory_size(STICKERS_DIR)


def _read_storage_alert_dates() -> dict[str, date]:
    try:
        values = json.loads(STORAGE_ALERT_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(values, dict):
            raise ValueError("Storage alert state must be a JSON object.")
        return {
            key: date.fromisoformat(value)
            for key, value in values.items()
            if isinstance(key, str) and isinstance(value, str)
        }
    except FileNotFoundError:
        return {}
    except (OSError, TypeError, ValueError):
        logger.exception("Could not read storage alert state.")
        return {}


def _write_storage_alert_dates(alert_dates: dict[str, date]) -> None:
    temporary_path = STORAGE_ALERT_STATE_FILE.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps({key: value.isoformat() for key, value in alert_dates.items()}),
        encoding="utf-8",
    )
    temporary_path.replace(STORAGE_ALERT_STATE_FILE)


async def _send_storage_alert(message: str) -> bool:
    guild = bot.get_guild(STICKERS_GUILD_ID)
    if guild is None or guild.get_role(BOT_ADMIN_ROLE_ID) is None:
        logger.error(
            "Cannot send storage alert: admin role %s is unavailable in guild %s.",
            BOT_ADMIN_ROLE_ID,
            STICKERS_GUILD_ID,
        )
        return False

    channel = bot.get_channel(STICKERS_CHANNEL_ID)
    if (
        not isinstance(channel, discord.TextChannel)
        or channel.guild.id != STICKERS_GUILD_ID
    ):
        logger.error(
            "Cannot send storage alert: channel %s is unavailable in guild %s.",
            STICKERS_CHANNEL_ID,
            STICKERS_GUILD_ID,
        )
        return False

    try:
        await channel.send(
            f"<@&{BOT_ADMIN_ROLE_ID}> {message}",
            allowed_mentions=discord.AllowedMentions(
                users=False,
                roles=[discord.Object(id=BOT_ADMIN_ROLE_ID)],
                everyone=False,
            ),
        )
    except discord.HTTPException:
        logger.exception("Could not send storage alert.")
        return False

    return True


async def _send_storage_alert_once_per_day(alert_key: str, message: str) -> None:
    async with _STORAGE_ALERT_LOCK:
        if not _last_storage_alert_dates:
            _last_storage_alert_dates.update(
                await asyncio.to_thread(_read_storage_alert_dates)
            )

        today = datetime.now(UTC).date()
        last_alert_date = _last_storage_alert_dates.get(alert_key)
        if last_alert_date is not None and last_alert_date >= today:
            return

        if not await _send_storage_alert(message):
            return

        _last_storage_alert_dates[alert_key] = today
        try:
            await asyncio.to_thread(
                _write_storage_alert_dates,
                _last_storage_alert_dates,
            )
        except OSError:
            logger.exception("Could not persist storage alert date.")


@tasks.loop(hours=1)
async def monitor_sticker_storage() -> None:
    global _monitor_sticker_storage_last_run
    _monitor_sticker_storage_last_run = datetime.now(UTC)

    try:
        storage_size = await asyncio.to_thread(_directory_size, STICKERS_DIR)
    except OSError:
        logger.exception("Could not calculate sticker storage size.")
        return

    if storage_size >= STORAGE_ALERT_BYTES:
        await _send_storage_alert_once_per_day(
            "warning",
            f"Sticker storage is {storage_size / 1024**3:.2f} GiB "
            f"(warning threshold: {STORAGE_ALERT_BYTES / 1024**3:.0f} GiB).",
        )

    if storage_size >= STORAGE_LIMIT_BYTES:
        await _send_storage_alert_once_per_day(
            "limit",
            f"Sticker storage has reached its {STORAGE_LIMIT_BYTES / 1024**3:.0f} "
            "GiB limit; new stickers are being refused.",
        )


@monitor_sticker_storage.error
async def monitor_sticker_storage_error(error: Exception) -> None:
    logger.error(
        "Sticker storage monitor stopped unexpectedly.",
        exc_info=(type(error), error, error.__traceback__),
    )


class PurgeConfirmationView(discord.ui.View):
    def __init__(self, channel: discord.TextChannel, owner_id: int) -> None:
        super().__init__(timeout=60)
        self.channel = channel
        self.owner_id = owner_id
        self.confirmation_message: discord.Message | None = None
        self.processing = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the bot owner can confirm this purge.",
                ephemeral=True,
            )
            return False

        if (
            interaction.guild_id != STICKERS_GUILD_ID
            or interaction.channel_id != STICKERS_CHANNEL_ID
        ):
            await interaction.response.send_message(
                "This confirmation is only valid in the sticker channel.",
                ephemeral=True,
            )
            return False

        if self.processing:
            await interaction.response.send_message(
                "The purge is already running.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(label="Confirm purge", style=discord.ButtonStyle.danger)
    async def confirm(
        self,
        button: discord.ui.Button,
        interaction: discord.Interaction,
    ) -> None:
        self.processing = True
        button.disabled = True
        await interaction.response.defer(ephemeral=True)

        try:
            deleted_stickers = await asyncio.to_thread(_delete_saved_stickers)
        except OSError:
            logger.exception("Could not delete saved sticker files during purge.")
            await interaction.followup.send(
                "Purge failed while deleting saved sticker files. Check the bot logs.",
                ephemeral=True,
            )
            self.stop()
            return

        try:
            deleted_messages = await self.channel.purge(
                limit=None,
                reason="Sticker channel purge confirmed by the bot owner",
            )
        except discord.HTTPException:
            logger.exception("Could not delete all messages during channel purge.")
            await interaction.followup.send(
                "Purge was incomplete while deleting channel messages. "
                "Check the bot's permissions and logs.",
                ephemeral=True,
            )
            self.stop()
            return

        self.stop()
        await interaction.followup.send(
            f"Purge complete: deleted {deleted_stickers} sticker file(s) and "
            f"{len(deleted_messages)} channel message(s).",
            ephemeral=True,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self,
        button: discord.ui.Button,
        interaction: discord.Interaction,
    ) -> None:
        button.disabled = True
        self.stop()
        await interaction.response.edit_message(
            content="Purge cancelled.",
            view=None,
        )

    async def on_timeout(self) -> None:
        if self.confirmation_message is None:
            return

        try:
            await self.confirmation_message.edit(
                content="Purge confirmation expired.",
                view=None,
            )
        except discord.HTTPException:
            logger.exception("Could not update the expired purge confirmation.")

    async def on_error(
        self,
        error: Exception,
        item: discord.ui.Item,
        interaction: discord.Interaction,
    ) -> None:
        logger.error(
            "Purge confirmation failed: item=%s user_id=%s guild_id=%s",
            item,
            interaction.user.id,
            interaction.guild_id,
            exc_info=(type(error), error, error.__traceback__),
        )


@bot.event
async def on_message(message: discord.Message) -> None:
    if (
        message.guild is None
        or message.guild.id != STICKERS_GUILD_ID
        or message.channel.id != STICKERS_CHANNEL_ID
    ):
        return

    content = message.content.strip()
    command_parts = content.split(maxsplit=1)
    if not command_parts:
        return

    if command_parts[0] == ".p":
        if content != ".p":
            await _reject_message(message, "Use `.p` by itself to start a purge.")
            return
        if message.author.id != bot.owner_id:
            logger.warning(
                "Rejected unauthorized purge request: author_id=%s",
                message.author.id,
            )
            await _reject_message(message, "Only the bot owner can purge this channel.")
            return
        if not isinstance(message.channel, discord.TextChannel):
            logger.error("Purge requested outside a text channel.")
            await _reject_message(message, "This channel cannot be purged.")
            return

        view = PurgeConfirmationView(message.channel, bot.owner_id)
        view.confirmation_message = await message.reply(
            "This permanently deletes every message in this channel and every "
            "saved sticker PNG. Confirm to continue.",
            view=view,
        )
        return

    if command_parts[0] != ".s":
        return

    if len(command_parts) == 1:
        await _reject_message(
            message, "Use `.s <sticker_name>` with one image attached."
        )
        return

    sticker_name = command_parts[1].strip()
    if not _is_valid_sticker_name(sticker_name):
        await _reject_message(
            message,
            "Choose a valid sticker name without path or file-system characters.",
        )
        return

    if len(message.attachments) != 1:
        await _reject_message(message, "Attach exactly one image.")
        return

    STICKERS_DIR.mkdir(exist_ok=True)
    sticker_path = STICKERS_DIR / f"{sticker_name}.png"
    if sticker_path.exists():
        await _reject_message(message, "A sticker with that name is already saved.")
        return

    Image.MAX_IMAGE_PIXELS = (
        300_000_000
        if message.author.id == bot.owner_id
        else (1024 * 1024 * 1024 // 4 // 3)
        # about 1/4 gb for a 3 bpp image (89,478,485 px),
        # or 3x that for me cuz im awesome
    )
    try:
        image_data = await message.attachments[0].read()
    except discord.HTTPException as error:
        logger.exception(
            "Failed to download attachment: author_id=%s error=%s",
            message.author.id,
            error,
        )
        await _reject_message(
            message, "I couldn't download that image. Please try again."
        )
        return

    try:
        png_data = await asyncio.to_thread(_convert_image_to_png, image_data)
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
    ) as error:
        logger.warning(
            "Image validation failed: author_id=%s error_type=%s error=%s",
            message.author.id,
            type(error).__name__,
            error,
        )
        await _reject_message(message, "Attach one valid, non-animated image.")
        return

    storage_size = 0
    projected_size = 0
    limit_reached = False
    try:
        async with _STICKER_WRITE_LOCK:
            storage_size = await asyncio.to_thread(_directory_size, STICKERS_DIR)
            projected_size = storage_size + len(png_data)
            limit_reached = projected_size >= STORAGE_LIMIT_BYTES
            if not limit_reached:
                await asyncio.to_thread(_write_new_sticker, sticker_path, png_data)
    except FileExistsError:
        await _reject_message(message, "A sticker with that name is already saved.")
        return
    except OSError:
        logger.exception("Could not check storage capacity or save sticker.")
        await _reject_message(
            message,
            "I couldn't check storage or save that sticker. Please try again later.",
        )
        return

    measured_size = projected_size if not limit_reached else storage_size
    if measured_size >= STORAGE_ALERT_BYTES:
        await _send_storage_alert_once_per_day(
            "warning",
            f"Sticker storage is {measured_size / 1024**3:.2f} GiB "
            f"(warning threshold: {STORAGE_ALERT_BYTES / 1024**3:.0f} GiB).",
        )

    if limit_reached:
        await _send_storage_alert_once_per_day(
            "limit",
            f"Sticker storage is {projected_size / 1024**3:.2f} GiB with this "
            f"upload (limit: {STORAGE_LIMIT_BYTES / 1024**3:.0f} GiB). "
            "New stickers are being refused.",
        )
        await _reject_message(
            message,
            "Sticker storage is full; new stickers cannot be saved right now.",
        )
        return

    await message.add_reaction(discord.PartialEmoji(name="tick", id=TICK_EMOJI_ID))


@bot.event
async def on_raw_reaction_add(
    payload: discord.RawReactionActionEvent,
) -> None:
    if (
        payload.guild_id != STICKERS_GUILD_ID
        or payload.channel_id != STICKERS_CHANNEL_ID
        or payload.user_id != bot.owner_id
        or payload.emoji.name not in {"🗑", "🗑️"}
    ):
        return

    channel = bot.get_channel(payload.channel_id)
    if not isinstance(channel, discord.TextChannel):
        logger.error("Could not find sticker channel for reaction deletion.")
        return

    try:
        message = await channel.fetch_message(payload.message_id)
    except discord.NotFound:
        return
    except discord.HTTPException:
        logger.exception("Could not fetch reacted-to sticker registration message.")
        return

    command_parts = message.content.strip().split(maxsplit=1)
    if (
        len(command_parts) != 2
        or command_parts[0] != ".s"
        or not _is_valid_sticker_name(command_parts[1].strip())
        or not any(
            reaction.me and getattr(reaction.emoji, "id", None) == TICK_EMOJI_ID
            for reaction in message.reactions
        )
    ):
        return

    sticker_path = STICKERS_DIR / f"{command_parts[1].strip()}.png"
    try:
        sticker_path.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not delete sticker file: %s", sticker_path)
        return

    try:
        await message.delete()
    except discord.HTTPException:
        logger.exception("Could not delete sticker registration message.")


@bot.event
async def on_application_command_error(
    ctx: discord.ApplicationContext,
    error: Exception,
) -> None:
    logger.error(
        "Application command failed: command=%s author_id=%s guild_id=%s",
        ctx.command.name if ctx.command else None,
        ctx.author.id,
        ctx.guild.id if ctx.guild else None,
        exc_info=(type(error), error, error.__traceback__),
    )


@bot.event
async def on_error(event_method: str, *args: object, **kwargs: object) -> None:
    logger.exception(
        "Unhandled exception in Discord event: %s args_count=%s kwargs_keys=%s",
        event_method,
        len(args),
        tuple(kwargs),
    )


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        logger.critical("DISCORD_TOKEN is missing; bot cannot start.")
        raise SystemExit(1)

    bot.run(token)
