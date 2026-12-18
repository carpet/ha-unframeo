# Frameo (unframeo) for Home Assistant

Send photos to a Frameo digital photo frame from Home Assistant: camera
snapshots, files and pictures from URLs, from automations, scripts or the UI.

This repository holds two parts that work together:

- **The app** (`unframeo/`, formerly called an add-on) runs
  [unframeo](https://github.com/borje/unframeo), an independent client for
  Frameo's protocol. It holds the pairing with the frame.
- **The integration** (`custom_components/unframeo`) adds the `unframeo.send`
  action and a few sensors, and talks to the app over a local API.

unframeo and this project are not affiliated with or endorsed by Frameo.
Frameo's protocol was worked out independently, so a Frameo update can break
it.

## Requirements

- Home Assistant OS or Supervised (the app needs the Supervisor), 2026.10 or
  later.
- amd64 or aarch64.
- A Frameo frame, and someone at it to approve pairing.

## Install

1. Add the app repository:

   [![Open your Home Assistant instance and add this app repository.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fcarpet%2Fha-unframeo)

   Or by hand: **Settings > Apps > App store**, the menu, **Repositories**,
   then `https://github.com/carpet/ha-unframeo`.
2. Install **Frameo (unframeo)** and start it.
3. Open the integration in the Marketplace:

   [![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=carpet&repository=ha-unframeo&category=integration)

   Or by hand: add this repository to the Marketplace as a custom repository
   of type **Integration**.
4. Install **Frameo (unframeo)** from the Marketplace and restart Home
   Assistant.
5. Home Assistant offers the integration under **Settings > Devices &
   services**. Select **Add**.
6. Open the app's page from the sidebar and pair the frame with the code it
   shows under "Pair with friends".

## Entities

One device per paired frame, with:

| Entity | What it shows |
|---|---|
| `binary_sensor.<frame>_reachable` | Whether the frame answered the last check or send |
| `sensor.<frame>_last_sent` | When Home Assistant last sent it a photo; attribute `photo_id` is that photo's id |
| `sensor.<frame>_reached_over` | Diagnostic: `local` (directly) or `relay` (through Frameo's servers) |
| `binary_sensor.<frame>_may_manage_photos` | Diagnostic: whether the frame lets Home Assistant delete photos; unknown until the app has learnt it |

The frame is checked when Home Assistant starts, then once an hour by default
(integration options). Each check connects to the frame. A send also updates
"reachable" and "last sent".

## Action: `unframeo.send`

Give exactly one of `file`, `url` or `camera_entity_id`.

| Field | Notes |
|---|---|
| `frame` | Optional frame device. Defaults to the app's default frame. |
| `file` | A path Home Assistant may read: it must be under `allowlist_external_dirs`. The file's modified time is sent as the capture date. |
| `url` | Downloaded by Home Assistant. `Last-Modified` is sent as the capture date. Credentials and query strings are left out of error messages. |
| `camera_entity_id` | A snapshot from the camera, dated now. |
| `caption` | Optional text shown with the photo. |
| `fit` | Show the whole photo instead of filling the screen. |
| `replace` | Optional slot name (1-64 of `A-Z a-z 0-9 _ . -`). After this photo arrives, the photo last sent with the same name to the same frame is deleted, so the frame keeps one photo per name. Needs permission to manage photos (below). |

Photos are limited to 64 MiB. Only pictures can be sent, not videos: a file or
URL whose name or declared type is not a picture is refused, as is anything
that looks like text. The action returns `{id, frame}`: the frame's id for the
photo, and the frame's device id. With `replace` it also returns `replaced`,
the id it deleted, or `null` when the slot was empty, the delete has to be
retried, or the frame cannot delete yet (no permission to manage photos, or an
app older than 0.2.0; a repair issue says which).

With `replace`, a send never fails because of the delete. A delete that fails
is retried on the next send (at most 20 ids per slot are kept for retrying).
If the frame does not allow deleting, or the app is older than 0.2.0, a
repair issue says so and the old photo stays on the frame. If the frame
stores a photo but its answer is lost, the send fails without an id, so that
photo is never replaced: delete it on the frame.

A regularly refreshed picture, keeping only the newest on the frame:

```yaml
action: unframeo.send
data:
  url: https://example.com/today.png
  replace: today
  fit: true
```

```yaml
action: unframeo.send
data:
  camera_entity_id: camera.front_door
  caption: Someone at the door
```

### Sending new photos from a folder

[Folder Watcher](https://www.home-assistant.io/integrations/folder_watcher/)
can send photos as they arrive in a folder. Add the folder to
`allowlist_external_dirs`, set up Folder Watcher on it, and add:

```yaml
automation:
  - alias: Send new photos to the frame
    triggers:
      - trigger: event
        event_type: folder_watcher
        event_data:
          event_type: closed
    conditions:
      - condition: template
        value_template: "{{ trigger.event.data.file.lower().endswith(('.jpg', '.jpeg', '.png')) }}"
    actions:
      - action: unframeo.send
        data:
          file: "{{ trigger.event.data.path }}"
```

This misses files added while Home Assistant is not running.

## Action: `unframeo.delete`

Deletes photos from a frame. **Deletion is final**: the frame keeps no copy.

| Field | Notes |
|---|---|
| `ids` | A photo id, or a list of up to 100, as returned by `unframeo.send`. |
| `frame` | The frame device. Optional with one paired frame, required with more. Use the `frame` that `unframeo.send` returned: an id from one frame means nothing on another. |

The action returns `{requested}`, the number of ids sent. The frame
acknowledges an id it does not have as if it had deleted it, so this is not a
count of photos deleted. When a single id is reported missing, the response
also has `missing: [id]`, and the id is treated as already deleted.

A deleted photo leaves the frame's photo list at once. If it is on screen at
the time, it stays visible until the slideshow moves on.

Deleting needs the frame's permission to manage photos. Allow it on the frame
while pairing, or later: open the app's page, select **Allow deleting
photos**, and approve the request on the frame. A frame never reports a
refusal, so a request nobody approves ends after two minutes. While it waits,
sends and deletes wait too.

Permission to manage covers every photo on the frame, including those sent
from the Frameo phone app, so a wrong id can delete someone else's photo.

Send a snapshot, then delete it an hour later:

```yaml
actions:
  - action: unframeo.send
    data:
      camera_entity_id: camera.front_door
    response_variable: sent
  - delay: "01:00:00"
  - action: unframeo.delete
    data:
      ids: "{{ sent.id }}"
      frame: "{{ sent.frame }}"
```

The delay does not survive a Home Assistant restart. The `photo_id` attribute
of "last sent" also holds the last id, but any later send overwrites it, so
the response variable is safer.

## Privacy and security

- The app's API listens only on the machine itself and on the Supervisor's
  internal network, and needs a token. Its page in the sidebar is for
  administrators.
- Backups of the app contain the pairing identity: anyone with one can send
  photos to the frame. Encrypt your backups.
- Diagnostics contain counts only.
- In `auto` network mode, unframeo also contacts Frameo's relay while it
  looks for the frame locally. Use `local` to keep photos on your network.

## Licence

GPL-3.0, the same as unframeo. unframeo's NOTICE passes on a request from a
library it uses that it not be used commercially.
