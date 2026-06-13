# Channel Failover Merger

A [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) plugin that
consolidates duplicate channels created when you load multiple **mirror
playlists** (e.g. `PlaylistA`, `PlaylistB`, `PlaylistC` — same channel
lineup, different stream URLs).

After running this plugin, each logical channel exists **once**, carrying
multiple streams attached in a configurable priority order. Dispatcharr's
built-in stream-failover logic then automatically falls back to the next
stream if the current one goes down.

---

## What it does

1. Scans all `Channel` records and groups them by **exact `name` + exact
   `channel_group`**.
2. **(If "Playlists to Process" is set)** Filters out any channel that has
   even one stream from a playlist not in that list — so unrelated
   providers (e.g. an `UnrelatedPlaylist` channel that happens to share a name and
   group with a mirror channel) are never touched.
3. For any remaining group with 2+ channels (i.e. duplicates across your
   mirror playlists), picks one **primary** channel to keep:
   - The channel whose stream comes from your configured "Primary Playlist
     Name" (e.g. `PlaylistA`), if found.
   - Otherwise, the oldest channel (lowest ID) in the group.
4. Moves all streams from the other ("backup") channels onto the primary
   channel's stream list (a many-to-many relation), ordered according to
   your configured priority list.
5. Optionally fills in a missing logo or EPG mapping on the primary from one
   of the backups.
6. Optionally renumbers the merged channel to match the primary playlist's
   original lineup position.
7. Deletes the now-redundant backup channel records.

All of this runs inside a single atomic database transaction — if anything
fails, nothing is changed.

---

## Installation

1. Download or clone this repository.
2. Copy the folder (containing `plugin.json` and `plugin.py`) into your
   Dispatcharr plugins directory:
   - Docker: mount path is typically `data/plugins/`, i.e.
     `data/plugins/channel_failover_merger/`
   - Bare metal: `/app/data/plugins/channel_failover_merger/` (or wherever
     your `DATA_DIR` is configured)
3. Restart Dispatcharr (or wait for plugin auto-discovery — check logs for
   "Discovered N plugin(s)").
4. In the Dispatcharr UI, go to **Plugins**, find "Channel Failover Merger",
   and toggle it **enabled**. Accept the one-time trust warning (plugins run
   server-side code with full app permissions).

---

## Configuration

All settings are optional except where noted, and are configured from the
plugin's settings panel in the Dispatcharr UI.

| Setting | Type | Default | Description |
|---|---|---|---|
| **🛡️ Playlists to Process** | text (comma-separated) | *(empty)* | Restricts merging to channels whose streams come exclusively from these playlists. Highly recommended. |
| **👤 Limit to Channel Profiles** | text (comma-separated) | *(empty)* | Limits processing to specific channel profiles (case-insensitive). If blank, all profiles are eligible. |
| **👑 Primary Playlist Preference Order** | text | *(empty)* | Ordered priority list of playlists (e.g. `PlaylistA, PlaylistB`) to select the primary channel from. If empty, the main playlist is auto-detected. |
| **📶 Stream Failover Priority** | text (comma-separated) | *(empty)* | Order fallback streams are attached. Primary playlist streams always sort first. |
| **🚫 Exclude Channel Groups** | text (comma-separated) | *(empty)* | Skip these channel groups entirely (case-insensitive), e.g. `VOD, Movies`. |
| **🔍 Exclude Channel Names (Regex)** | regex | *(empty)* | Skip channels matching this case-insensitive pattern, e.g. `^(VOD|PPV)`. |
| **🔠 Normalize Names for Matching** | boolean | `true` | Case-insensitive matching and space collapse (matches 'ESPN HD' with 'espn hd'). |
| **🏷️ Strip Quality Tags for Matching** | boolean | `false` | Strips tags like HD, FHD, 4K, etc. (e.g. merges 'ESPN HD' and 'ESPN FHD' into 'ESPN'). |
| **🔄 Skip Already-Attached Streams** | boolean | `true` | Prevents duplicate streams from being attached to the primary channel. |
| **🖼️ Auto-Fill Missing Logos** | boolean | `true` | Copies a missing channel logo from a backup channel before deleting it. |
| **📅 Auto-Fill Missing EPG Mappings** | boolean | `true` | Copies a missing EPG mapping from a backup channel before deleting it. |
| **👥 Minimum Duplicate Group Size** | number | `2` | Minimum number of duplicates required to merge a channel group. |
| **🔢 Channel Numbering Strategy** | select | `Use primary stream's tvg-chno` | Method used to restore lineup numbering. |
| **⚠️ Renumbering Collision Strategy** | select | `Skip` | How to resolve number conflicts (Skip, Swap, or Overwrite). |

---

## Restoring original lineup order

When channels are bulk-created from streams across multiple mirror playlists, they are usually assigned random/sequential numbers. **Channel Number Source** offers several ways to restore your original lineup order:

- **Use the primary playlist's provider number** — after merging, the surviving channel is renumbered to match the `tvg-chno` value from the primary playlist's stream. Gaps/collisions are resolved using the configured collision strategy.
- **Renumber groups sequentially** *(Recommended for perfect order)* — preserves the primary playlist lineup order within each group. The plugin sorts all surviving channels within a group by their position in the primary playlist (using M3U sequence/ID or `tvg-chno`) and assigns them clean consecutive numbers starting from the group's lowest existing number. This eliminates all gaps and collisions inside groups!
- **Renumber all channels sequentially** — preserves the primary playlist order globally, assigning clean consecutive numbers starting from the globally lowest existing channel number.
- **Keep the primary channel's existing number** / **Don't change channel numbers** — numbering is untouched.

---

## Protecting unrelated playlists

If you have other, unrelated playlists loaded - for example an `UnrelatedPlaylist`
custom playlist, or a `MoviesVOD` catalog - the plugin needs to know
not to touch them, **especially** if a channel in one of those playlists
happens to share an exact name and group with a channel in your mirror set
(e.g. both have a "CNN" in group "News").

Set **Playlists to Process** to the exact M3U/Xtream account names that make
up your mirror set, e.g.:

```
PlaylistA, PlaylistB, PlaylistC
```

With this set:

- Only channels whose streams come **exclusively** from these three
  playlists are eligible for merging.
- Any channel that has even a single stream from `UnrelatedPlaylist`, `MoviesVOD`, or any other playlist not in this list is **skipped entirely** -
  it is never merged into, never used as a primary, never deleted, and
  never renumbered - regardless of whether its name/group matches something
  in your mirror set.

If you leave this field blank, the plugin falls back to considering all
playlists, which is fine if your other playlists use distinctly-named groups
that won't collide - but setting this explicitly is the safest option and is
recommended for any setup with more than one provider.

---

## Usage

### 1. Preview Merge (Dry Run)

Click **Preview Merge** to see exactly what *would* happen — how many
groups would be consolidated, how many streams would move, how many
channels would be deleted — **without making any changes**. The result is
fully rolled back.

Review the summary and per-group details before proceeding.

### 2. Merge Duplicate Channels

Click **Merge Duplicate Channels** to apply the changes. This is permanent (streams are reassigned and backup channels are deleted). Run **Preview** first if you're unsure.

### 3. Coverage & Health Report

Click **Run Coverage Report** to run a read-only analysis of your channels. It reports:
- How many channels are fully covered by all of your processed mirror playlists.
- Which channels are missing streams from one or more mirror playlists (so you can find missing channels in individual playlists).
- Which channels contain stale streams (no longer present in their source playlists).

This makes absolutely no changes and is safe to run anytime.

### Typical first-run workflow

1. Load your mirror playlists (e.g. `PlaylistA`, `PlaylistB`,
   `PlaylistC`) into Dispatcharr and let them sync.
2. Bulk-create Channels from the Streams of all mirror playlists, so each
   logical channel exists once per playlist (this is the duplicated state
   the plugin expects).
3. Configure the plugin:
   - Playlists to Process: `PlaylistA, PlaylistB, PlaylistC`
   - Primary Playlist Name: `PlaylistA`
   - Stream Priority Order: `PlaylistA, PlaylistB, PlaylistC`
4. Run **Preview Merge**, check the numbers look sane.
5. Run **Merge Duplicate Channels**.

### Ongoing maintenance

If you later add a 4th mirror playlist, or refresh and get new duplicate
channels created, you can safely re-run **Merge Duplicate Channels** at any
time — with "Skip streams already attached to the primary" enabled
(default), it will only add genuinely new streams and won't error on
already-merged channels.

---

## Safety notes

- **Back up your database** before the first run on a production instance.
- This plugin **permanently deletes** backup `Channel` records (after
  transferring their streams). It does not delete `Stream` records
  themselves — those remain owned by their M3U account and will simply be
  attached to the primary channel instead of their own channel.
- Channel Profile membership (e.g. a profile named "MyProfile") is **not**
  modified by this plugin. Assign merged channels to profiles separately,
  ideally after merging.
- Always run **Preview Merge** after changing settings, especially exclusion
  filters or the minimum group size, before running the real merge.

---

## Compatibility notes

This plugin assumes:
- `Channel` has a `channel_group` foreign key, a `channel_number` field, and
  a `streams` many-to-many relation to `Stream`.
- `Stream` has an `m3u_account` relation with a `name` field identifying
  the source playlist, and a `stream_chno` field (the provider's `tvg-chno`
  channel number, if present in the source M3U).
- `Channel` has optional `logo` / `logo_id` and `epg_data` / `epg_data_id`
  fields.

If your Dispatcharr version uses different field names for any of these
(e.g. `stream.account` instead of `stream.m3u_account`), adjust the
references in `plugin.py` accordingly — they are centralized in the
`_channel_has_playlist` and `_order_streams` helper methods and the main
`_run_merge` loop.

---

## License

MIT — use, modify, and share freely.
