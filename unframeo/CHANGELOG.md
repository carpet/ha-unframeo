# Changelog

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
