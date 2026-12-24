# Frameo (unframeo) for Home Assistant

Send photos to a Frameo digital photo frame from Home Assistant: camera
snapshots, files and pictures from URLs, from automations, scripts or the UI,
and pictures that allowed people email to a mailbox (beta).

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

- Home Assistant 2026.10 or later, on Home Assistant OS or Supervised (the app
  needs the Supervisor).
- An amd64 or aarch64 machine for the app.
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
5. Go to **Settings > Devices & services**. The app is shown as discovered
   (it must be running). Select **Add**. If it is not shown, add
   **Frameo (unframeo)** by hand and enter the app URL and the API token
   from the app's page.
6. Pair the frame. On the frame, open **Settings > Pair with friends** to show
   a code. Then open the app's page from the sidebar, enter the code and
   select **Pair**. Someone has to be at the frame, and codes expire after a
   short while.

### Which frame an action uses

Every action takes an optional `frame`, the frame's device. Left out,
`unframeo.send` uses the app's default frame: the one marked "(default)" on
the app's page, or the only frame when just one is paired. The actions that
take photo ids, list photos or delete sent photos need `frame` when more than
one frame is paired, because an id from one frame means nothing on another.

### App versions

The app and the integration are updated separately. Some features need a
recent enough app:

| Feature | Needs app |
|---|---|
| `unframeo.delete`, `replace` in `unframeo.send` | 0.2.0 |
| `unframeo.list_photos`, `hide`, `show`, `delete_sent`, the photo table, the photo count sensor | 0.3.0 |
| Retrying a `replace` delete after a lost answer (see below) | 0.3.0 |
| Photo count updating within a minute of changes in the photo table | 0.3.3 |

With an older app, the actions above fail with an error, and a repair issue
says when `replace` cannot delete.

## Entities

One device per paired frame, with:

| Entity | What it shows |
|---|---|
| `binary_sensor.<frame>_reachable` | Whether the frame answered the last check or send |
| `sensor.<frame>_last_sent` | When Home Assistant last sent it a photo; attribute `photo_id` is that photo's id |
| `sensor.<frame>_reached_over` | Diagnostic: `local` (directly) or `relay` (through Frameo's servers) |
| `binary_sensor.<frame>_may_manage_photos` | Diagnostic: whether the frame lets Home Assistant delete photos (see below) |
| `sensor.<frame>_photos` | How many photos the frame holds, from every sender (see below) |

"May manage photos" is unknown until the app has first learnt the answer.
After that it keeps its last answer, also across restarts, until a command
reaches the frame again.

"Photos" has the attributes `visible`, `hidden`, and a count per kind
(`photo`, `video`, `greeting`). It is unavailable without the frame's
permission to view photos.

### When entities update

The frame is checked when Home Assistant starts, then once an hour by default
(change this in the integration's options). Each check connects to the frame.
A send also updates "reachable" and "last sent".

The photo count is read:

- when Home Assistant starts, and every 6 hours
- when a frame is newly paired
- shortly after each send, delete, hide or show through Home Assistant's
  actions
- within about a minute of a delete, hide or show in the app's photo table
- at each frame check that reaches a frame it could not list before
- on `homeassistant.update_entity`

A check or count that failed because the app could not be reached (while it
restarts, say) is tried again within a minute of the app answering.

## Action: `unframeo.send`

Give exactly one of `file`, `url` or `camera_entity_id`.

| Field | Notes |
|---|---|
| `frame` | Optional frame device. Defaults to the app's default frame. |
| `file` | A path Home Assistant may read: it must be under `allowlist_external_dirs` (below). The file's modified time is sent as the capture date. |
| `url` | Downloaded by Home Assistant. `Last-Modified` is sent as the capture date. Credentials and query strings are left out of error messages. |
| `camera_entity_id` | A snapshot from the camera, dated now. |
| `caption` | Optional text shown with the photo. |
| `fit` | Show the whole photo instead of filling the screen. |
| `replace` | Optional slot name (1-64 of `A-Z a-z 0-9 _ . -`). After this photo arrives, the photo last sent with the same name to the same frame is deleted, so the frame keeps one photo per name. Needs permission to manage photos (see `unframeo.delete`). |

Photos are limited to 64 MiB. Only pictures can be sent, not videos: a file or
URL whose name or declared type is not a picture is refused, as is anything
that looks like text.

To send files, Home Assistant must be allowed to read their folder. In
`configuration.yaml`:

```yaml
homeassistant:
  allowlist_external_dirs:
    - /media/photos
```

### Response

The action returns `{id, frame}`: the frame's id for the photo, and the
frame's device id. With `replace` it also returns `replaced`: the id it
deleted, or `null` if nothing was deleted.

### How `replace` handles failures

A send never fails because of the delete:

- If the slot was empty, nothing is deleted.
- If the delete fails, it is retried on the next send to that slot (at most 20
  ids per slot are kept for retrying).
- If the frame does not allow deleting, or the app is too old, a repair issue
  says so and the old photo stays on the frame.

Home Assistant picks and stores the photo's id before sending it. If the frame
stores the photo but its answer is lost, the send fails, and that photo is
deleted with the slot's next send. With an app older than 0.3.0, such a photo
is never replaced: delete it on the frame.

### Examples

A regularly refreshed picture, keeping only the newest on the frame:

```yaml
action: unframeo.send
data:
  url: https://example.com/today.png
  replace: today
  fit: true
```

A doorbell snapshot with a caption:

```yaml
action: unframeo.send
data:
  camera_entity_id: camera.front_door
  caption: Someone at the door
```

### Sending new photos from a folder

[Folder Watcher](https://www.home-assistant.io/integrations/folder_watcher/)
can send photos as they arrive in a folder. Add the folder to
`allowlist_external_dirs`, set up Folder Watcher on it, and add this
automation:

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
| `frame` | The frame device. Optional with one paired frame, required with more. Use the `frame` that `unframeo.send` returned. |

The action returns `{requested}`, the number of ids sent. The frame
acknowledges an id it does not have as if it had deleted it, so this is not a
count of photos deleted. When a single id is reported missing, the response
also has `missing: [id]`, and the id is treated as already deleted.

A deleted photo leaves the frame's photo list at once. If it is on screen at
the time, it stays visible until the slideshow moves on.

### Permission to manage photos

Deleting needs the frame's permission to manage photos. Allow it on the frame
while pairing, or later: open the app's page, select **Allow deleting
photos**, and approve the request on the frame. A frame never reports a
refusal, so a request nobody approves ends after two minutes. While it waits,
sends and deletes wait too.

Permission to manage covers every photo on the frame, including those sent
from the Frameo phone app, so a wrong id can delete someone else's photo.

### Example

Send a snapshot, then delete it an hour later:

```yaml
automation:
  - alias: Show the doorbell snapshot for an hour
    triggers:
      - trigger: state
        entity_id: binary_sensor.doorbell
        to: "on"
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

## Action: `unframeo.list_photos`

Lists every photo on a frame, including those sent by other people. Needs the
frame's permission to view photos, which comes with the permission to manage
them. It only returns a response. `frame` is required when more than one
frame is paired:

```yaml
action: unframeo.list_photos
data:
  frame: 0123456789abcdef0123456789abcdef  # the frame's device id
response_variable: listed
```

In the action editor, pick the frame from the list instead of typing its id.

`listed.frame` is the frame's device id; `listed.photos` holds one entry per
photo: `id`, `kind`, `taken`, `received` (ISO 8601, `null` when the frame has
no date) and `visible`. Ids are strings: they can be larger than a JavaScript
number holds, so a template or dashboard would round them as numbers. Every
action that takes ids accepts them as strings.

## Actions: `unframeo.hide` and `unframeo.show`

Hide photos without deleting them, or show them again. Same fields as
`unframeo.delete` (`ids`, up to 100, and `frame`), and the same permission to
manage photos. They return `{requested}`.

## Action: `unframeo.delete_sent`

Deletes photos Home Assistant sent to a frame, never those from other
people. **Final**, like `unframeo.delete`. Home Assistant remembers the last
500 photos it sent to each frame; an id leaves that list once it is deleted
through the integration's actions (a delete from the app's photo table is
noticed at the next `delete_sent`, as already gone).

| Field | Notes |
|---|---|
| `frame` | Required when more than one frame is paired. |
| `older_than` | Only photos sent longer ago than this, for example `{"days": 2}` or `"48:00:00"`. |
| `slot` | Only photos sent with this `replace` name. |
| `source` | `automation` (default): photos sent by actions and automations. `email`: photos that came by email. `all`: both. By default, clearing out old snapshots never removes photos people emailed. |

The frame is listed first, so photos already deleted on the frame are not
asked for again. Needs the frame's permission to manage photos, which
includes viewing them. The action returns `{deleted, already_gone}`.

Clear out last week's snapshots every night:

```yaml
automation:
  - alias: Delete week-old photos from the frame
    triggers:
      - trigger: time
        at: "03:00:00"
    actions:
      - action: unframeo.delete_sent
        data:
          older_than:
            days: 7
```

## Pictures by email (beta)

People on an allowed list email pictures as attachments to a mailbox, and
the integration sends them to a frame. This is a beta: it has been tried with
real emails from Gmail senders only, not from other providers.

**Use a mailbox for nothing else.** New emails are found as unread ones, so
an email opened first in a mail app or webmail is skipped.

### Adding a mailbox

Go to **Settings > Devices & services > Frameo > Add mailbox**. Each mailbox
sends to one frame; add more mailboxes for more frames.

| Setting | Notes |
|---|---|
| IMAP server, port | TLS only (port 993 normally), certificate checked. |
| Username, password | An app password where the provider has them. Some providers may require their own sign-in instead, which is not supported yet. |
| Folder | Where to look for new emails (`INBOX`). |
| Frame | Where the pictures go. |
| Allowed senders | Only emails from these addresses are sent. |
| Frame's address | The address people send pictures to; an email must have it in To or Cc. Empty: the username, if that is an email address. Add each alias you use. |
| Caption from the subject | On: each picture is captioned with the subject, without `Re:`/`Fwd:`, at most 100 characters. |
| Move done emails to | Empty: done emails are only marked read. |
| Check interval | Minutes between checks (5). |
| Daily cap | The most pictures sent in 24 hours (50). Over it, the rest wait for the next day. |

### Who may send

The From address is easy to forge, so an allowed address is not enough. Mail
providers sign the emails they send (DKIM), and the integration checks that
signature itself, with the key the sender's domain publishes in DNS. The
signature must:

- be by exactly the domain in From
- cover the whole email, the From header, and the To or Cc header that has
  the frame's address

Emails with malformed or repeated headers are refused.

As a result, these are refused:

- emails sent by Bcc
- senders whose domain does not sign with DKIM, or signs as a parent domain
- emails changed on the way by a forwarder or mailing list
- emails so old that their signature has expired

At Gmail, dots before the @ make no difference and `googlemail.com` is the
same as `gmail.com`, so both match. What follows a `+` must match everywhere.

### What the check does not cover

- It proves which domain sent an email, not which person. It trusts that
  domain's provider to stop its users from posing as each other. If an
  allowed sender uses a work, school or small provider's address, use an
  alias that is hard to guess as the frame's address, such as
  `frames+k7q2x9@example.com`, and leave the plain address out.
- Someone who gets hold of an email that was sent to the frame can send it
  again, and can change whatever its signature leaves out. Gmail's signature
  covers the pictures, subject and recipients.

### What is sent

- Attachments whose contents are JPEG, PNG, GIF, WebP or HEIC pictures.
  Pictures inside the email's text, such as signature logos, are ignored.
  Pictures inside an attached email are not sent.
- At most 25 MB a picture and 20 pictures an email. An email over 40 MB is
  refused without being downloaded.

Whether the frame shows HEIC is not yet checked.

### What happens to each email

- Each picture is sent like `unframeo.send` and kept in the sent history with
  source `email`.
- When all its pictures are sent or refused, the email is marked read (and
  moved, if set). No picture is sent twice, also across restarts.
- If the frame or the app cannot take a picture, the email waits for the next
  check. After 24 hours of the frame being unreachable, it is given up.
- Refused emails (sender not allowed or not verified, not sent to the frame's
  address, malformed, too big) stay unread and are logged once.
- Nobody gets a reply.

### Mailbox entities

Each mailbox has a device with two entities:

| Entity | What it shows |
|---|---|
| `sensor.<mailbox>_last_email` | When the last email's pictures were sent; attributes `sent` and `refused` (counts) |
| `binary_sensor.<mailbox>_mailbox_reachable` | Diagnostic: whether the last check logged in |

A refused login raises a repair issue; fix it with **Reconfigure** on the
mailbox.

### Event: `unframeo_email`

Each email handled fires an `unframeo_email` event with:

- `mailbox`
- `frame`: the frame's device id
- `sender` and `subject`
- `sent`: the photo ids
- `refused`: a list of `{filename, reason}`

The reasons are `not_allowed`, `not_authenticated`, `not_addressed`,
`malformed`, `key_unavailable` (DNS did not answer for 24 hours),
`bad_sender`, `unreadable`, `too_big`, `too_many`, `not_a_picture`,
`send_failed` and `frame_unreachable`.

Home Assistant keeps events in its history, so the sender's address and the
subject are kept there too.

To be notified each time pictures arrive:

```yaml
automation:
  - alias: Tell me about emailed pictures
    triggers:
      - trigger: event
        event_type: unframeo_email
    actions:
      - action: notify.notify
        data:
          message: >
            {{ trigger.event.data.sent | count }} pictures from
            {{ trigger.event.data.sender }} sent to the frame
```

## Photo table

The app's page has a **Photos on the frame** section: **Load photos** lists
every photo on the frame with a preview, and each row can be hidden, shown or
deleted; several can be deleted at once. Previews are fetched from the frame
20 at a time as they scroll into view, and kept in the app's temporary storage
(at most 300 previews or 50 MB, not in backups). Each action connects to the
frame, and sends wait while it runs.

## If you reinstall the app

Reinstalling the app gives it a new identity and token, so the old
integration entry stops working. To keep the pairing, restore the app from a
backup instead of reinstalling.

After a reinstall, Home Assistant raises a repair issue ("The unframeo app was
reinstalled", or "refused the token" with an app older than 0.3.0, which
cannot say). Its fix removes the old entry. Then add the integration again
from the discovered app, pair the frame again, and remove the old client on
the frame.

## Privacy and security

- The app's API listens only on the machine itself and on the Supervisor's
  internal network, and needs a token. Its page in the sidebar is for
  administrators.
- Backups of the app contain the pairing identity: anyone with one can send
  photos to the frame. Encrypt your backups.
- Diagnostics contain counts only.
- A mailbox's password is kept in Home Assistant's configuration, like any
  integration's, and so in its backups. Use an app password for a mailbox
  used for nothing else, so it can be revoked on its own. Diagnostics leave
  out the server, username, password and addresses.
- The photo table shows previews of every photo on the frame, including those
  other people sent, to anyone who can open the app's page (administrators).
- `GET /api/instance` answers without a token, with only the app's instance
  id: a random value that grants nothing.
- With the app's **Network** option set to `auto` (the default), unframeo also
  contacts Frameo's relay while it looks for the frame locally. Set it to
  `local` to keep photos on your network.

## Licence

GPL-3.0, the same as unframeo. unframeo's NOTICE file passes on a request
from one of the libraries unframeo uses: that the library not be used
commercially.
