from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Mapping
from typing import Any, cast

import discord
from discord.ext import commands

from musicbot import dave_watchdog, voice_pacing
from musicbot.cogs.admin import AdminCog
from musicbot.cogs.curation import CurationCog
from musicbot.cogs.music import MusicCog
from musicbot.cogs.music.constants import EMBED_COLOUR
from musicbot.cogs.music.views import _close_interaction_message
from musicbot.config import Settings, load_settings, scrub_secrets_from_environment
from musicbot.database import Database

_bg_tasks: set[asyncio.Task[Any]] = set()

HELP_VIEW_TIMEOUT_SECONDS = 180


class HelpOverviewView(discord.ui.View):
    """Category picker for !commands / !help — one short overview, browse the rest on demand.

    Everything needed to render is precomputed once in send_bot_help and handed in,
    so picking a category is just an in-place embed swap on the same message —
    no re-filtering commands per interaction.
    """

    def __init__(
        self,
        *,
        categories: list[tuple[str, list[str]]],
        overview_embed: discord.Embed,
        colour: discord.Colour,
        total_commands: int,
        author_id: int,
    ) -> None:
        super().__init__(timeout=HELP_VIEW_TIMEOUT_SECONDS)
        self.author_id = author_id
        self.categories = categories
        self.overview_embed = overview_embed
        self.colour = colour
        self.total_commands = total_commands
        self.message: discord.Message | None = None
        self._build_select()

    def _build_select(self) -> None:
        options = [
            discord.SelectOption(label="Overview", description="Back to the category list", value="overview")
        ]
        for i, (title, lines) in enumerate(self.categories):
            options.append(
                discord.SelectOption(
                    label=title,
                    description=f"{len(lines)} command{'s' if len(lines) != 1 else ''}",
                    value=str(i),
                )
            )
        select: discord.ui.Select[Any] = discord.ui.Select(
            placeholder="Browse a category…",
            options=options,
            row=0,
        )
        select.callback = self._on_select  # type: ignore[method-assign]  # documented discord.py pattern: Item.callback is meant to be assigned for programmatically-built components
        self.add_item(select)

    def _category_embed(self, index: int) -> discord.Embed:
        title, lines = self.categories[index]
        embed = discord.Embed(
            title=title,
            description="\n".join(lines)[:4000],
            colour=self.colour,
        )
        embed.set_footer(
            text=f"{len(lines)} command{'s' if len(lines) != 1 else ''} · "
            "Use help <command> for full details on any one"
        )
        return embed

    async def _on_select(self, interaction: discord.Interaction) -> None:
        # interaction.data is typed as a union covering every interaction kind (slash
        # command, button, select, modal, ...); this callback only ever fires for this
        # Select, so it's always the select-component shape at runtime.
        data = cast("dict[str, Any]", interaction.data or {})
        value = data.get("values", ["overview"])[0]
        embed = self.overview_embed if value == "overview" else self._category_embed(int(value))
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, row=1)
    async def close_help(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        # The menu is a shared message anyone can browse, but only whoever opened it
        # (or a moderator) may remove it.
        if interaction.user.id != self.author_id and not interaction.permissions.manage_messages:
            await interaction.response.send_message(
                "Only the person who opened this menu (or a moderator) can close it.", ephemeral=True
            )
            return
        self.stop()
        await _close_interaction_message(interaction, closed_text="Help closed.")

    async def on_timeout(self) -> None:
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        if self.message:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)


class PyxeeHelpCommand(commands.HelpCommand):
    CATEGORY_STYLES = {
        "MusicCog": "Playback Deck",
        "AdminCog": "Control Room",
        "CurationCog": "Playlist Curator",
        None: "Extras",
    }
    COMMAND_BLURBS = {
        "setprefix": "Change the bot command prefix for this server.",
        "stay": "Toggle 24/7 mode — bot stays connected when the queue empties.",
        "autoplay": "Toggle autoplay — queue a similar Last.fm track when the queue empties.",
        "stats": "Show bot process stats (owner only).",
        "sync": "Owner-only: sync slash commands to Discord.",
        "play": "Queue a URL, playlist, or search. Uses YouTube Music for best accuracy.",
        "playnext": "Insert a track next in queue. Plain text uses YouTube Music direct.",
        "search": "Browse results and pick one to queue. Use when !play gets the wrong track.",
        "join": "Dock into your current voice channel.",
        "leave": "Disconnect and wipe the active session (DJ/mod only while 24/7 is on).",
        "pause": "Freeze playback in place.",
        "resume": "Resume the paused track.",
        "skip": "Vote-skip or instantly skip if you have control.",
        "prev": "Jump back to the last completed track.",
        "stop": "Stop playback and drop loop mode.",
        "queue": "Inspect the current track stack.",
        "nowplaying": "Open the live control panel with buttons.",
        "remove": "Pull one queued track by index.",
        "clear": "Flush the queued tracks.",
        "shuffle": "Randomize the upcoming queue.",
        "loop": "Cycle loop: off → single track → full queue → off.",
        "playlist": "Work with saved server playlists.",
        "setdj": "Assign the DJ role for protected controls.",
        "cleardj": "Remove the configured DJ role.",
        "dj": "Show the current DJ role.",
        "ping": "Check gateway latency.",
        "privacy": "See what the bot stores about you and for how long.",
        "forgetme": "Erase your play history and detach your ID from queues and playlists.",
        "commands": "Open the styled command atlas.",
        "help": "Show command details or category overviews.",
        "forceskip": "DJ-only immediate skip.",
        "move": "Move a track from one queue position to another.",
        "history": "Show the last tracks played this session.",
        "skipto": "Jump to a specific queue position, dropping tracks before it.",
        "replay": "Re-queue the current track to play again next.",
        "toptracks": "Show the most-played tracks for this server, all-time.",
        "toprequestors": "Show the top track requestors for this server, all-time.",
        "repeat": "Toggle single-track repeat for the current track.",
        "seek": "Jump to a position in the current track (`1:30`, `90`, `+30`, `-15`).",
        "volume": "Show or set playback volume (0-200%, DJ-only to change).",
        "vibe": "Discover similar songs via Last.fm and curate a playlist.",
        "vibe-save": "Save the active curation session as a named playlist.",
        "vibe-load": "Load a saved curated playlist into the queue.",
        "playlist save": "Save the current queue as a named server playlist.",
        "playlist load": "Queue every track from a saved playlist.",
        "playlist list": "List all saved playlists for this server.",
        "playlist show": "Show the tracks in a saved playlist.",
        "playlist delete": "Delete a saved playlist.",
        "mentions": "Toggle whether requester tags ping the user or just show their name.",
        "linkpreviews": "Toggle Discord's native YouTube preview on queue confirmations.",
        "refreshcookies": "Owner-only: replace cookies.txt via DM upload, with auto-rollback.",
    }

    def get_command_signature(self, command: commands.Command[Any, ..., Any]) -> str:
        prefix = self.context.clean_prefix
        signature = f"{prefix}{command.qualified_name}"
        if command.signature:
            signature = f"{signature} {command.signature}"
        return signature

    def _blurb_for(self, command: commands.Command[Any, ..., Any]) -> str:
        if command.help:
            return command.help.strip().splitlines()[0]
        blurb = self.COMMAND_BLURBS.get(command.qualified_name) or self.COMMAND_BLURBS.get(command.name)
        return blurb or "No summary set yet."

    def _base_embed(self, title: str, description: str) -> discord.Embed:
        bot_user = self.context.bot.user
        embed = discord.Embed(
            title=title,
            description=description,
            colour=EMBED_COLOUR,
        )
        if bot_user:
            embed.set_author(name="PyxeeBot Interface", icon_url=bot_user.display_avatar.url)
        if self.context.guild and self.context.guild.icon:
            embed.set_thumbnail(url=self.context.guild.icon.url)
        embed.set_footer(text="Use help <command> for focused details.")
        return embed

    def _style_for_cog(self, cog: commands.Cog | None) -> str:
        key = cog.__class__.__name__ if cog else None
        return self.CATEGORY_STYLES.get(key, self.CATEGORY_STYLES[None])

    def _format_command_line(self, command: commands.Command[Any, ..., Any]) -> str:
        return f"`{self.get_command_signature(command)}`\n{self._blurb_for(command)}"

    def _format_command_compact(self, command: commands.Command[Any, ..., Any]) -> str:
        sig = self.get_command_signature(command)
        blurb = self._blurb_for(command)
        return f"`{sig}` — {blurb}"

    async def send_bot_help(
        self, mapping: Mapping[commands.Cog | None, list[commands.Command[Any, ..., Any]]]
    ) -> None:
        prefix = self.context.clean_prefix

        ordered_cogs: list[commands.Cog | None] = [
            cog for cog in self.context.bot.cogs.values() if cog in mapping
        ]
        if None in mapping:
            ordered_cogs.append(None)

        categories: list[tuple[str, list[str]]] = []
        for cog in ordered_cogs:
            commands_for_cog = await self.filter_commands(mapping.get(cog, []), sort=True)
            if not commands_for_cog:
                continue
            title = self._style_for_cog(cog)
            lines = [self._format_command_compact(command) for command in commands_for_cog]
            categories.append((title, lines))

        total_commands = sum(len(lines) for _, lines in categories)

        description = (
            "Everything I can do, sorted into categories below. Pick one from the "
            "dropdown to see its commands — this stays out of your way until you ask.\n\n"
            f"**Quick start**\n`{prefix}join` → `{prefix}play <song>` → `{prefix}nowplaying`"
        )
        overview_embed = self._base_embed("PyxeeBot Command Atlas", description)
        bot_user = self.context.bot.user
        if bot_user:
            overview_embed.set_thumbnail(url=bot_user.display_avatar.url)
        for title, lines in categories:
            overview_embed.add_field(
                name=title,
                value=f"{len(lines)} command{'s' if len(lines) != 1 else ''}",
                inline=True,
            )
        overview_embed.set_footer(
            text=f"{total_commands} commands across {len(categories)} categories · "
            "Use the dropdown to browse, or help <command> for full details"
        )

        view = HelpOverviewView(
            categories=categories,
            overview_embed=overview_embed,
            colour=EMBED_COLOUR,
            total_commands=total_commands,
            author_id=self.context.author.id,
        )
        message = await self.get_destination().send(embed=overview_embed, view=view)
        view.message = message

    async def send_cog_help(self, cog: commands.Cog) -> None:
        commands_for_cog = await self.filter_commands(cog.get_commands(), sort=True)
        title = self._style_for_cog(cog)
        embed = self._base_embed(
            title,
            f"Focused view for `{cog.qualified_name}` commands.",
        )
        for command in commands_for_cog:
            embed.add_field(
                name=command.qualified_name,
                value=self._format_command_line(command),
                inline=False,
            )
        await self.get_destination().send(embed=embed)

    async def send_group_help(self, group: commands.Group[Any, ..., Any]) -> None:
        embed = self._base_embed(
            group.qualified_name,
            self._blurb_for(group),
        )
        embed.add_field(name="Usage", value=f"`{self.get_command_signature(group)}`", inline=False)
        aliases = ", ".join(f"`{alias}`" for alias in group.aliases) if group.aliases else "None"
        embed.add_field(name="Aliases", value=aliases, inline=True)
        if group.commands:
            filtered = await self.filter_commands(group.commands, sort=True)
            lines = [self._format_command_line(command) for command in filtered]
            embed.add_field(name="Subcommands", value="\n\n".join(lines), inline=False)
        await self.get_destination().send(embed=embed)

    async def send_command_help(self, command: commands.Command[Any, ..., Any]) -> None:
        cog = command.cog
        title = self._style_for_cog(cog)
        embed = self._base_embed(
            command.qualified_name,
            self._blurb_for(command),
        )
        embed.add_field(name="Usage", value=f"`{self.get_command_signature(command)}`", inline=False)
        aliases = ", ".join(f"`{alias}`" for alias in command.aliases) if command.aliases else "None"
        embed.add_field(name="Aliases", value=aliases, inline=True)
        embed.add_field(name="Category", value=title, inline=True)
        if isinstance(command, commands.Group) and command.commands:
            filtered = await self.filter_commands(command.commands, sort=True)
            embed.add_field(
                name="Subcommands",
                value="\n".join(f"`{subcommand.name}`" for subcommand in filtered),
                inline=False,
            )
        await self.get_destination().send(embed=embed)

    async def send_error_message(self, error: str, /) -> None:
        embed = self._base_embed("Help Error", error)
        await self.get_destination().send(embed=embed)


class MusicBot(commands.Bot):
    def __init__(self, settings: Settings, database: Database) -> None:
        # Only what the bot uses: guild/DM messages (prefix commands + the cookie-upload DM),
        # message content, guild + voice state. Discord's `default()` set also streams reaction,
        # typing, emoji, invite, scheduled-event, etc. dispatches nobody here listens to, each
        # of which costs CPU and cache memory on a 1 GB / 1/8-OCPU host. Interactions
        # (buttons, selects, slash commands) don't need an intent.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.guild_messages = True
        intents.dm_messages = True
        intents.message_content = True

        super().__init__(
            command_prefix=self._resolve_prefix,
            intents=intents,
            # Nothing reads the message cache (no edit/delete/reaction handlers); with
            # max_messages=None discord.py doesn't keep one at all.
            max_messages=None,
            help_command=PyxeeHelpCommand(),
            case_insensitive=True,
            # Track titles and other user-controlled text end up in plain-content messages;
            # never let them ping @everyone/@here or roles. User mentions stay on for the
            # opt-in requester-tag feature (!mentions).
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.settings = settings
        self.database = database
        self._prefix_cache: dict[int, str] = {}
        self._reconnect_announced_at: dict[int, float] = {}
        self._shutting_down = False
        self._retention_task: asyncio.Task[None] | None = None

    async def _retention_loop(self) -> None:
        """Delete play history older than HISTORY_RETENTION_DAYS, at startup and then daily."""
        log = logging.getLogger(__name__)
        while True:
            try:
                removed = await self.database.prune_play_history(self.settings.history_retention_days)
                if removed:
                    log.info(
                        "Retention: removed %d play-history rows older than %d days.",
                        removed,
                        self.settings.history_retention_days,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Play-history retention run failed.")
            await asyncio.sleep(24 * 60 * 60)

    async def setup_hook(self) -> None:
        await self._populate_owner_ids()
        self._retention_task = asyncio.create_task(self._retention_loop())
        await self.add_cog(AdminCog(self))
        await self.add_cog(MusicCog(self))
        # !vibe / !vibe-save / !vibe-load only do anything with a Last.fm key configured
        # (curation.py no-ops every API call without one — see CurationCog._lastfm).
        # Skip registering the cog entirely when there's no key, so those commands don't
        # clutter !commands with things that can't work yet. Everything that touches this
        # cog elsewhere (bot.close(), _lifecycle._cancel_curation_activity) already treats
        # it as optional via get_cog(...) is None checks, so this is safe to skip.
        if self.settings.lastfm_api_key:
            await self.add_cog(CurationCog(self))
        # Hybrid commands exist but were never synced, so they only ever worked as prefix
        # commands. Syncing is opt-in (SYNC_SLASH_COMMANDS=true) and runs once per start; the
        # owner-only `!sync` command does the same on demand.
        if self.settings.sync_slash_commands:
            try:
                synced = await self.tree.sync()
                logging.getLogger(__name__).info("Synced %d application commands.", len(synced))
            except discord.HTTPException as exc:
                logging.getLogger(__name__).warning("Application command sync failed: %s", exc)

    async def _populate_owner_ids(self) -> None:
        if not self.owner_id and not self.owner_ids:
            try:
                app_info = await self.application_info()
            except discord.HTTPException as exc:
                logging.getLogger(__name__).warning(
                    "Could not fetch application info (%s); owner checks will rely on BOT_OWNERS only.", exc
                )
                return
            if app_info.team:
                self.owner_ids = {
                    member.id
                    for member in app_info.team.members
                    if member.role in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
                }
            else:
                self.owner_id = app_info.owner.id

    async def _resolve_prefix(self, _: commands.Bot, message: discord.Message) -> list[str]:
        # A guild's custom prefix REPLACES the global default (matches both the
        # README's "per-server overrides" wording and !setprefix's own "Prefix
        # set to X" confirmation) — it doesn't just add an extra alias on top of
        # it. @mentioning the bot always still works as a fallback either way,
        # so admins can't lock themselves out by forgetting a custom prefix.
        prefix = self.settings.default_prefix
        if message.guild:
            guild_id = message.guild.id
            if guild_id in self._prefix_cache:
                custom: str | None = self._prefix_cache[guild_id]
            else:
                custom = await self.database.get_prefix(guild_id)
                self._prefix_cache[guild_id] = custom or ""
            if custom:
                prefix = custom
        return commands.when_mentioned_or(prefix)(self, message)

    async def get_active_prefix(self, guild: discord.Guild | None) -> str:
        if guild is None:
            return self.settings.default_prefix
        cached = self._prefix_cache.get(guild.id)
        if cached is not None:
            return cached or self.settings.default_prefix
        return await self.database.get_prefix(guild.id) or self.settings.default_prefix

    def invalidate_prefix_cache(self, guild_id: int) -> None:
        self._prefix_cache.pop(guild_id, None)

    async def on_ready(self) -> None:
        activity = discord.Activity(type=discord.ActivityType.watching, name=self.settings.bot_activity_url)
        await self.change_presence(activity=activity)
        logging.getLogger(__name__).info(
            "Logged in as %s (%s)", self.user, self.user.id if self.user else "unknown"
        )
        await self._maybe_announce_reconnects()

    async def _maybe_announce_reconnects(self) -> None:
        now = time.monotonic()
        for guild in self.guilds:
            last = self._reconnect_announced_at.get(guild.id, float("-inf"))
            if now - last < 60.0:
                continue
            try:
                rows = await self.database.load_queue_snapshot(guild.id)
            except Exception:
                continue
            if not rows:
                continue
            self._reconnect_announced_at[guild.id] = now
            music_cog = self.cogs.get("MusicCog")
            player = music_cog.players.get(guild.id) if isinstance(music_cog, MusicCog) else None
            if player is not None and player.voice_client is not None and player.voice_client.is_connected():
                continue
            announce_id = player.announce_channel_id if player else None
            channel = guild.get_channel(announce_id) if isinstance(announce_id, int) else guild.system_channel
            if channel is None or not isinstance(channel, discord.abc.Messageable):
                continue
            with contextlib.suppress(discord.HTTPException):
                await channel.send(
                    "🔌 Reconnected — your queue has been preserved and will resume on `!join`."
                )

    async def on_command_error(self, context: commands.Context[Any], error: commands.CommandError) -> None:
        if hasattr(context.command, "on_error"):
            return
        if self._shutting_down:
            return

        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CommandOnCooldown):
            await context.send(f"Slow down — retry in `{error.retry_after:.1f}s`.", delete_after=6)
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await context.send(f"Missing argument: `{error.param.name}`.", delete_after=8)
            return
        if isinstance(error, commands.BadArgument):
            await context.send(str(error), delete_after=8)
            return
        if isinstance(error, commands.CheckFailure):
            # Single place that reports check failures (including the DJ check's own
            # message) — MusicCog no longer has a second handler, which used to make
            # every such error show up twice.
            await context.send(
                str(error) or "You do not have permission to use this command.", delete_after=8
            )
            return

        logging.getLogger(__name__).exception("Unhandled command error", exc_info=error)
        await context.send("An unexpected error occurred. Check the logs for details.")

    async def close(self) -> None:
        self._shutting_down = True
        if self._retention_task is not None:
            self._retention_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._retention_task
        music_cog = self.cogs.get("MusicCog")
        if isinstance(music_cog, MusicCog):
            await music_cog.shutdown()
        curation_cog = self.cogs.get("CurationCog")
        if isinstance(curation_cog, CurationCog):
            await curation_cog.shutdown()
        await self.database.close()
        await super().close()


def configure_logging(settings: Settings) -> None:
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    handlers[0].setFormatter(formatter)

    if settings.log_to_file:
        file_handler = logging.FileHandler(
            settings.log_dir / "musicbot.log",
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(getattr(logging, settings.log_level, logging.INFO))
    for handler in handlers:
        root_logger.addHandler(handler)

    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("yt_dlp").setLevel(logging.WARNING)


async def _async_run() -> None:
    settings = load_settings()
    scrub_secrets_from_environment()
    configure_logging(settings)
    dave_watchdog.install()
    voice_pacing.install()
    database = Database(settings.db_path)
    try:
        await database.initialize()
    except BaseException:
        # aiosqlite runs a non-daemon worker thread; if initialize() fails after connecting
        # (bad schema, locked file) and the connection is never closed, the process hangs
        # at exit instead of failing fast and letting systemd restart it.
        await database.close()
        raise
    async with MusicBot(settings=settings, database=database) as bot:
        loop = asyncio.get_running_loop()

        def _handle_sigterm() -> None:
            logging.getLogger(__name__).info("SIGTERM received — initiating graceful shutdown.")
            task = asyncio.create_task(bot.close())
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)

        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

        await bot.start(settings.token)


def run() -> None:
    asyncio.run(_async_run())
