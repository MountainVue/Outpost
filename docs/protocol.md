# Outpost protocol, version 1

Outpost registers with Moonraker as the agent `outpost`. A front-end calls its
methods through Moonraker and never connects to Outpost directly:

```json
{"jsonrpc": "2.0", "method": "server.extensions.request",
 "params": {"agent": "outpost", "method": "camera.get_controls",
            "arguments": {"device": "by-id:usb-…-video-index0"}},
 "id": 1}
```

Availability is Moonraker's to report: `server.extensions.list` lists
`outpost` while it is connected, and `notify_agent_event` carries
`{"agent": "outpost", "event": "connected" | "disconnected"}`. When Outpost is
absent, camera streams keep working; only hardware controls are unavailable.

Gate features on `protocol` from `outpost.info`, not on the package version.
A method or event that changes shape bumps the protocol version.

## Errors

Outpost answers a failed call with a JSON-RPC error whose `data.reason` is a
stable string. Over Moonraker's websocket, Moonraker wraps that error as the
`data` of its own error, code 424 and message "Agent outpost RPC error", so a
front-end finds it at `error.data.data.reason`. Moonraker's HTTP endpoint
`POST /server/extensions/request` drops the wrapped error and returns only the
424, so call Outpost over the websocket. `message` is diagnostic English and is
not meant for display.

| `reason` | Meaning |
| --- | --- |
| `invalid_params` | Arguments missing or of the wrong type |
| `method_not_found` | No such method in this Outpost |
| `device_missing` | No connected camera has that identity, or it was unplugged mid-call |
| `unknown_control` | The camera does not report that control |
| `inactive` | The control is inactive, usually because its auto mode is on |
| `read_only`, `disabled`, `busy` | The driver's flags forbid a write now |
| `unsupported_type` | Outpost does not write this control type (int64, string, button, compound, bitmask) |
| `incomplete_metadata`, `unparsed` | The driver's description could not be read safely; writes are refused rather than guessed |
| `invalid_value` | Outside the range, off the step, not 0/1, or not an enumerated menu value |
| `driver_rejected` | The driver refused a value that passed validation |
| `permission_denied` | Outpost's account cannot open the device |
| `tool_missing` | `v4l2-ctl` is not installed |
| `timeout` | The camera did not answer within the deadline; the write's outcome is unknown, so read again before retrying |
| `tool_failed`, `malformed_output`, `internal` | Anything else; details stay in Outpost's log |

Outpost never retries a write, and nor should a front-end automatically:
after `timeout` or a lost connection, read the controls and let the user
decide.

## `outpost.info`

No arguments. Returns `name`, `version`, `protocol`, `instance` (random per
start), `started_at`, `features` (for example `["camera"]`) and `methods`.

## `camera.list_devices`

No arguments. Returns `{"devices": [Device], "observed_at": <unix time>}`.

| Device field | Meaning |
| --- | --- |
| `id` | Opaque identity to pass back. Never parse it. |
| `identity` | `by-id` (follows the camera to any port), `by-path` (tied to the USB port), or `node` (only until the next replug) |
| `node` | Current `/dev/videoN`, informational only |
| `name`, `driver`, `bus_info` | As the driver reports them |
| `by_id`, `by_path` | udev link names, or null |
| `usb` | `{vendor, product, serial}` or null |
| `shared_serial` | Another connected camera has the same vendor, product and serial, so this one is identified by port |

Only video-capture nodes are listed; metadata nodes and Raspberry Pi
pipeline stages (ISP, codecs) are not cameras.

Outpost does not know which Moonraker webcam shows which device. A stream URL
proves nothing about the hardware behind it, so the front-end stores that
association explicitly.

## `camera.get_controls`

Arguments `{"device": id}`. Returns a Controls payload:

```json
{"device": "by-id:…", "revision": 42, "observed_at": 1764770000.0,
 "controls": [Control], "diagnostics": []}
```

`revision` increases with every read within one Outpost `instance`; discard
a payload whose revision is lower than one already shown for that device.

| Control field | Meaning |
| --- | --- |
| `id` | Numeric V4L2 control ID |
| `name` | Driver/tool name, for example `exposure_time_absolute` |
| `type` | `int`, `bool`, `menu`, `intmenu`, or any other type the driver reports |
| `section` | The driver's class heading, for example `Camera Controls` |
| `minimum`, `maximum`, `step`, `default` | Device units; null when not reported. Integers beyond ±2^53−1 are decimal strings. |
| `value` | Current device value; a raw string for types Outpost does not parse |
| `menu` | `[{value, label}]` for menu types, exactly the enumerated entries (menus may have gaps), else null |
| `flags` | Every flag the driver reported, unknown ones included |
| `editable` | Whether `camera.set_control` would accept a write now |
| `blocked` | The `reason` a write would be refused with, or null |
| `problems` | Parse problems, if any |

Labels are driver text: render them as plain text.

## `camera.set_control`

Arguments `{"device": id, "control": name, "value": integer}`. Values are raw
device units; `exposure_time_absolute` counts 100 µs steps.

Outpost serialises writes per camera, re-reads the controls, validates
against that fresh read, confirms the camera's identity again, writes, and
reads everything back. It returns the Controls payload plus `control`,
`requested`, `observed`, and `clamped` (the driver kept a different value than
was requested). Changing an auto mode changes other controls' `editable`
state in the same reply.

Front-ends should coalesce slider drags to one call per 100–200 ms and always
send the final value.

## Events

Delivered as `notify_agent_event` with `agent: "outpost"`:

| `event` | `data` |
| --- | --- |
| `camera.controls_changed` | A Controls payload, after any write through Outpost |
| `camera.devices_changed` | `{"devices": [Device], "observed_at"}`, after a camera is plugged, unplugged, or renumbered |

Changes made outside Outpost (another tool, a streamer) raise no event; poll
`camera.get_controls` while controls are on screen.
