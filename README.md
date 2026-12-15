<p align="center">
  <img src=".github/logo.svg" width="64" height="64" alt="refrain">
</p>

<h1 align="center">refrain</h1>
<p align="center">
  <b>Time-synced Wayland layer-shell lyrics HUD and CLI over MPRIS.</b>
</p>

---

`refrain` renders a click-through, glassmorphic synced-lyrics card on your Wayland wallpaper layer (`GtkLayerShell`) and includes a CLI lookup mode. It listens directly to D-Bus MPRIS (`org.mpris.MediaPlayer2`) signals with zero polling, and optionally reads `$XDG_RUNTIME_DIR/media/events.sock` when available.

> **Note:** Queries `lrclib.net` (and `music.163.com` unless `--no-netease` is passed) with track metadata. Caches `.lrc` and negative hits in `$XDG_CACHE_HOME/refrain/`.

## Install

System dependencies (Arch Linux example):

```sh
sudo pacman -S python-gobject python-cairo gtk-layer-shell
```

Install `refrain`:

```sh
pip install .
```

## Usage

```sh
# Run the Wayland layer-shell lyrics HUD
refrain
refrain --position top-right --no-netease

# CLI lookup
refrain "Daft Punk" "Digital Love"
refrain --current --json
refrain --current --raw
```

Run `refrain --help` for all options (`--offset`, `--margin-x`, `--margin-y`, `--font`, `--time`).

## Test

```sh
pytest
ruff check .
```

## License

[MIT](LICENSE)
