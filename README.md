<div align="center">

<img src="assets/logo.png" alt="PyxeeBot" width="120" />

# PyxeeBot

**A self-hosted Discord music bot built for music communities that care about getting the right track.**

Stream from YouTube · Last.fm curation · Live controls

[![Python](https://img.shields.io/badge/Python-3.11%2B-3572A5?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![discord.py](https://img.shields.io/badge/discord.py-2.7.1-5865F2?style=flat-square&logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![yt-dlp](https://img.shields.io/badge/yt--dlp-2026.12.12-CC0000?style=flat-square&logo=youtube&logoColor=white)](https://github.com/yt-dlp/yt-dlp)
[![License](https://img.shields.io/badge/License-MIT-64748b?style=flat-square)](LICENSE)
[![Website](https://img.shields.io/badge/Website-PyxeeBot-FFAA40?style=flat-square)](https://pylxyr.github.io/PyxeeBot-Page/)

</div>

A self-hosted Discord music bot built for music communities that care about getting the right track. It runs comfortably on a single-core, 1 GB VPS, including the Always Free tiers of Oracle Cloud and Google Cloud.

## Highlights

- **Play anything from YouTube.** Paste a link or playlist, or type a name. `!play` queues the top match; `!search` lets you pick from up to 10.
- **Control it from Discord.** Vote-skip, seek, volume, loop modes, shuffle, move and remove, plus a live now-playing panel with buttons.
- **Find more music with Last.fm** *(optional)*. `!vibe` suggests similar tracks you can deselect before queuing, and `!autoplay` keeps the music going when the queue runs dry.
- **Pick up where you left off.** Queues survive restarts. Save named playlists per server and see your server's most-played tracks and top requestors.
- **Safe for your server.** Mentions in track titles can't ping roles or `@everyone`, internal and private addresses are refused, and people can see and erase what the bot stores about them with `!privacy` and `!forgetme`.

## Try it

```text
!join
!play never gonna give you up
!queue
```

That's it. `!commands` opens the in-Discord help menu, and the full list is in the [command reference](docs/commands.md).

## Run your own

You need Python 3.11+, FFmpeg and a Discord bot token with the **Message Content** intent enabled. On a fresh Ubuntu or Debian VPS, one script installs everything, asks for your token, prints the invite link and starts the bot:

```bash
git clone https://github.com/Pylxyr/PyxeeBot.git ~/musicbot
cd ~/musicbot
bash deploy/setup.sh   # or setup_oracle.sh / setup_gcp.sh
```

Other platforms and manual steps are in the [installation guide](docs/installation.md).

## Documentation

| Guide | What's in it |
|---|---|
| [Commands](docs/commands.md) | Every command, its aliases and who can use it |
| [Installation](docs/installation.md) | Requirements, VPS setup scripts, manual setup, running as a service |
| [Configuration](docs/configuration.md) | Every `.env` setting and its default |
| [Security and privacy](docs/security.md) | How the bot is hardened and what data it stores |
| [Architecture](docs/architecture.md) | How playback, queues and extraction work |
| [Development](docs/development.md) | Project layout, running the checks, contributing |

## License

MIT. See [LICENSE](LICENSE).
