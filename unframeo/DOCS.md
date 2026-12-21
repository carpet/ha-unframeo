# Frameo (unframeo)

Sends photos to a Frameo digital photo frame from Home Assistant. It runs
[unframeo](https://github.com/borje/unframeo), an independent client for
Frameo's protocol, which is not affiliated with or endorsed by Frameo.

The companion integration, "Frameo (unframeo)", adds the `unframeo.send`
action and a few sensors. Home Assistant offers it once this app has started.

## Pairing

1. Open this app's page from the sidebar.
2. On the frame, open Settings, then "Pair with friends", to show a code.
3. Enter the code and select **Pair**. Someone has to be at the frame, and
   codes expire after a short while.

The frame shows photos as coming from the **Sender name** option ("Home
Assistant" by default). The option is applied again each time the app starts.

## Sending from automations

```yaml
action: unframeo.send
data:
  camera_entity_id: camera.front_door
  caption: Someone at the door
```

`file` (a path Home Assistant may read, see `allowlist_external_dirs`) and
`url` work the same way. See the integration's README for details.

## Deleting photos

`unframeo.delete`, and the `replace` option of `unframeo.send`, need the
frame's permission to manage photos. Allow it on the frame while pairing, or
on this app's page: select **Allow deleting photos** under "Photo management"
and approve the request on the frame. The frame does not report a refusal, so
a request nobody approves ends after two minutes; **Cancel** ends it sooner.
While a request waits, sends and deletes wait for it (up to about two and a
half minutes). Deleting is final.

## Photos on the frame

**Load photos** lists every photo on the frame, including those other people
sent, with a preview. Each row can be hidden, shown or deleted, and several
can be deleted at once. Listing needs the frame's permission to view photos;
hiding, showing and deleting need the permission to manage them (see above).
Previews are fetched 20 at a time as they come into view and kept in the app's
temporary storage, at most 300 previews or 50 MB, not in backups. Each action
connects to the frame, and sends wait while it runs.

## Options

- **Network:** `auto` looks for the frame on the local network and uses
  Frameo's relay when it is not found there. `local` never uses the relay, but
  then the frame must be on the same network and reachable over mDNS. `relay`
  always uses the relay.
- **Local search time:** how long to look on the local network first.

The integration's "Reached over" sensor shows whether photos go directly or
through the relay.

## Backups

The app's data holds the identity the frame is paired to. Anyone with a
backup that includes this app can send photos to the frame as this client, so
**encrypt your backups**. To revoke access, forget the frame on this app's page
and remove the client on the frame itself.

## Uninstalling

Uninstalling deletes the identity, the API token and the instance id. To keep
the pairing, restore the app from a backup instead of reinstalling. After a
fresh install: delete the old integration entry (a repair issue offers to),
pair again, and remove the old client on the frame.

## Licence

This app and unframeo are licensed under the GPL-3.0. unframeo's NOTICE passes
on a request from a library it uses that it not be used commercially.
