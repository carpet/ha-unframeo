# Changelog

## 0.4.0b5 (beta)

- Fixed: the integration could fail to load after installing 0.4.0b3 or
  0.4.0b4, because they no longer asked Home Assistant to install `dkimpy`,
  which checks who signed each email.
- The app itself is unchanged.

## 0.4.0b4 (beta)

- Clearer README: pairing and manual setup in the install steps, how the
  default frame is chosen, which app version each feature needs, and the
  pictures-by-email section split into shorter parts.
- The app and the integration are otherwise unchanged.

## 0.3.5

- Clearer README: pairing and manual setup in the install steps, how the
  default frame is chosen, and which app version each feature needs.
- The app and the integration are otherwise unchanged.

## 0.4.0b3 (beta)

- Includes 0.3.4: actions that name a frame no longer log Home Assistant
  2026.12's warning about `DeviceEntry.config_entries`.

## 0.4.0b2 (beta)

- Security: pictures by email now need a DKIM signature by the sender's
  domain, checked by the integration itself, on an email addressed to the
  frame. Before, someone with a signed email from an allowed sender could
  change its pictures, and some mailbox providers' verdicts could be forged.
- New mailbox setting "Frame's address". Existing mailboxes use their
  username; if that is not an email address, a repair issue asks for one and
  nothing is sent until then. Pictures sent by Bcc are now refused.
- The settings "Trusted server name" and "Trust the mailbox's own filtering"
  are gone.
- Emails with malformed or repeated headers are refused.
- The app itself is unchanged.

## 0.4.0b1 (beta)

- Includes 0.3.3: the photo count sensor updates within about a minute of
  deleting, hiding or showing photos in the app's photo table. Needs app
  0.3.3 or later.

## 0.4.0b0 (beta)

- Pictures by email: add a mailbox to the integration, and pictures emailed
  as attachments from allowed, verified senders go to a frame. See the
  README. Beta: tested against a pretend mail server only.
- `unframeo.delete_sent` has a `source` field. By default it deletes only
  photos sent by actions and automations, never those that came by email.

## 0.3.4

- Actions that name a frame no longer log Home Assistant 2026.12's warning
  about `DeviceEntry.config_entries`, which stops working in 2027.10.
- The app itself is unchanged.

## 0.3.3

- The photo count sensor now updates within about a minute of deleting,
  hiding or showing photos in the app's photo table. Before, it could stay
  wrong for up to 6 hours. Both the app and the integration need 0.3.3.

## 0.3.2

- The "may manage photos" sensor keeps its last answer, also across restarts,
  instead of going unknown while the app or Home Assistant restarts or the
  frame is off.
- It also updates straight after a frame check, not up to a minute later.
- The app itself is unchanged.

## 0.3.1

- The photo count is read again at the next frame check that reaches a frame
  it could not list (one that was off, or that has since given permission to
  view photos), not only every 6 hours.
- A frame check or photo count that failed because the app could not be
  reached is tried again as soon as the app answers.
- The device lookup in action responses no longer uses a call Home Assistant
  deprecated (it stops working in 2027.8.0).
- The app itself is unchanged.

## 0.3.0

- List, hide and show photos: the `unframeo.list_photos` (response only),
  `unframeo.hide` and `unframeo.show` actions, and a photo count sensor per
  frame. Ids in responses are strings, so large ids are not rounded.
- `unframeo.delete_sent` deletes photos Home Assistant sent (the last 500 per
  frame are remembered), optionally only those older than a duration or from
  one `replace` slot. It skips photos already gone from the frame.
- `replace` sends file the photo under an id chosen and stored first, so a
  photo whose answer was lost is deleted with the slot's next send.
- The app's page has a photo table with previews, and hide, show and delete
  per photo.
- A repair issue, with a fix that removes the entry, when the app was
  reinstalled or refuses the token.
- unframeo built from commit 4c5815e; the app reads its JSON output for
  `info`, `send` and `list`.

## 0.2.1

- `unframeo.send` refuses a `replace` slot name that ends in a newline. Before,
  `picture` followed by a newline (as a YAML `>` block gives) was accepted as a
  different slot from `picture`, so the photo in `picture` was never replaced.
- README: `unframeo.delete` can also return `missing`; `replaced` is also
  `null` when the frame has no permission to manage photos or the app is older
  than 0.2.0; a deleted photo that is on screen stays visible until the
  slideshow moves on.
- No change to the app itself: its version follows the integration's.

## 0.2.0

- Delete photos: the `unframeo.delete` action, and an **Allow deleting photos**
  request on the app's page for frames paired without that permission.
- `unframeo.send` takes `replace`, a slot name: the photo last sent under the
  same name is deleted once the new one arrives. Failed deletes are retried on
  later sends; a repair issue appears if the frame does not allow deleting.
- `unframeo.send` also returns the frame's device id, and "last sent" gains a
  `photo_id` attribute.
- New diagnostic sensor "May manage photos".
- Photo ids from the Frameo phone app (negative numbers) are accepted.

## 0.1.1

- Pairing under a name another frame already has is refused, instead of
  replacing that frame.
- A pairing that succeeds is no longer reported as failed when setting the
  sender name afterwards fails. The `client_name` option can no longer be empty.
- Malformed uploads and out-of-range capture dates are answered with 400, not
  500.
- Frame names containing " to " are read correctly after a send.
- Integration: a blank `file` is refused cleanly, files and URLs that are not
  pictures are refused, URLs are shown without credentials or query strings,
  the first frame check no longer holds up Home Assistant's start, and a
  manual setup pointed at the wrong service shows an error.

## 0.1.0

- First release: pair one Frameo frame and send photos from Home Assistant.
- unframeo built from commit 7f2a600.
