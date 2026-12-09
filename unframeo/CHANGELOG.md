# Changelog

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
