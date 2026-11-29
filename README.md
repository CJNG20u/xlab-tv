<h1 align="center">xStreamLab</h1>

<p align="center">
  <img src="packaging/io.github.cjng20u.xstreamlab.svg" width="128" alt="xStreamLab logo">
</p>

<p align="center"><b>Live TV, movies, and recordings from your couch.</b></p>

<p align="center"><a href="#why-xstream">Why xStream?</a> · <a href="#features">Features</a> · <a href="#install">Install</a> · <a href="#upgrade">Upgrade</a> · <a href="#uninstall">Uninstall</a></p>

xStreamLab is a native IPTV player for Fedora desktops and Linux home theater PCs. Add your own IPTV playlist or provider account, then browse live TV, movies, and series with a remote or keyboard. The app uses GTK 4, libadwaita, and mpv. Bring your own streams and program guide data.

<img width="1906" height="1070" alt="image" src="https://github.com/user-attachments/assets/dbd38dbb-90da-44c4-b772-60b14a200605" />


## Why xStream?

- **Built for the couch.** Browse channels, check what's on, and switch streams with a D-pad. Use a keyboard, a USB or Bluetooth remote, or HDMI-CEC on compatible hardware.
- **One place to watch.** Move between live TV, catch-up, movies, series, and your recordings without leaving the player.
- **Your playlists and settings stay with your setup.** Organize channels from multiple sources, keep separate viewing profiles, and back up your local library and settings.

## Features

- **Playlists and guides** — Import M3U/M3U8 playlists, Xtream Codes accounts, and Stalker/Ministra portals. Add XMLTV guide sources and set a guide time offset per playlist.
- **Live TV** — Browse the program guide with picture-in-picture, search for channels and shows, and organize favorites and custom groups. Multiview shows up to four live channels at once.
- **Timeshift, catch-up, and recordings** — Pause and rewind live TV with timeshift enabled, watch past programs when your provider supports catch-up, and record live or scheduled shows with FFmpeg.
- **Movies and series** — Browse categories and episodes, save titles to My List, and resume playback from Continue Watching.
- **Profiles and controls** — Set parental PIN locks, customize remote buttons, and back up or restore your app data.

## Install

On the Fedora PC or HTPC connected to your TV, install the latest release:

```bash
sudo dnf install -y 'https://github.com/CJNG20u/xlab-tv/releases/latest/download/xstreamlab.noarch.rpm'
```

Open **xStreamLab** from your application launcher or run `xstreamlab`. Open **Playlist Manager** from the app menu, select your playlist type, and choose **Add & Import**.

## Upgrade

Run the same command again — it always fetches the newest release:

```bash
sudo dnf install -y 'https://github.com/CJNG20u/xlab-tv/releases/latest/download/xstreamlab.noarch.rpm'
```

Installed copies of the older `xlab-tv` RPM are replaced during the upgrade, and existing app data is migrated when xStreamLab first opens.

## Releasing (maintainers)

Bump `Version:` in `xstreamlab.spec` (and `pyproject.toml`), push, then tag:

```bash
git tag v0.3.5 && git push origin v0.3.5
```

GitHub Actions builds the RPM in a Fedora container and publishes the release. Tests run on every push.

## Uninstall

```bash
sudo dnf remove -y xstreamlab
```

Your playlists and settings remain under `${XDG_DATA_HOME:-$HOME/.local/share}/xstreamlab/`. Recordings stay in the folder configured in Settings. By default, that is `~/Videos/xStreamLab/` when `~/Videos` exists, or `~/xStreamLab/` otherwise.

## License

[MIT](LICENSE)
