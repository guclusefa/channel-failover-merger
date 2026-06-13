"""
Channel Failover Merger
========================

Consolidates duplicate channels (same name + same group, typically created
when multiple identical/mirror playlists are loaded into Dispatcharr) into a
single channel carrying multiple ordered fallback streams.

Designed for setups like:
    PlaylistA, PlaylistB, PlaylistC  -> identical channel lineups,
    different underlying stream URLs per provider.

After merging, each logical channel ("ESPN" in group "Sports", for example)
exists exactly once, with N streams attached (one per source playlist),
ordered according to the configured M3U account priority. Dispatcharr's
existing stream-failover logic then automatically tries the next stream in
that order if the current one fails.

Author: Custom
"""

import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from apps.channels.models import Channel

logger = logging.getLogger(__name__)


class Plugin:
    name = "Channel Failover Merger"
    version = "1.0.0"
    description = (
        "⚡ Duplicate IPTV Channel Merger. Consolidates matching streams across mirror playlists "
        "into single channels with ordered failover backups, keeping your guide clean and streams running."
    )

    # ------------------------------------------------------------------
    # Configuration schema
    # ------------------------------------------------------------------
    fields = [
        {
            "id": "playlists_to_process",
            "label": "🛡️ Playlists to Process (Filter allowlist)",
            "type": "string",
            "default": "",
            "help_text": (
                "Highly Recommended. Comma-separated list of playlist/account names to merge "
                "(e.g., 'PlaylistA, PlaylistB, PlaylistC'). Any channels with streams from unlisted "
                "playlists will be left completely untouched. If blank, all playlists are eligible."
            ),
        },
        {
            "id": "profiles_to_process",
            "label": "👤 Limit to Channel Profiles",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional. Comma-separated list of Channel Profile names to limit processing to "
                "(case-insensitive). If set, only channels belonging to one of these profiles "
                "will be processed. If left blank, channels in all profiles are eligible."
            ),
        },
        {
            "id": "primary_playlist_name",
            "label": "👑 Primary Playlist Preference Order",
            "type": "string",
            "default": "",
            "help_text": (
                "Comma-separated list of playlists in order of preference (e.g., 'PlaylistA, PlaylistB'). "
                "The channel record from the first matching playlist becomes the primary. Other channels "
                "in the group will be merged into it and deleted. If left blank, it is auto-detected."
            ),
        },
        {
            "id": "stream_priority_order",
            "label": "📶 Stream Failover Priority",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional. Comma-separated list of playlists defining the fallback order "
                "(e.g., 'PlaylistA, PlaylistB, PlaylistC'). Streams from primary playlists always sort "
                "first. Any unlisted playlists will be appended last."
            ),
        },
        {
            "id": "exclude_groups",
            "label": "🚫 Exclude Channel Groups",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional. Comma-separated list of group names to skip entirely (case-insensitive), "
                "e.g., 'VOD, Movies, 24/7 Channels'."
            ),
        },
        {
            "id": "exclude_name_pattern",
            "label": "🔍 Exclude Channel Names (Regex)",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional regular expression. Channels matching this case-insensitive pattern "
                "will be skipped, e.g., '^(VOD|PPV)'."
            ),
        },
        {
            "id": "normalize_channel_names",
            "label": "🔠 Normalize Names for Matching",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Recommended. Compares channel names case-insensitively and collapses extra "
                "spacing (e.g. matching 'ESPN HD' and 'espn hd', or 'CNN' and 'CNN  ')."
            ),
        },
        {
            "id": "strip_quality_tags",
            "label": "🏷️ Strip Quality Tags for Matching",
            "type": "boolean",
            "default": False,
            "help_text": (
                "If enabled, common quality tags like 'HD', 'FHD', 'SD', '4K', 'UHD', '1080p', etc. "
                "are stripped before matching (e.g. merging 'ESPN HD' and 'ESPN FHD' into 'ESPN')."
            ),
        },
        {
            "id": "dedupe_existing_streams",
            "label": "🔄 Skip Already-Attached Streams",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Recommended. Prevents re-attaching backup streams that are already linked. "
                "Makes the merge process safe to run repeatedly."
            ),
        },
        {
            "id": "fill_missing_logo",
            "label": "🖼️ Auto-Fill Missing Logos",
            "type": "boolean",
            "default": True,
            "help_text": (
                "If the primary channel doesn't have a logo but a backup channel does, "
                "copies the backup's logo to the primary before deleting the backup."
            ),
        },
        {
            "id": "fill_missing_epg",
            "label": "📅 Auto-Fill Missing EPG Mappings",
            "type": "boolean",
            "default": True,
            "help_text": (
                "If the primary channel doesn't have EPG mapping but a backup channel does, "
                "copies the backup's EPG map to the primary before deleting the backup."
            ),
        },
        {
            "id": "min_group_size",
            "label": "👥 Minimum Duplicate Group Size",
            "type": "number",
            "default": 2,
            "help_text": (
                "Only process groups containing at least this many duplicate channels (default: 2)."
            ),
        },
        {
            "id": "channel_number_source",
            "label": "🔢 Channel Numbering Strategy",
            "type": "select",
            "default": "renumber_groups_sequentially",
            "options": [
                {"value": "none", "label": "Don't change channel numbers"},
                {
                    "value": "primary_stream_chno",
                    "label": "Use the primary playlist's provider number (stream tvg-chno)",
                },
                {
                    "value": "keep_primary_channel_number",
                    "label": "Keep the primary channel's existing number (no change)",
                },
                {
                    "value": "renumber_groups_sequentially",
                    "label": "Renumber groups sequentially (preserves main playlist order)",
                },
                {
                    "value": "renumber_sequentially",
                    "label": "Renumber all channels sequentially (preserves main playlist order)",
                },
            ],
            "help_text": (
                "Controls channel numbering after merging. "
                "1. 'Don't change' / 'Keep existing' leaves numbers untouched. "
                "2. 'Use provider number' renumbers to match M3U tvg-chno. "
                "3. 'Renumber groups sequentially' preserves original lineup order within each group, "
                "renumbering channels starting from each group's lowest existing channel number. "
                "4. 'Renumber all channels sequentially' preserves original order globally."
            ),
        },
        {
            "id": "renumber_conflict_strategy",
            "label": "⚠️ Renumbering Collision Strategy",
            "type": "select",
            "default": "skip",
            "options": [
                {"value": "skip", "label": "Skip renumbering this channel (leave its current number)"},
                {"value": "swap", "label": "Swap numbers with whichever channel currently holds it"},
                {"value": "overwrite", "label": "Force the number anyway (may create duplicate numbers)"},
            ],
            "help_text": (
                "Only applies when using the provider number strategy. Controls how number conflicts "
                "are resolved. 'Skip' is safest; 'Swap' gradually sorts your lineup on repeated runs."
            ),
        },
        {
            "id": "prune_stale_streams",
            "label": "🧹 Detach Stale Streams",
            "type": "boolean",
            "default": False,
            "help_text": (
                "If enabled, detaches streams marked as dead/stale by the system to prevent "
                "useless failover attempts. Stream records themselves are not deleted."
            ),
        },
        {
            "id": "stale_after_days",
            "label": "⏳ Unseen Staleness Threshold (Days)",
            "type": "number",
            "default": 0,
            "help_text": (
                "Treat streams unseen for this many days as stale/dead. Leave at 0 to rely "
                "only on system-marked staleness."
            ),
        },
    ]

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    actions = [
        {
            "id": "preview_merge",
            "label": "🔍 Preview Merge (Dry Run)",
            "description": (
                "Scans for duplicate channels and simulates the merge process. "
                "Reports exactly what would be consolidated, deleted, or renumbered. Makes no changes."
            ),
            "button_label": "🔍 Run Dry Run Preview",
            "button_variant": "outline",
            "button_color": "gray",
        },
        {
            "id": "merge_duplicate_channels",
            "label": "⚡ Merge Duplicate Channels",
            "description": (
                "Consolidates duplicate channels permanently. Moves streams, fills missing logos/EPG, "
                "renumbers your lineup, and deletes redundant channels."
            ),
            "button_label": "⚡ Execute Merge",
            "button_variant": "filled",
            "button_color": "blue",
        },
        {
            "id": "coverage_report",
            "label": "📊 Coverage & Health Report",
            "description": (
                "Generates a read-only analysis showing which playlists cover which channels "
                "and identifies any dead or stale streams. Makes no changes."
            ),
            "button_label": "📊 Run Coverage Report",
            "button_variant": "outline",
            "button_color": "gray",
        },
    ]

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def run(self, action: str, params: dict, context: dict):
        settings = context.get("settings", {})
        log = context.get("logger") or logger

        if action == "preview_merge":
            return self._run_merge(settings, log, dry_run=True)
        elif action == "merge_duplicate_channels":
            return self._run_merge(settings, log, dry_run=False)
        elif action == "coverage_report":
            return self._run_coverage_report(settings, log)

        return {"success": False, "message": f"Unknown action: {action}"}

    # ------------------------------------------------------------------
    # Core logic
    # ------------------------------------------------------------------
    def _run_merge(self, settings: dict, log, dry_run: bool):
        playlists_to_process = set(self._parse_csv(settings.get("playlists_to_process")))
        profiles_to_process = {p.lower() for p in self._parse_csv(settings.get("profiles_to_process"))}
        primary_playlists = self._parse_csv(settings.get("primary_playlist_name"))
        priority_order = self._parse_csv(settings.get("stream_priority_order"))
        exclude_groups = {g.lower() for g in self._parse_csv(settings.get("exclude_groups"))}
        exclude_name_pattern = (settings.get("exclude_name_pattern") or "").strip()
        dedupe_existing_streams = bool(settings.get("dedupe_existing_streams", True))
        fill_missing_logo = bool(settings.get("fill_missing_logo", True))
        fill_missing_epg = bool(settings.get("fill_missing_epg", True))
        normalize_channel_names = bool(settings.get("normalize_channel_names", True))
        strip_quality_tags = bool(settings.get("strip_quality_tags", False))

        # Auto-detect primary playlist name if not specified
        if not primary_playlists:
            if playlists_to_process:
                detected_name = list(playlists_to_process)[0]
                primary_playlists = [detected_name]
                log.info(f"Auto-detected primary playlist name from allowlist: '{detected_name}'")
            else:
                from collections import Counter
                account_counter = Counter()
                try:
                    # Sample up to 1000 channels to find the most common playlist name
                    for ch in Channel.objects.all()[:1000].prefetch_related("streams__m3u_account"):
                        for s in ch.streams.all():
                            acc = getattr(s, "m3u_account", None)
                            acc_name = getattr(acc, "name", None) if acc else None
                            if acc_name:
                                account_counter[acc_name] += 1
                    if account_counter:
                        detected_name = account_counter.most_common(1)[0][0]
                        primary_playlists = [detected_name]
                        log.info(f"Auto-detected primary playlist name from channel database: '{detected_name}'")
                except Exception as e:
                    log.warning(f"Could not auto-detect primary playlist: {e}")

        try:
            min_group_size = int(settings.get("min_group_size", 2) or 2)
        except (TypeError, ValueError):
            min_group_size = 2
        min_group_size = max(2, min_group_size)

        channel_number_source = (settings.get("channel_number_source") or "renumber_groups_sequentially").strip()
        renumber_conflict_strategy = (settings.get("renumber_conflict_strategy") or "skip").strip()

        prune_stale_streams = bool(settings.get("prune_stale_streams", False))
        try:
            stale_after_days = float(settings.get("stale_after_days", 0) or 0)
        except (TypeError, ValueError):
            stale_after_days = 0
        stale_after_days = max(0, stale_after_days)

        name_regex = None
        if exclude_name_pattern:
            try:
                name_regex = re.compile(exclude_name_pattern, re.IGNORECASE)
            except re.error as e:
                return {
                    "success": False,
                    "message": f"Invalid 'Exclude Channel Name Pattern' regex: {e}",
                }

        mode_label = "PREVIEW (dry run)" if dry_run else "EXECUTE"
        log.info(
            f"Channel Failover Merger starting in {mode_label} mode. "
            f"playlists_to_process={sorted(playlists_to_process) or '(ALL - none restricted)'}, "
            f"profiles_to_process={sorted(profiles_to_process) or '(ALL)'}, "
            f"primary_playlists={primary_playlists}, "
            f"priority_order={priority_order or '(default)'}, "
            f"exclude_groups={sorted(exclude_groups) or '(none)'}, "
            f"exclude_name_pattern={exclude_name_pattern or '(none)'}, "
            f"min_group_size={min_group_size}, "
            f"normalize_channel_names={normalize_channel_names}, "
            f"strip_quality_tags={strip_quality_tags}"
        )

        if not playlists_to_process:
            log.info(
                "  'Playlists to Process' is empty - ALL playlists are "
                "eligible for merging. If you have unrelated providers "
                "(e.g. 'UnrelatedPlaylist', 'MoviesVOD'), set this to your "
                "mirror playlist names only (e.g. 'PlaylistA, "
                "PlaylistB, PlaylistC') to ensure they are never "
                "touched, even on a name/group collision."
            )

        consolidated_groups = 0
        skipped_excluded = 0
        skipped_too_small = 0
        skipped_outside_allowlist = 0
        deleted_channels = 0
        moved_streams = 0
        deduped_streams = 0
        logo_fills = 0
        epg_fills = 0
        renumbered_channels = 0
        detached_stale_streams = 0
        preview_details = []

        all_backup_ids = set()

        try:
            log.info("Fetching and analyzing channel records...")
            # Try to prefetch profiles. If relation does not exist on this version/setup, fallback to standard prefetching.
            try:
                all_channels = list(
                    Channel.objects
                    .select_related("channel_group", "logo", "epg_data")
                    .prefetch_related("streams__m3u_account", "profiles")
                )
                has_profiles_relation = True
            except Exception:
                all_channels = list(
                    Channel.objects
                    .select_related("channel_group", "logo", "epg_data")
                    .prefetch_related("streams__m3u_account")
                )
                has_profiles_relation = False
                log.warning("Channel model does not have a 'profiles' relationship. Profile filtering is skipped.")

            # Group in memory
            from collections import defaultdict
            grouped_channels = defaultdict(list)

            for ch in all_channels:
                name = ch.name or ""
                group_label = ch.channel_group.name if ch.channel_group else None
                group_id = ch.channel_group_id

                # Exclusions
                if name_regex and name_regex.search(name):
                    skipped_excluded += 1
                    continue
                if group_label and group_label.lower() in exclude_groups:
                    skipped_excluded += 1
                    continue

                # Profile filtering
                if profiles_to_process and has_profiles_relation:
                    channel_profiles = ch.profiles.all()
                    channel_profile_names = {p.name.lower() for p in channel_profiles if getattr(p, "name", None)}
                    if not (channel_profile_names & profiles_to_process):
                        continue

                # Allowlist
                if playlists_to_process and not self._channel_streams_within_allowlist(ch, playlists_to_process):
                    skipped_outside_allowlist += 1
                    continue

                norm_name = self._normalize_name(name, strip_quality_tags) if normalize_channel_names else name
                grouped_channels[(norm_name, group_id)].append(ch)

            log.info("Applying merge rules to duplicate channel groups...")

            with transaction.atomic():
                for (norm_name, group_id), group_channels in grouped_channels.items():
                    if len(group_channels) < min_group_size:
                        continue

                    # Determine primary channel
                    primary = None
                    if primary_playlists:
                        for playlist_name in primary_playlists:
                            for ch in group_channels:
                                if self._channel_has_playlist(ch, playlist_name):
                                    primary = ch
                                    break
                            if primary is not None:
                                break

                    fallback_used = False
                    if primary is None:
                        # Fallback to the one with the lowest ID (oldest)
                        group_channels.sort(key=lambda c: c.id)
                        primary = group_channels[0]
                        fallback_used = True
                        if primary_playlists:
                            log.info(
                                f"  No channel in primary playlists {primary_playlists} found for "
                                f"'{primary.name}' [{primary.channel_group.name if primary.channel_group else 'No Group'}]; "
                                f"using oldest channel id={primary.id} as primary."
                            )

                    backups = [ch for ch in group_channels if ch.id != primary.id]

                    # ----------------------------------------------------
                    # Build the ordered stream list
                    # ----------------------------------------------------
                    existing_stream_ids = {s.id for s in primary.streams.all()}

                    all_streams = []
                    for ch in group_channels:
                        for stream in ch.streams.all():
                            account = getattr(stream, "m3u_account", None)
                            account_name = getattr(account, "name", None) if account else None
                            all_streams.append((stream, account_name, ch.id))

                    ordered_streams = self._order_streams(
                        all_streams,
                        primary_playlist_name=primary_playlists,
                        priority_order=priority_order,
                        primary_channel_id=primary.id,
                    )

                    streams_to_add = []
                    streams_deduped = []
                    for stream, account_name, source_channel_id in ordered_streams:
                        if source_channel_id == primary.id:
                            continue
                        if dedupe_existing_streams and stream.id in existing_stream_ids:
                            streams_deduped.append(stream)
                            continue
                        streams_to_add.append(stream)
                        existing_stream_ids.add(stream.id)

                    # ----------------------------------------------------
                    # Stale stream detection
                    # ----------------------------------------------------
                    stale_streams_to_detach = []
                    if prune_stale_streams:
                        for stream in primary.streams.all():
                            if self._is_stream_stale(stream, stale_after_days):
                                stale_streams_to_detach.append(stream)

                    # ----------------------------------------------------
                    # Logo / EPG fill-in
                    # ----------------------------------------------------
                    logo_donor = None
                    epg_donor = None
                    if fill_missing_logo and not getattr(primary, "logo_id", None):
                        for ch in backups:
                            if getattr(ch, "logo_id", None):
                                logo_donor = ch
                                break

                    if fill_missing_epg and not getattr(primary, "epg_data_id", None):
                        for ch in backups:
                            if getattr(ch, "epg_data_id", None):
                                epg_donor = ch
                                break

                    # ----------------------------------------------------
                    # Channel number / ordering (only for classic options)
                    # ----------------------------------------------------
                    target_number = None
                    current_number = getattr(primary, "channel_number", None)

                    if channel_number_source == "primary_stream_chno":
                        target_number = self._get_primary_provider_number(
                            group_channels, primary, primary_playlists
                        )
                        if target_number is not None and current_number == target_number:
                            target_number = None

                    # ----------------------------------------------------
                    # Apply changes (or record preview)
                    # ----------------------------------------------------
                    backup_ids = [b.id for b in backups]
                    all_backup_ids.update(backup_ids)

                    if dry_run:
                        preview_details.append({
                            "channel_name": primary.name,
                            "group": primary.channel_group.name if primary.channel_group else None,
                            "primary_channel_id": primary.id,
                            "primary_used_fallback_selection": fallback_used,
                            "backup_channel_ids": backup_ids,
                            "streams_to_add": len(streams_to_add),
                            "streams_already_present": len(streams_deduped),
                            "would_fill_logo_from_channel_id": logo_donor.id if logo_donor else None,
                            "would_fill_epg_from_channel_id": epg_donor.id if epg_donor else None,
                            "current_channel_number": current_number,
                            "would_set_channel_number": target_number,
                            "stale_streams_to_detach": len(stale_streams_to_detach),
                        })
                        consolidated_groups += 1
                        deleted_channels += len(backups)
                        moved_streams += len(streams_to_add)
                        deduped_streams += len(streams_deduped)
                        detached_stale_streams += len(stale_streams_to_detach)
                        if target_number is not None:
                            renumbered_channels += 1
                        continue

                    for stream in streams_to_add:
                        primary.streams.add(stream)
                        moved_streams += 1

                    if logo_donor is not None:
                        primary.logo_id = logo_donor.logo_id
                        logo_fills += 1

                    if epg_donor is not None:
                        primary.epg_data_id = epg_donor.epg_data_id
                        epg_fills += 1

                    if logo_donor is not None or epg_donor is not None:
                        primary.save(update_fields=[
                            f for f, donor in (
                                ("logo_id", logo_donor),
                                ("epg_data_id", epg_donor),
                            ) if donor is not None
                        ])

                    deduped_streams += len(streams_deduped)

                    for stream in stale_streams_to_detach:
                        primary.streams.remove(stream)
                        detached_stale_streams += 1

                    if channel_number_source == "primary_stream_chno" and target_number is not None:
                        applied = self._apply_channel_number(
                            primary, target_number, renumber_conflict_strategy, log
                        )
                        if applied:
                            renumbered_channels += 1

                    # Delete backups
                    Channel.objects.filter(id__in=backup_ids).delete()
                    deleted_channels += len(backup_ids)
                    consolidated_groups += 1

                    log.info(
                        f"  '{primary.name}' [{primary.channel_group.name if primary.channel_group else 'No Group'}]: primary=id {primary.id}, "
                        f"merged {len(streams_to_add)} stream(s) "
                        f"({len(streams_deduped)} already present, skipped), "
                        f"deleted backups {backup_ids}"
                        + (f", logo<-ch{logo_donor.id}" if logo_donor else "")
                        + (f", epg<-ch{epg_donor.id}" if epg_donor else "")
                        + (f", number->{target_number}" if target_number is not None else "")
                        + (f", detached {len(stale_streams_to_detach)} stale stream(s)" if stale_streams_to_detach else "")
                    )

                # ----------------------------------------------------
                # Post-merge Renumbering Step
                # ----------------------------------------------------
                if channel_number_source in ("renumber_groups_sequentially", "renumber_sequentially"):
                    log.info(f"Applying post-merge renumbering strategy: '{channel_number_source}' using primary playlists: {primary_playlists}")

                    # Fetch all channels that are NOT backups
                    channels_qs = Channel.objects.exclude(id__in=all_backup_ids).select_related("channel_group").prefetch_related("streams__m3u_account")

                    eligible_channels = []
                    for ch in channels_qs:
                        if playlists_to_process and not self._channel_streams_within_allowlist(ch, playlists_to_process):
                            continue
                        if ch.channel_group and ch.channel_group.name.lower() in exclude_groups:
                            continue
                        if name_regex and name_regex.search(ch.name or ""):
                            continue
                        eligible_channels.append(ch)

                    def get_channel_sort_key(ch):
                        # Find the stream from the highest preference primary playlist
                        primary_stream = None
                        primary_rank = 999999
                        for s in ch.streams.all():
                            account = getattr(s, "m3u_account", None)
                            account_name = getattr(account, "name", None) if account else None
                            if primary_playlists and account_name in primary_playlists:
                                rank = primary_playlists.index(account_name)
                                if rank < primary_rank:
                                    primary_rank = rank
                                    primary_stream = s

                        if primary_stream:
                            chno = getattr(primary_stream, "stream_chno", None)
                            if chno is not None:
                                try:
                                    chno_val = float(chno)
                                    if chno_val > 0:
                                        return (0, primary_rank, chno_val, primary_stream.id)
                                except (ValueError, TypeError):
                                    pass
                            return (0, primary_rank, 99999999, primary_stream.id)

                        # If no stream from primary playlists, sort by its current channel_number or ID at the end
                        curr_no = getattr(ch, "channel_number", None) or 99999999
                        return (1, 0, curr_no, ch.id)

                    if channel_number_source == "renumber_sequentially":
                        sorted_ch = sorted(eligible_channels, key=get_channel_sort_key)
                        existing_nos = [ch.channel_number for ch in sorted_ch if ch.channel_number and ch.channel_number > 0]
                        start_no = min(existing_nos) if existing_nos else 1

                        next_no = start_no
                        for ch in sorted_ch:
                            if dry_run:
                                if ch.channel_number != next_no:
                                    renumbered_channels += 1
                            else:
                                if ch.channel_number != next_no:
                                    ch.channel_number = next_no
                                    ch.save(update_fields=["channel_number"])
                                    renumbered_channels += 1
                            next_no += 1

                    elif channel_number_source == "renumber_groups_sequentially":
                        channels_by_group = defaultdict(list)
                        for ch in eligible_channels:
                            channels_by_group[ch.channel_group_id].append(ch)

                        for group_id, group_channels in channels_by_group.items():
                            sorted_ch = sorted(group_channels, key=get_channel_sort_key)
                            existing_nos = [ch.channel_number for ch in sorted_ch if ch.channel_number and ch.channel_number > 0]
                            start_no = min(existing_nos) if existing_nos else 1

                            next_no = start_no
                            for ch in sorted_ch:
                                if dry_run:
                                    if ch.channel_number != next_no:
                                        renumbered_channels += 1
                                else:
                                    if ch.channel_number != next_no:
                                        ch.channel_number = next_no
                                        ch.save(update_fields=["channel_number"])
                                        renumbered_channels += 1
                                next_no += 1

                if dry_run:
                    transaction.set_rollback(True)

        except Exception as e:
            log.exception(f"Channel Failover Merger failed: {e}")
            return {"success": False, "message": f"Error: {e}"}

        if dry_run:
            message = (
                f"🔍 **Preview Merge (Dry Run)**\n\n"
                f"No changes were made. If executed, the plugin would:\n"
                f"• 👥 **Consolidate**: {consolidated_groups} duplicate channel group(s)\n"
                f"• 📶 **Move streams**: {moved_streams} fallback stream(s) to primary channels\n"
                f"• 🔄 **Skip streams**: {deduped_streams} stream(s) (already attached)\n"
                f"• 🗑️ **Delete**: {deleted_channels} redundant backup channel(s)\n"
                f"• 🔢 **Renumber**: {renumbered_channels} channel(s) to match lineup order\n"
                f"• 🧹 **Clean up**: Detach {detached_stale_streams} stale/dead stream(s)\n\n"
                f"*(Skipped {skipped_excluded} excluded, {skipped_outside_allowlist} outside allowlist, and {skipped_too_small} below minimum duplicate size)*"
            )
            log.info(message)
            return {
                "success": True,
                "message": message,
                "data": {
                    "dry_run": True,
                    "consolidated_groups": consolidated_groups,
                    "streams_to_move": moved_streams,
                    "streams_already_present": deduped_streams,
                    "channels_to_delete": deleted_channels,
                    "channels_to_renumber": renumbered_channels,
                    "stale_streams_to_detach": detached_stale_streams,
                    "skipped_excluded": skipped_excluded,
                    "skipped_outside_allowlist": skipped_outside_allowlist,
                    "skipped_too_small": skipped_too_small,
                    "details": preview_details[:200],  # cap to avoid huge payloads
                },
            }

        message = (
            f"✨ **Merge Complete!** ✨\n\n"
            f"• 👥 **Consolidated**: {consolidated_groups} duplicate channel group(s)\n"
            f"• 📶 **Moved streams**: {moved_streams} fallback stream(s) to primary channels\n"
            f"• 🔄 **Skip streams**: {deduped_streams} stream(s) (already attached)\n"
            f"• 🗑️ **Deleted**: {deleted_channels} redundant backup channel(s)\n"
            f"• 🔢 **Renumbered**: {renumbered_channels} channel(s) to match lineup order\n"
            f"• 🧹 **Clean up**: Detached {detached_stale_streams} stale/dead stream(s)\n"
            f"• 🖼️ **Logo Fills**: Filled {logo_fills} missing logo(s) from backups\n"
            f"• 📅 **EPG Fills**: Filled {epg_fills} missing EPG mapping(s) from backups\n\n"
            f"*(Skipped {skipped_excluded} excluded, {skipped_outside_allowlist} outside allowlist, and {skipped_too_small} below minimum duplicate size)*"
        )
        log.info(message)
        return {
            "success": True,
            "message": message,
            "data": {
                "dry_run": False,
                "consolidated_groups": consolidated_groups,
                "streams_moved": moved_streams,
                "streams_already_present": deduped_streams,
                "channels_deleted": deleted_channels,
                "channels_renumbered": renumbered_channels,
                "stale_streams_detached": detached_stale_streams,
                "logos_filled": logo_fills,
                "epg_filled": epg_fills,
                "skipped_excluded": skipped_excluded,
                "skipped_outside_allowlist": skipped_outside_allowlist,
                "skipped_too_small": skipped_too_small,
            },
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_csv(value):
        if not value:
            return []
        return [v.strip() for v in str(value).split(",") if v.strip()]

    @staticmethod
    def _is_stream_stale(stream, stale_after_days: float) -> bool:
        """
        Return True if `stream` should be considered stale.

        Primarily relies on the `is_stale` boolean field Dispatcharr
        maintains based on M3U refresh results. As a secondary check (only
        if `stale_after_days` > 0), also flags streams whose `last_seen`
        timestamp is older than that many days - useful as a fallback on
        older Dispatcharr versions or setups where `is_stale` may not be
        reliably populated.

        A stream missing both fields (e.g. a custom/manually-added stream
        with no last_seen) is never considered stale by the day-based
        check.
        """
        if getattr(stream, "is_stale", False):
            return True

        if stale_after_days > 0:
            last_seen = getattr(stream, "last_seen", None)
            if last_seen is not None:
                cutoff = timezone.now() - timedelta(days=stale_after_days)
                if last_seen < cutoff:
                    return True

        return False

    @staticmethod
    def _channel_has_playlist(channel, playlist_name: str) -> bool:
        """Return True if any stream on this channel belongs to the given
        M3U/Xtream account name."""
        for stream in channel.streams.all():
            account = getattr(stream, "m3u_account", None)
            account_name = getattr(account, "name", None) if account else None
            if account_name == playlist_name:
                return True
        return False

    @staticmethod
    def _channel_streams_within_allowlist(channel, allowed_playlists: set) -> bool:
        """
        Return True only if EVERY stream attached to this channel belongs to
        a playlist in `allowed_playlists`.

        A channel with zero streams is considered within the allowlist (it
        has nothing that could conflict), so it can still be processed -
        though in practice such a channel would have nothing to merge.

        A channel with even one stream from an unlisted playlist (or a
        stream with no recognizable m3u account) is excluded entirely, to
        avoid accidentally merging unrelated providers that happen to share
        a channel name and group.
        """
        streams = list(channel.streams.all())
        if not streams:
            return True

        for stream in streams:
            account = getattr(stream, "m3u_account", None)
            account_name = getattr(account, "name", None) if account else None
            if account_name not in allowed_playlists:
                return False

        return True

    @staticmethod
    def _order_streams(all_streams, primary_playlist_name, priority_order, primary_channel_id):
        """
        Order a list of (stream, account_name, source_channel_id) tuples.

        Ordering rules:
          1. Stream(s) belonging to primary playlists (in order of preference) come first.
          2. Then streams whose playlist appears in `priority_order`, in
             that listed order.
          3. Then any remaining streams, in their original relative order.

        Within each bucket, original relative order is preserved (stable
        sort), and duplicates are not removed here - that's handled by the
        caller via dedupe_existing_streams.
        """
        primary_playlists = primary_playlist_name or []
        if not priority_order and not primary_playlists:
            return all_streams

        def rank(item):
            _, account_name, _source_channel_id = item

            if primary_playlists and account_name in primary_playlists:
                return (0, primary_playlists.index(account_name))

            if account_name in priority_order:
                # +1 offset so primary playlists always sort first even if
                # they also happen to be listed in priority_order.
                return (1, priority_order.index(account_name))

            return (2, 0)

        # Stable sort preserves original relative order within each rank.
        return sorted(all_streams, key=rank)

    @staticmethod
    def _get_primary_provider_number(channels, primary, primary_playlist_name):
        """
        Find the provider channel number (tvg-chno, exposed on Stream as
        `stream_chno`) from the primary playlist's stream, so the merged
        channel can be renumbered to match its original position in that
        playlist's lineup.

        Looks at streams on the *primary* channel first. If primary_playlist_name (a list)
        is set, only streams from those playlists are considered (in order of preference);
        otherwise any stream with a usable `stream_chno` on the primary channel is used.

        Returns a float channel number, or None if no usable provider
        number was found.
        """
        candidates = list(primary.streams.all())
        primary_playlists = primary_playlist_name or []

        # Prefer streams from primary playlists in order of preference
        if primary_playlists:
            for playlist_name in primary_playlists:
                from_playlist = []
                for stream in candidates:
                    account = getattr(stream, "m3u_account", None)
                    account_name = getattr(account, "name", None) if account else None
                    if account_name == playlist_name:
                        from_playlist.append(stream)
                if from_playlist:
                    candidates = from_playlist
                    break

        for stream in candidates:
            chno = getattr(stream, "stream_chno", None)
            if chno is not None:
                try:
                    chno_val = float(chno)
                    if chno_val > 0:
                        return chno_val
                except (ValueError, TypeError):
                    continue

        return None

    @staticmethod
    def _apply_channel_number(primary, target_number, conflict_strategy, log) -> bool:
        """
        Set `primary.channel_number = target_number`, handling collisions
        with whatever channel currently holds that number according to
        `conflict_strategy`:

          - "skip": if the number is taken by a different channel, do
            nothing and leave `primary` unchanged.
          - "swap": if taken by a different channel, swap the two channels'
            numbers.
          - "overwrite": set it regardless, even if another channel already
            has that number (may result in duplicate channel_number values
            until the conflicting channel is itself processed/renumbered).

        Returns True if `primary.channel_number` was changed, False
        otherwise.
        """
        current = getattr(primary, "channel_number", None)
        if current == target_number:
            return False

        holder = (
            Channel.objects
            .filter(channel_number=target_number)
            .exclude(id=primary.id)
            .first()
        )

        if holder is None or conflict_strategy == "overwrite":
            primary.channel_number = target_number
            primary.save(update_fields=["channel_number"])
            return True

        if conflict_strategy == "skip":
            log.info(
                f"    Skipping renumber of channel id={primary.id} to "
                f"{target_number}: already used by channel id={holder.id} "
                f"('{holder.name}')."
            )
            return False

        if conflict_strategy == "swap":
            holder.channel_number = current
            holder.save(update_fields=["channel_number"])
            primary.channel_number = target_number
            primary.save(update_fields=["channel_number"])
            log.info(
                f"    Swapped channel numbers: id={primary.id} -> "
                f"{target_number}, id={holder.id} -> {current}."
            )
            return True

        # Unknown strategy - be conservative and do nothing.
        return False

    @staticmethod
    def _normalize_name(name, strip_quality=False):
        if not name:
            return ""
        n = name.lower()
        # Collapse whitespace
        n = re.sub(r'\s+', ' ', n).strip()
        if strip_quality:
            # Strip tags like HD, FHD, SD, 4K, UHD, 1080p, 720p, etc.
            # Make sure to match them as whole words
            tags = [
                r'\bhd\b', r'\bfhd\b', r'\bsd\b', r'\b4k\b', r'\buhd\b',
                r'\b1080p\b', r'\b720p\b', r'\b50fps\b', r'\b60fps\b',
                r'\bh\.264\b', r'\bhevc\b', r'\bh265\b'
            ]
            for tag in tags:
                n = re.sub(tag, '', n)
            # Re-collapse whitespace
            n = re.sub(r'\s+', ' ', n).strip()
        return n

    def _run_coverage_report(self, settings: dict, log):
        playlists_to_process = set(self._parse_csv(settings.get("playlists_to_process")))
        profiles_to_process = {p.lower() for p in self._parse_csv(settings.get("profiles_to_process"))}
        exclude_groups = {g.lower() for g in self._parse_csv(settings.get("exclude_groups"))}
        exclude_name_pattern = (settings.get("exclude_name_pattern") or "").strip()

        name_regex = None
        if exclude_name_pattern:
            try:
                name_regex = re.compile(exclude_name_pattern, re.IGNORECASE)
            except re.error as e:
                return {
                    "success": False,
                    "message": f"Invalid 'Exclude Channel Name Pattern' regex: {e}",
                }

        # Get all channels
        try:
            try:
                channels = list(
                    Channel.objects
                    .select_related("channel_group")
                    .prefetch_related("streams__m3u_account", "profiles")
                )
                has_profiles_relation = True
            except Exception:
                channels = list(
                    Channel.objects
                    .select_related("channel_group")
                    .prefetch_related("streams__m3u_account")
                )
                has_profiles_relation = False
        except Exception as e:
            log.exception(f"Failed to fetch channels for coverage report: {e}")
            return {"success": False, "message": f"Error: {e}"}

        total_channels = 0
        matching_channels = 0
        skipped_excluded = 0
        skipped_outside_allowlist = 0

        # If playlists_to_process is empty, we find all unique playlists across all channels
        all_playlist_names = set()
        if not playlists_to_process:
            for ch in channels:
                for s in ch.streams.all():
                    account = getattr(s, "m3u_account", None)
                    name = getattr(account, "name", None) if account else None
                    if name:
                        all_playlist_names.add(name)
            playlists_to_report = all_playlist_names
        else:
            playlists_to_report = playlists_to_process

        playlists_to_report = sorted(list(playlists_to_report))

        # Keep track of coverage counts per playlist
        playlist_counts = {p: 0 for p in playlists_to_report}
        stale_counts = {p: 0 for p in playlists_to_report}

        # Details of channels missing coverage
        undercovered_channels = []
        channels_with_stale_streams = []

        for ch in channels:
            total_channels += 1
            name = ch.name or ""
            group_label = ch.channel_group.name if ch.channel_group else None

            # Exclusion filters
            if group_label and group_label.lower() in exclude_groups:
                skipped_excluded += 1
                continue
            if name_regex and name_regex.search(name):
                skipped_excluded += 1
                continue

            # Profile filtering
            if profiles_to_process and has_profiles_relation:
                channel_profiles = ch.profiles.all()
                channel_profile_names = {p.name.lower() for p in channel_profiles if getattr(p, "name", None)}
                if not (channel_profile_names & profiles_to_process):
                    continue

            # Allowlist filter
            if playlists_to_process and not self._channel_streams_within_allowlist(ch, playlists_to_process):
                skipped_outside_allowlist += 1
                continue

            matching_channels += 1

            # Check attached streams
            attached_playlists = set()
            stale_streams = []

            for s in ch.streams.all():
                account = getattr(s, "m3u_account", None)
                p_name = getattr(account, "name", None) if account else None
                if p_name in playlists_to_report:
                    attached_playlists.add(p_name)
                    playlist_counts[p_name] += 1

                    if self._is_stream_stale(s, 0): # rely on is_stale for coverage report
                        stale_streams.append(s)
                        stale_counts[p_name] += 1

            missing_playlists = [p for p in playlists_to_report if p not in attached_playlists]

            if missing_playlists:
                undercovered_channels.append({
                    "channel_name": ch.name,
                    "group": group_label or "No Group",
                    "channel_number": ch.channel_number,
                    "attached": sorted(list(attached_playlists)),
                    "missing": sorted(missing_playlists),
                })

            if stale_streams:
                channels_with_stale_streams.append({
                    "channel_name": ch.name,
                    "group": group_label or "No Group",
                    "channel_number": ch.channel_number,
                    "stale_count": len(stale_streams),
                })

        # Generate summary message
        message = (
            f"Coverage Report: analyzed {matching_channels} active channels "
            f"(skipped {skipped_excluded} excluded, {skipped_outside_allowlist} outside allowlist).\n\n"
            f"Playlist Coverage:\n"
        )
        for p in playlists_to_report:
            stale_info = f" ({stale_counts[p]} stale)" if stale_counts[p] > 0 else ""
            message += f" - {p}: {playlist_counts[p]} channels{stale_info}\n"

        message += f"\nFound {len(undercovered_channels)} channel(s) missing streams from one or more playlists."
        if channels_with_stale_streams:
            message += f" Found {len(channels_with_stale_streams)} channel(s) with stale streams."

        log.info(message)

        return {
            "success": True,
            "message": message,
            "data": {
                "total_channels_in_db": total_channels,
                "analyzed_channels": matching_channels,
                "skipped_excluded": skipped_excluded,
                "skipped_outside_allowlist": skipped_outside_allowlist,
                "playlist_coverage_counts": playlist_counts,
                "playlist_stale_counts": stale_counts,
                "undercovered_channels": undercovered_channels[:200], # cap details
                "channels_with_stale_streams": channels_with_stale_streams[:200],
            }
        }