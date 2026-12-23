import asyncio
import logging
import os

import discord
import wavelink
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger("bot.music")

LAVALINK_HOST = os.environ.get("LAVALINK_HOST", "lavalink")
LAVALINK_PORT = os.environ.get("LAVALINK_PORT", "2333")
LAVALINK_PASSWORD = os.environ.get("LAVALINK_SERVER_PASSWORD")
LAVALINK_SECURE = os.environ.get("LAVALINK_SECURE", "false").lower() == "true"

MAX_QUEUE_PREVIEW = 10
# Obergrenzen in Sekunden, damit /play immer antwortet statt bei "denkt nach..." zu hängen.
SEARCH_TIMEOUT = 20
VOICE_TIMEOUT = 15

# Discord verlangt in Sprachkanälen Ende-zu-Ende-Verschlüsselung (DAVE) und trennt Clients
# ohne Unterstützung mit Close-Code 4017. Lavalink kann das erst ab dieser Version.
MIN_LAVALINK_VERSION = (4, 2, 0)

NODE_UNAVAILABLE_MESSAGE = (
    "Der Musik-Server (Lavalink) ist aktuell nicht erreichbar. Läuft der Lavalink-Container?"
)


def format_duration(length_ms: int) -> str:
    seconds = length_ms // 1000
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


class MusicPlayer(wavelink.Player):
    """Eigene Player-Klasse, nur um den Text-Channel für Now-Playing-Nachrichten zu merken."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.text_channel: discord.abc.Messageable | None = None


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._connect_task: asyncio.Task | None = None
        self._connect_locks: dict[int, asyncio.Lock] = {}
        self._outdated_lavalink: str | None = None

    async def cog_load(self) -> None:
        if not LAVALINK_PASSWORD:
            logger.warning(
                "LAVALINK_SERVER_PASSWORD ist nicht gesetzt - das Musik-Feature bleibt deaktiviert, "
                "bis ein Lavalink-Node konfiguriert ist."
            )
            return

        scheme = "https" if LAVALINK_SECURE else "http"
        node = wavelink.Node(uri=f"{scheme}://{LAVALINK_HOST}:{LAVALINK_PORT}", password=LAVALINK_PASSWORD)
        # wavelink.Pool.connect() versucht bei nicht erreichbarem Node unbegrenzt oft (mit
        # Backoff) erneut zu verbinden und würde hier sonst den kompletten Bot-Start
        # blockieren (setup_hook wartet auf cog_load) - deshalb als Hintergrund-Task, damit
        # ein noch nicht bereiter oder dauerhaft nicht erreichbarer Lavalink-Node den Rest
        # des Bots nicht aufhält.
        self._connect_task = asyncio.create_task(self._connect_node(node))

    async def cog_unload(self) -> None:
        if self._connect_task is not None:
            self._connect_task.cancel()
        if wavelink.Pool.nodes:
            await wavelink.Pool.close()

    async def _connect_node(self, node: wavelink.Node) -> None:
        try:
            await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)
        except Exception:
            logger.exception("Verbindung zum Lavalink-Node fehlgeschlagen.")

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        logger.info("Lavalink-Node verbunden: %s (Session-ID: %s)", payload.node.uri, payload.session_id)

        # Nach einem Lavalink-Neustart kennt der Server die alten Player nicht mehr. Ohne
        # Aufräumen würde das nächste /play in einen Player ohne Sprachverbindung laufen.
        if not payload.resumed:
            for player in list(payload.node.players.values()):
                await self._discard_player(player)

        try:
            info = await payload.node.fetch_info()
        except Exception:
            logger.warning("Lavalink-Version konnte nicht abgefragt werden.", exc_info=True)
            return

        version = info.version
        if (version.major, version.minor, version.patch) < MIN_LAVALINK_VERSION:
            self._outdated_lavalink = version.semver
            logger.error(
                "Lavalink %s ist zu alt: Discord-Sprachkanäle brauchen mindestens Version %s.",
                version.semver,
                ".".join(map(str, MIN_LAVALINK_VERSION)),
            )
        else:
            self._outdated_lavalink = None
            logger.info("Lavalink-Version: %s", version.semver)

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player = payload.player
        if not isinstance(player, MusicPlayer) or player.text_channel is None:
            return

        track = payload.track
        embed = discord.Embed(
            title="🎵 Jetzt läuft",
            description=f"[{track.title}]({track.uri})" if track.uri else track.title,
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Künstler", value=track.author or "Unbekannt", inline=True)
        embed.add_field(name="Dauer", value=format_duration(track.length), inline=True)
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)
        if track.source:
            embed.set_footer(text=f"Quelle: {track.source.capitalize()}")

        try:
            await player.text_channel.send(embed=embed)
        except discord.Forbidden:
            pass

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        # Das nächste Lied startet Wavelink selbst (autoplay), hier wird nur informiert.
        logger.error("Wiedergabe von %r fehlgeschlagen: %s", payload.track.title, payload.exception)
        reason = payload.exception.get("message") or "unbekannter Fehler"
        await self._notify(
            payload.player, f"⚠️ **{payload.track.title}** konnte nicht abgespielt werden: {reason}"
        )

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        # Bei einem hängenden Track schickt Lavalink kein Track-Ende, die Warteschlange
        # würde ohne skip() also stehen bleiben.
        logger.error("Wiedergabe von %r hängt, wird übersprungen.", payload.track.title)
        await self._notify(payload.player, f"⚠️ **{payload.track.title}** hängt und wird übersprungen.")
        if payload.player is not None:
            await payload.player.skip(force=True)

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: wavelink.WebsocketClosedEventPayload) -> None:
        logger.warning("Discord-Sprachverbindung geschlossen: %s (%s)", payload.code, payload.reason)
        if payload.code is wavelink.DiscordVoiceCloseType.DAVE_PROTOCOL_REQUIRED:
            await self._notify(payload.player, f"⚠️ {self._outdated_message()}")

    def _outdated_message(self) -> str:
        installed = f" (installiert: {self._outdated_lavalink})" if self._outdated_lavalink else ""
        minimum = ".".join(map(str, MIN_LAVALINK_VERSION))
        return (
            f"Discord lehnt die Sprachverbindung ab, weil Lavalink zu alt ist{installed}. "
            f"Nötig ist mindestens Version {minimum} - bitte den Lavalink-Container aktualisieren."
        )

    @staticmethod
    async def _notify(player: wavelink.Player | None, message: str) -> None:
        if not isinstance(player, MusicPlayer) or player.text_channel is None:
            return
        try:
            await player.text_channel.send(message)
        except discord.HTTPException:
            logger.warning("Musik-Hinweis konnte nicht gesendet werden: %s", message)

    @staticmethod
    async def _discard_player(player: discord.VoiceProtocol) -> None:
        """Räumt einen Player ohne funktionierende Sprachverbindung vollständig ab."""
        try:
            await player.disconnect(force=True)
        except Exception:
            logger.warning("Defekter Player konnte nicht sauber getrennt werden.", exc_info=True)
            player.cleanup()

    async def _connect_player(
        self, voice_channel: discord.VoiceChannel | discord.StageChannel, text_channel: discord.abc.Messageable
    ) -> MusicPlayer:
        def create_player(client: discord.Client, channel: discord.abc.Connectable) -> MusicPlayer:
            # Text-Channel schon vor dem Verbinden setzen, damit auch Fehler während des
            # Verbindungsaufbaus (z. B. Close-Code 4017) gemeldet werden können.
            player = MusicPlayer(client, channel)
            player.text_channel = text_channel
            return player

        try:
            return await voice_channel.connect(cls=create_player, timeout=VOICE_TIMEOUT, self_deaf=True)
        except wavelink.ChannelTimeoutException:
            # discord.py räumt nur bei asyncio.TimeoutError auf, Wavelink wirft aber eine
            # eigene Exception - der halbfertige Player bliebe sonst für immer registriert.
            if voice_channel.guild.voice_client is not None:
                await self._discard_player(voice_channel.guild.voice_client)
            raise

    @staticmethod
    def _get_player(interaction: discord.Interaction) -> MusicPlayer | None:
        return interaction.guild.voice_client if isinstance(interaction.guild.voice_client, MusicPlayer) else None

    @staticmethod
    async def _search_track(query: str) -> wavelink.Search:
        """Sucht einen Song/Link. Bei reinen Songnamen liefert YouTube Music (Standard-Quelle)
        nicht immer einen Treffer - in dem Fall wird zusätzlich mit der regulären
        YouTube-Suche nachgesucht, bevor aufgegeben wird."""
        try:
            result = await wavelink.Playable.search(query)
        except wavelink.LavalinkLoadException:
            result = None

        if not result:
            result = await wavelink.Playable.search(query, source=wavelink.TrackSource.YouTube)

        return result

    @app_commands.command(
        name="play",
        description="Spielt einen Song oder eine Playlist ab (YouTube, Spotify, Apple Music, SoundCloud).",
    )
    @app_commands.describe(query="Songname, Künstler oder ein Link (YouTube/Spotify/Apple Music/SoundCloud).")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        if not any(node.status is wavelink.NodeStatus.CONNECTED for node in wavelink.Pool.nodes.values()):
            await interaction.response.send_message(NODE_UNAVAILABLE_MESSAGE, ephemeral=True)
            return

        voice_state = interaction.user.voice if isinstance(interaction.user, discord.Member) else None
        if voice_state is None or voice_state.channel is None:
            await interaction.response.send_message(
                "Du musst zuerst einem Sprachkanal beitreten.", ephemeral=True
            )
            return

        voice_channel = voice_state.channel
        await interaction.response.defer()

        # Lock pro Server: Zwei gleichzeitige /play sollen sich einen Verbindungsaufbau teilen.
        async with self._connect_locks.setdefault(interaction.guild.id, asyncio.Lock()):
            player = self._get_player(interaction)
            if player is not None and not player.connected:
                await self._discard_player(player)
                player = None

            if player is None:
                try:
                    player = await self._connect_player(voice_channel, interaction.channel)
                except discord.ClientException:
                    await interaction.followup.send(
                        "Ich bin bereits mit einem Sprachkanal verbunden.", ephemeral=True
                    )
                    return
                except wavelink.InvalidNodeException:
                    await interaction.followup.send(NODE_UNAVAILABLE_MESSAGE, ephemeral=True)
                    return
                except wavelink.ChannelTimeoutException:
                    logger.error("Verbindung mit Sprachkanal %s fehlgeschlagen (Timeout).", voice_channel)
                    await interaction.followup.send(
                        self._outdated_message()
                        if self._outdated_lavalink
                        else "Zeitüberschreitung beim Verbinden mit dem Sprachkanal. Darf ich dort beitreten "
                        "und sprechen? Falls ja, bitte das Lavalink-Log prüfen.",
                        ephemeral=True,
                    )
                    return

        if player.channel.id != voice_channel.id:
            await interaction.followup.send(f"Ich bin bereits in {player.channel.mention} aktiv.", ephemeral=True)
            return

        player.autoplay = wavelink.AutoPlayMode.partial
        player.text_channel = interaction.channel

        try:
            result = await asyncio.wait_for(self._search_track(query), timeout=SEARCH_TIMEOUT)
        except asyncio.TimeoutError:
            logger.error("Songsuche nach %ss abgebrochen (Lavalink antwortet nicht): %s", SEARCH_TIMEOUT, query)
            await interaction.followup.send(
                "Die Suche hat zu lange gedauert. Lavalink/YouTube antwortet nicht - bitte das Lavalink-Log prüfen.",
                ephemeral=True,
            )
            return
        except wavelink.LavalinkLoadException as error:
            logger.error("Lavalink konnte %r nicht laden: %s (%s)", query, error.error, error.cause)
            reason = error.error or "unbekannter Fehler"
            await interaction.followup.send(f"Das konnte nicht geladen werden: {reason}", ephemeral=True)
            return
        except wavelink.InvalidNodeException:
            await interaction.followup.send(NODE_UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        except Exception:
            logger.exception("Fehler bei der Songsuche für Query: %s", query)
            await interaction.followup.send("Der Musik-Server ist aktuell nicht erreichbar.", ephemeral=True)
            return

        if not result:
            await interaction.followup.send("Keine Ergebnisse gefunden.", ephemeral=True)
            return

        if isinstance(result, wavelink.Playlist):
            added = await player.queue.put_wait(result)
            await interaction.followup.send(
                f"🎶 Playlist **{result.name}** mit {added} Song(s) zur Warteschlange hinzugefügt."
            )
        else:
            track = result[0]
            await player.queue.put_wait(track)
            await interaction.followup.send(f"🎶 **{track.title}** zur Warteschlange hinzugefügt.")

        if not player.playing and not player.queue.is_empty:
            try:
                await player.play(player.queue.get())
            except (wavelink.LavalinkException, wavelink.NodeException):
                logger.exception("Lavalink konnte die Wiedergabe nicht starten.")
                await interaction.followup.send(
                    "Lavalink konnte die Wiedergabe nicht starten - bitte das Lavalink-Log prüfen.", ephemeral=True
                )

    @app_commands.command(name="skip", description="Überspringt den aktuellen Song.")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self._get_player(interaction)
        if player is None or not player.playing:
            await interaction.response.send_message("Aktuell läuft kein Song.", ephemeral=True)
            return

        track = player.current
        await player.skip(force=True)
        await interaction.response.send_message(
            f"⏭️ **{track.title if track else 'Song'}** wurde übersprungen."
        )

    @app_commands.command(name="queue", description="Zeigt die aktuelle Warteschlange an.")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self._get_player(interaction)
        if player is None or (not player.playing and player.queue.is_empty):
            await interaction.response.send_message("Die Warteschlange ist leer.", ephemeral=True)
            return

        embed = discord.Embed(title="🎶 Warteschlange", color=discord.Color.blurple())
        if player.current:
            current = player.current
            value = f"[{current.title}]({current.uri})" if current.uri else current.title
            embed.add_field(name="Aktuell", value=value, inline=False)

        upcoming = list(player.queue)[:MAX_QUEUE_PREVIEW]
        if upcoming:
            lines = [f"**{i}.** {track.title}" for i, track in enumerate(upcoming, start=1)]
            if len(player.queue) > MAX_QUEUE_PREVIEW:
                lines.append(f"… und {len(player.queue) - MAX_QUEUE_PREVIEW} weitere")
            embed.add_field(name=f"Nächste Songs ({len(player.queue)})", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="Nächste Songs", value="—", inline=False)

        await interaction.response.send_message(embed=embed)

    async def _stop_and_leave(self, interaction: discord.Interaction) -> None:
        player = self._get_player(interaction)
        if player is None:
            await interaction.response.send_message("Ich bin aktuell in keinem Sprachkanal.", ephemeral=True)
            return

        player.queue.clear()
        await player.disconnect()
        await interaction.response.send_message("⏹️ Musik gestoppt, Sprachkanal verlassen.")

    @app_commands.command(name="stop", description="Stoppt die Musik und verlässt den Sprachkanal.")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        await self._stop_and_leave(interaction)

    @app_commands.command(name="leave", description="Verlässt den Sprachkanal und stoppt die Musik.")
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction) -> None:
        await self._stop_and_leave(interaction)

    @play.error
    @skip.error
    @queue.error
    @stop.error
    @leave.error
    async def on_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.NoPrivateMessage):
            message = "Dieser Befehl funktioniert nur auf einem Server."
        else:
            logger.error("Unerwarteter Fehler in einem Musik-Befehl.", exc_info=error)
            message = "Da ist etwas schiefgelaufen - Details stehen im Bot-Log."

        # Nach defer() bleibt "denkt nach..." stehen, bis eine Followup-Nachricht kommt.
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))
