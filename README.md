# Outpost

Outpost gives Moonraker front-ends live control of hardware Moonraker does not
reach itself. It runs beside Moonraker on the printer's host and registers as a
Moonraker agent, so front-ends call it through the connection and login they
already have. It needs no web server, open port, or credentials of its own.

The first feature is USB camera controls: brightness, exposure, focus, white
balance and every other control the camera reports, adjusted while the stream
keeps running. Outpost does not stream video; keep whichever streamer you use.

## Install

On the printer's host, as the user that runs Moonraker:

```sh
sudo apt install v4l-utils
git clone https://github.com/MountainVue/Outpost.git ~/outpost
~/outpost/scripts/install.sh
```

The script installs a systemd service that runs Outpost from the clone with
access to video devices, and prints an `[update_manager outpost]` section for
`moonraker.conf`. Outpost has no Python dependencies beyond the standard
library.

## Using it from a front-end

See [`docs/protocol.md`](docs/protocol.md) for every method, event and error.

## Development

```sh
python -m unittest discover -s tests -t .
```

The tests run on any OS; the camera tests use a simulated camera built from a
real camera's `v4l2-ctl --list-ctrls-menus` output.

## License

[GNU GPLv3](LICENSE).
