# Commands

Default prefix is `!` (change per server with `!setprefix`). "DJ" means the configured DJ role *or* the Manage Server permission.

## Playback

| Command | Aliases | Description |
|---|---|---|
| `!join` | `summon` | Join your voice channel |
| `!leave` | `disconnect` | Leave the voice channel (DJ/mod/owner only while 24/7 is on) |
| `!play <query>` | `p` | Queue a URL, playlist, or search query |
| `!playnext <query>` | `pn` | Queue a track immediately after the current one (DJ-only) |
| `!pause` | — | Pause playback |
| `!resume` | — | Resume playback |
| `!skip` | `next` | Vote-skip (instant if you're the requester or a DJ; requires ≥50% of listeners otherwise) |
| `!forceskip` | `fs` | Immediate skip, DJ-only |
| `!skipto <position>` | — | Jump to a queue position, dropping everything before it (DJ-only) |
| `!prev` | `previous`, `back` | Requeue the last-played track |
| `!stop` | — | Clear the queue and disconnect |
| `!loop` | — | Cycle loop mode: Off → Single track → Entire queue (DJ-only) |
| `!repeat` | `rp` | Toggle single-track loop on/off for the current track |
| `!replay` | — | Re-queue the current track to play immediately next (DJ-only) |
| `!seek <time>` | — | Jump to a position in the current track — `1:30`, `90`, or relative `+30`/`-15` (requester or DJ) |
| `!volume [0-200]` | `vol` | Show the current volume, or set it (DJ-only) |
| `!nowplaying` | `np` | Show the now-playing embed |

## Queue

| Command | Aliases | Description |
|---|---|---|
| `!queue` | `q` | Show the current queue |
| `!clear` | — | Clear the entire queue (DJ-only) |
| `!shuffle` | — | Shuffle the queue (DJ-only) |
| `!move <from> <to>` | — | Move a track to a different queue position (DJ-only) |
| `!remove <position>` | — | Remove a track (requester or DJ) |
| `!history` | — | Show recently played tracks (session only) |
| `!toptracks` | `top` | Show the all-time most-played tracks for this server |
| `!toprequestors` | `topreqs` | Show the all-time top track requestors for this server |

## Search

| Command | Aliases | Description |
|---|---|---|
| `!search <query>` | `find`, `s` | Browse up to 10 interactive results before queuing |

## Playlists

| Command | Aliases | Description |
|---|---|---|
| `!playlist save <name>` | — | Save the current queue as a named server playlist (overwriting an existing one needs its creator or a DJ; max 50 per server) |
| `!playlist load <name>` | — | Load a saved playlist into the queue |
| `!playlist list` | — | List saved playlists for this server |
| `!playlist show <name>` | — | Preview the tracks in a saved playlist |
| `!playlist delete <name>` | — | Delete a saved playlist |

## Curation

| Command | Aliases | Description |
|---|---|---|
| `!vibe <query>` | `vb` | Discover similar tracks via Last.fm and queue them interactively. Cooldown: 1 use / 15s per guild |
| `!vibe-save <name>` | `vsave` | Save the current vibe session's tracks as a named playlist |
| `!vibe-load <name>` | `vload` | Load and re-queue a saved vibe playlist |

## Admin & Settings

| Command | Aliases | Description |
|---|---|---|
| `!setprefix <prefix>` | — | Change the command prefix for this server (Manage Server) |
| `!setdj <role>` | — | Set the DJ role (Manage Server) |
| `!cleardj` | — | Remove the DJ role (Manage Server) |
| `!dj` | — | Show the current DJ role |
| `!stay` | — | Toggle 24/7 mode — bot stays connected when the queue empties (Manage Server) |
| `!autoplay` | — | Toggle per-server autoplay — queues a similar track when the queue empties (Manage Server) |
| `!mentions` | — | Toggle whether requester tags ping the user or show a display name (Manage Server) |
| `!linkpreviews` | `preview`, `previews` | Toggle Discord's native YouTube preview on queue confirmations (Manage Server) |
| `!stats` | — | Show bot process stats: versions, guild count, voice connections, RSS, latency (owner only) |
| `!sync` | — | Push slash commands to Discord (global sync) (owner only) |
| `!refreshcookies` | — | Replace the yt-dlp cookies file by DM; the new file is live-tested and rolled back on failure (owner only) |
| `!ping` | — | Check gateway latency |
| `!privacy` | — | Show what the bot stores about you and for how long |
| `!forgetme confirm` | — | Erase your play history and detach your ID from queued tracks and playlists you created, on every server. Without `confirm` it only explains what would be deleted |
| `!commands` | `cmds` | Open the command help menu |

[← Back to the README](../README.md)
