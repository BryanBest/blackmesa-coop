# Black Mesa Co-Op server (SourceCoop) for Unraid

A Docker image that runs a **Black Mesa Dedicated Server** with
[SourceCoop](https://github.com/ampreeT/SourceCoop), so you and your friends can play the
Black Mesa campaign together.

The image is small. On first start, the container downloads the game server (Steam app
346680, about 30 GB) and installs Metamod:Source, SourceMod, Accelerator and SourceCoop
into your appdata folder. On each restart it checks for updates and only reinstalls a
component when its version has changed. It follows the steps of SourceCoop's
[official Linux installer](https://github.com/ampreeT/SourceCoop/blob/master/scripts/srccoop-bms-linux-install.sh).

## 1. Publish the image (one-time)

1. Push to `main` on https://github.com/BryanBest/blackmesa-coop.
2. The **Build and publish image** workflow builds `ghcr.io/bryanbest/blackmesa-coop:latest`.
   Check its progress in the repository's **Actions** tab.
3. Under **Packages → blackmesa-coop → Package settings**, make sure visibility is **Public**.
   Otherwise, Unraid needs a GitHub token to pull the image.

The workflow also rebuilds weekly to pick up Debian security updates. Game, SourceMod and
SourceCoop updates don't need a new image; restart the container to get them.

## 2. Install on Unraid

1. Copy `unraid/blackmesa-coop.xml` to the flash drive at
   `/boot/config/plugins/dockerMan/templates-user/my-BlackMesa-Coop.xml`.
   You can use the `flash` SMB share at `config/plugins/dockerMan/templates-user/`.
2. In **Docker → Add Container**, choose **BlackMesa-Coop** from the *Template* dropdown.
3. Set the server name and password, then click **Apply**.
4. Open the container's **Logs**. The first start downloads about 30 GB. The server is ready
   when you see the map `bm_c0a0a` load and `VAC secure mode is activated`.
5. On your router, forward **27015 TCP and UDP** to the Unraid server's IP address.

**Map Server data to a pool path, not `/mnt/user`.** Use `/mnt/cache/appdata/blackmesa-coop`
(or `/mnt/<your-pool>/...`). The Black Mesa server is a 32-bit program and can't open files
through Unraid's `/mnt/user` share layer, which gives files 64-bit inode numbers. On
`/mnt/user` it crashes at startup with *"Out of memory or address space"*. Also keep the
`appdata` share on the pool, with no mover to the array.

Keep the host ports the same as the container ports (27015). If you need a different port,
change both the port mapping and the `PORT` variable to the same value. This makes the
server advertise the correct port.

## Web UI

Click the container icon in Unraid's **Docker** tab and choose **WebUI**, or open
`http://<unraid-ip>:27080`. From there you can:

- see the server state, current map, players and uptime
- start, stop and restart the server without restarting the container
  (**Restart & update** checks for game and addon updates; **Quick restart** skips them)
- change the map, send a chat message and kick players
- use the server console: live output and commands
- edit `server.cfg`, `mapcycle.txt`, `admins_simple.ini`, `srccoop.cfg` and `autoexec.cfg`
- save campaign progress now, or start the campaign over

Set **Web UI password** (`WEBUI_PASSWORD`) to require a password; any user name works.
Without one, anyone on your network can control the server. Don't forward port 27080 on your
router. If port 27080 is already in use on your Unraid server, change the host port of
**Web UI port** in the template.

If the server stops unexpectedly, the web UI restarts it. After three quick failures in a
row it waits for you to press **Start**, so you can read the console first.

Container variables (server name, passwords and so on) still come from the Unraid template.
The web UI shows them under **Settings**, but you change them in Unraid.

## 3. Join

Friends open the console in Black Mesa (enable it under *Options → Keyboard → Advanced*)
and run:

```
connect <your-public-ip>:27015
password <server-password>
```

They can also find the server in the server browser under the **Internet** tab. On your
own LAN, use the Unraid server's local IP address.

## Configuration

### Container variables

| Variable | Default | Purpose |
|---|---|---|
| `SERVER_NAME` | `Black Mesa: Cooperative` | Name shown in the server browser |
| `SERVER_PASSWORD` | *(empty)* | Join password. Empty means an open server |
| `RCON_PASSWORD` | *(empty)* | Empty means RCON is disabled |
| `MAXPLAYERS` | `32` | Number of player slots |
| `START_MAP` | `bm_c0a0a` | Map loaded on startup |
| `UPDATE_ON_START` | `true` | Run a SteamCMD update on each start |
| `VALIDATE` | `false` | Verify all game files on start (slow; use it to repair a broken install) |
| `SOURCECOOP_VERSION` | `latest` | `latest` or a release tag such as `v1.6` |
| `SOURCEMOD_URL` | *(empty)* | Empty means SourceMod 1.12 build 7163 (see below). `latest` means the newest 1.12 build. You can also give a full `.tar.gz` URL |
| `METAMOD_BRANCH` | `1.12` | Metamod:Source branch. The latest build of this branch is used |
| `INSTALL_ACCELERATOR` | `true` | Install the Accelerator crash reporter |
| `DELETE_TEXTURE_VPKS` | `false` | Delete texture packs the server doesn't need (saves about 9 GB) |
| `AUTOSAVE` | `true` | Save the current map and each player's gear automatically (see [Progress and autosave](#progress-and-autosave)) |
| `RESUME_PROGRESS` | `true` | On start, load the last saved map instead of `START_MAP` |
| `AUTOSAVE_INTERVAL` | `120` | Seconds between gear saves |
| `READYUP` | `true` | Wait for everyone to type `!ready` at the start of a session (see [Ready-up](#ready-up)) |
| `READYUP_TIMEOUT` | `600` | Seconds to wait for `!ready` before starting anyway. `0` means wait until everyone is ready |
| `READYUP_IDLE_RELOAD` | `600` | Reload the current map after the server has been empty this long, so the next session waits for ready-up. `0` turns it off |
| `EXTRA_ARGS` | *(empty)* | Extra srcds arguments, for example `-tickrate 66` |
| `WEBUI_PASSWORD` | *(empty)* | Password for the web UI. Empty means no password |
| `WEBUI` | `true` | `false` runs the server directly, with no web UI |
| `PUID` / `PGID` | `99` / `100` | Owner of the files in appdata |

### Files in appdata (`/mnt/cache/appdata/blackmesa-coop`)

| Path | Notes |
|---|---|
| `server/bms/cfg/server.cfg` | Created once; you can edit it freely. Keep `exec docker.cfg` as the **last** line |
| `server/bms/cfg/mapcycle.txt` | Created once with the campaign maps |
| `server/bms/cfg/docker.cfg` | **Regenerated on every start** from the variables above. Don't edit it |
| `server/bms/cfg/sourcemod/srccoop.cfg` | SourceCoop settings (created after the first run) |
| `server/bms/addons/sourcemod/configs/admins_simple.ini` | SourceMod admins |
| `server/bms/custom/` | Workshop or custom maps (`.vpk` files or folders) |
| `.versions/` | Installed addon versions. Delete a file here to force a reinstall |

When SourceMod updates, your files in `addons/sourcemod/configs` and `cfg/sourcemod` are
kept. New default files are added, but existing ones are not overwritten.

### Make yourself an admin

Add your SteamID to `server/bms/addons/sourcemod/configs/admins_simple.ini`:

```
"STEAM_0:1:12345678"  "99:z"
```

Then restart the container, or run `sm_reloadadmins` in the console. Admins can use the
SourceCoop commands and votes listed in the
[SourceCoop README](https://github.com/ampreeT/SourceCoop#-commands).

### Server console

The easiest way is the **Console** tab in the [web UI](#web-ui). You can also click the
container icon in Unraid, choose **Console** and run:

```bash
docker attach BlackMesa-Coop
```

Detach with `Ctrl+P` then `Ctrl+Q`. Don't use `Ctrl+C`, because it stops the server.
Useful commands: `status`, `sm plugins list`, `changelevel bm_c1a0a`.

### Workshop maps

Copy each map's `.vpk` file (or folder) into `server/bms/custom/`. Players must subscribe
to the same workshop item. The
[official SourceCoop collection](https://steamcommunity.com/sharedfiles/filedetails/?id=2375865650)
lists the supported maps. For details, see the
[Server running tips](https://github.com/ampreeT/SourceCoop/wiki/Server-running-tips).

## Progress and autosave

SourceCoop has no save game of its own, so the image includes a small SourceMod plugin,
`srccoop_autosave` (source in [`plugin/`](plugin/srccoop_autosave.sp)). It's compiled when
the image is built.

**What's saved**
- **The current map:** recorded every time a map starts. After a restart (container
  restart, Unraid reboot or crash), the server starts on that map instead of `START_MAP`.
- **Each player's gear:** health, armor, weapons and ammo, saved every 2 minutes and
  whenever someone leaves. When a player rejoins after a restart, the server gives their
  gear back once and shows *"[Autosave] Restored your gear from the last session."* in chat.
  Players who left earlier keep their saved gear.

**What isn't saved:** your position within a map. After a restart you begin at the start
of the map you were on.

**Start the campaign over:** in the server console, run:

```
sc_autosave_reset
changelevel bm_c0a0a
```

You can also set `RESUME_PROGRESS=false` to always start at `START_MAP`, or `AUTOSAVE=false`
to turn the feature off completely. Run `sc_autosave_now` to save immediately, for example
just before restarting the container.

Save files live in `server/bms/addons/sourcemod/data/srccoop/savedata/`:
`autosave_map.txt`, `autosave.txt` and one file per player in `players/`.

## Ready-up

A second bundled plugin, `srccoop_readyup` ([source](plugin/srccoop_readyup.sp)), holds the
start of a session until your group is in:

- On the **first map after the server starts**, everyone who joins stays frozen in the
  intro. A message at the top of the screen shows how many players are ready.
- Each player types **`!ready`** in chat (`!unready` to undo). The map starts with
  SourceCoop's normal 3-2-1 countdown when everyone in game is ready **and nobody is still
  loading in**.
- **`!forcestart`** starts a yes/no vote to begin without waiting, for example when someone
  is AFK. Admins start immediately without a vote.
- After `READYUP_TIMEOUT` seconds (10 minutes by default, counted from when the first player
  is in), the map starts anyway.
- Map changes during the campaign aren't affected.
- When the server has been **empty for 10 minutes** (`READYUP_IDLE_RELOAD`), it reloads the
  current map. The next session then waits for ready-up again, and autosave gives everyone
  their gear back.

Set `READYUP=false` to turn it off.

## About the SourceMod version

SourceCoop requires **SourceMod 1.12 build 7163**. Newer builds have a detour-hooking
regression, and the SourceCoop release notes say *"DO NOT INSTALL NEWER VERSIONS"*.
AlliedModders has removed that build from its download mirror. The container first tries
the official URL, then falls back to the archive.org copy. Either way, it checks the file
against a pinned SHA-256 checksum before installing it.

If SourceCoop later supports newer builds, set `SOURCEMOD_URL=latest`.

## Build or test locally

```bash
docker compose up --build
```

(Uncomment `build: .` in `docker-compose.yml` first.) Game data goes to `./serverdata`.
