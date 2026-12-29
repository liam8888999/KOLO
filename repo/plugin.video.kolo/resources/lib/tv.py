# -*- coding: utf-8 -*-
"""Silo Live TV browsing and live-session playback for Kodi."""
from __future__ import absolute_import

import json
import os
import time
import uuid

import xbmcvfs

import xbmc
import xbmcgui
import xbmcplugin

from resources.lib.silo import SiloError, log


def _body(data):
    if isinstance(data, dict) and isinstance(data.get("body"), dict):
        return data["body"]
    return data if isinstance(data, dict) else {}


def _url(base_url, **params):
    from urllib.parse import urlencode
    return base_url + "?" + urlencode(params)


class StreamOwnership(object):
    """Remember which stream URLs belong to one TV invocation."""

    PROPERTY = "Kolo.TV.Owner"

    def __init__(self):
        self.token = uuid.uuid4().hex
        self._urls = set()
        self._seen = False

    @staticmethod
    def _key(url):
        return str(url or "").split("|", 1)[0].split("?", 1)[0].strip().rstrip("/")

    def add(self, url):
        key = self._key(url)
        if key:
            self._urls.add(key)

    def _is_tagged(self, player):
        # Kodi may report a different URL from the one it was given.
        try:
            return player.getPlayingItem().getProperty(self.PROPERTY) == self.token
        except Exception:
            return False

    def taken_over(self, player):
        """True once our stream has played and Kodi is now playing another."""
        try:
            if not player.isPlaying():
                return False
            current = self._key(player.getPlayingFile())
        except Exception:
            return False
        if not current:
            return False
        if current in self._urls or self._is_tagged(player):
            self._urls.add(current)
            self._seen = True
            return False
        # Until Kodi has reported one of our URLs, assume it is still ours.
        return self._seen


def _bookmark_path():
    return xbmcvfs.translatePath(
        "special://profile/addon_data/plugin.video.kolo/tv_bookmarks.json"
    )


def _bookmark_scope(client):
    return "%s|%s" % (client.base, client.cfg.get("profile_id") or "")


def _read_bookmark_file():
    try:
        with open(_bookmark_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_bookmarks(client):
    data = _read_bookmark_file()
    scopes = data.get("scopes")
    if isinstance(scopes, dict):
        return dict(scopes.get(_bookmark_scope(client)) or {})
    # Older flat file: treat it as belonging to the current profile.
    return data


def _save_bookmarks(client, bookmarks):
    path = _bookmark_path()
    directory = os.path.dirname(path)
    if directory and not xbmcvfs.exists(directory):
        xbmcvfs.mkdirs(directory)
    scopes = _read_bookmark_file().get("scopes")
    scopes = scopes if isinstance(scopes, dict) else {}
    scopes[_bookmark_scope(client)] = bookmarks
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"scopes": scopes}, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def _upload_local_favourites(client):
    """Move favourites saved by older versions to the server, once.

    Each entry is dropped locally only after the server has accepted it, so
    removing it on another device later is not undone here. Failures are kept,
    including 404: the channel may only be hidden or switched off for now, or
    the server may not support TV favourites yet.
    """
    pending = _load_bookmarks(client)
    if not pending:
        return
    remaining = dict(pending)
    for channel_id in pending:
        try:
            client.tv_set_favorite(channel_id, True)
        except SiloError as exc:
            log("Unable to upload a TV favourite: %s" % exc, xbmc.LOGWARNING)
            continue
        remaining.pop(channel_id)
    if remaining != pending:
        _save_bookmarks(client, remaining)


def _all_channels(client, favorites_only=False):
    """Return every channel, following the server's pagination."""
    channels, cursor, seen = [], None, set()
    while True:
        data = _body(client.tv_channels(cursor=cursor, favorites_only=favorites_only))
        channels.extend(data.get("items") or [])
        page = data.get("page") or {}
        cursor = page.get("next_cursor") if page.get("has_more") else None
        if not cursor or cursor in seen:
            return channels
        seen.add(cursor)


def _on_now_by_channel(client, favorites_only=False):
    """Current and next programme for each channel; empty if unavailable."""
    entries, cursor, seen = {}, None, set()
    try:
        while True:
            params = {"limit": 50, "upcoming": 1}
            if favorites_only:
                params["favorites_only"] = "true"
            if cursor:
                params["cursor"] = cursor
            data = _body(client._json("GET", "/api/v2/tv/on-now", params=params) or {})
            for entry in data.get("items") or []:
                channel_id = (entry.get("channel") or {}).get("id")
                if channel_id is not None:
                    entries[str(channel_id)] = entry
            page = data.get("page") or {}
            cursor = page.get("next_cursor") if page.get("has_more") else None
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
    except Exception as exc:
        log("Unable to retrieve the TV guide: %s" % exc, xbmc.LOGDEBUG)
    return entries


def _json_rpc(method, params):
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        response = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
    except Exception as exc:
        raise SiloError("Kodi could not update the TV playlist: %s" % exc)
    if response.get("error"):
        raise SiloError(
            "Kodi rejected the TV playlist operation: %s"
            % response["error"].get("message", "unknown error")
        )
    return response.get("result")


def _add_channel_context_menu(client, item, base_url, channel):
    channel_id = str(channel.get("id") or "")
    if not channel_id:
        return
    is_favourite = bool(channel.get("favorite"))
    commands = [
        (
            "Remove from Favourite Channels" if is_favourite else "Add to Favourite Channels",
            "RunPlugin(%s)" % _url(
                base_url, action="tv_bookmark", channel_id=channel_id,
                value="0" if is_favourite else "1"
            ),
        ),
        (
            "Switch to channel",
            "PlayMedia(%s)" % _url(base_url, action="tv_play", channel_id=channel_id),
        ),
        (
            "Play next",
            "RunPlugin(%s)" % _url(
                base_url, action="tv_playlist", channel_id=channel_id, mode="next"
            ),
        ),
        (
            "Queue item",
            "RunPlugin(%s)" % _url(
                base_url, action="tv_playlist", channel_id=channel_id, mode="queue"
            ),
        ),
        (
            "Information",
            "RunPlugin(%s)" % _url(
                base_url, action="tv_information", channel_id=channel_id
            ),
        ),
        (
            "Play from here",
            "RunPlugin(%s)" % _url(
                base_url, action="tv_playlist", channel_id=channel_id, mode="from_here"
            ),
        ),
    ]
    item.addContextMenuItems(commands)


def bookmark_channel(client, channel_id, enabled):
    """Add or remove a channel in the profile's favourites on the server."""
    channel_id = str(channel_id or "").strip()
    if not channel_id:
        raise SiloError("No TV channel was selected.")
    # Upload first, so an old local entry cannot re-add what is removed here.
    _upload_local_favourites(client)
    client.tv_set_favorite(channel_id, enabled)
    if not enabled:
        # A copy still waiting to upload must not bring it back.
        pending = _load_bookmarks(client)
        if pending.pop(channel_id, None) is not None:
            _save_bookmarks(client, pending)
    xbmcgui.Dialog().notification(
        "Kolo",
        "Added to Favourite Channels" if enabled else "Removed from Favourite Channels",
    )


def list_bookmarks(client, handle, base_url):
    """List the profile's favourite channels as the server holds them."""
    _upload_local_favourites(client)
    channels = _all_channels(client, favorites_only=True)
    if not channels:
        xbmcgui.Dialog().notification("Kolo", "You have no favourite TV channels.")
    guide = _on_now_by_channel(client, favorites_only=True) if channels else {}
    for channel in channels:
        _add_guide_channel(client, handle, base_url, channel, guide)
    xbmcplugin.setContent(handle, "files")
    # Never cache: favourites can change on another device.
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def _add_guide_channel(client, handle, base_url, channel, guide):
    entry = guide.get(str(channel.get("id"))) or {}
    if not channel.get("now") and entry.get("now"):
        channel = dict(channel, now=entry["now"])
    _add_channel(client, handle, base_url, channel, next_slot=entry.get("next"))


def show_channel_information(client, channel_id):
    tuned = _body(client.tv_tune(channel_id))
    program = tuned.get("program") or {}
    detail = {}
    if program.get("id"):
        try:
            detail = _body(client.tv_program(program["id"]))
        except Exception:
            pass
    on_now = {}
    try:
        result = _body(client.tv_on_now(channel_id, upcoming=1))
        entries = result.get("items") or []
        if entries:
            on_now = entries[0]
    except Exception:
        pass
    channel = on_now.get("channel") or {}
    current = on_now.get("now") or {}
    current_summary = current.get("summary") or {}
    next_slot = on_now.get("next") or {}
    next_program = next_slot.get("program") or {}
    next_summary = next_slot.get("summary") or {}
    season = current_summary.get("season_number", program.get("season_number"))
    episode = current_summary.get("episode_number", program.get("episode_number"))
    lines = [
        str(channel.get("name") or "Live TV"),
        ("Channel: %s" % channel.get("number")) if channel.get("number") else "",
        "",
        "NOW",
        str(current_summary.get("series_title") or current_summary.get("title")
            or program.get("title") or "No programme information"),
        str(detail.get("description") or current_summary.get("overview") or ""),
    ]
    if season is not None and episode is not None:
        try:
            lines.append("Episode: S%02dE%02d" % (int(season), int(episode)))
        except (TypeError, ValueError):
            pass
    lines.extend([
        "",
        "NEXT",
        str(next_summary.get("series_title") or next_summary.get("title")
            or next_program.get("title") or "Not available"),
    ])
    if next_program.get("start_at"):
        lines.append("Starts: %s" % next_program["start_at"])
    xbmcgui.Dialog().textviewer(
        "Channel information", "\n".join(line for line in lines if line is not None)
    )


def _playlist_channel(client, base_url, channel_id, mode):
    mode = str(mode or "queue").lower()
    url = _url(base_url, action="tv_play", channel_id=channel_id)
    if mode == "from_here":
        channels = _all_channels(client)
        ids = [str(entry.get("id")) for entry in channels if entry.get("id") is not None]
        if str(channel_id) not in ids:
            raise SiloError("The selected channel is not in the current channel list.")
        ids = ids[ids.index(str(channel_id)):]
        _json_rpc("Playlist.Clear", {"playlistid": 1})
        for item_id in ids:
            _json_rpc("Playlist.Add", {
                "playlistid": 1,
                "item": {"file": _url(base_url, action="tv_play", channel_id=item_id)},
            })
        _json_rpc("Player.Open", {"item": {"playlistid": 1, "position": 0}})
        return

    active = _json_rpc("Player.GetActivePlayers", {}) or []
    video_player = next(
        (entry for entry in active if entry.get("type") == "video"), None
    )
    if mode == "next" and video_player:
        current = _json_rpc("Player.GetItem", {
            "playerid": video_player["playerid"], "properties": ["file"]
        }) or {}
        playlist = _json_rpc("Playlist.GetItems", {
            "playlistid": 1, "properties": ["file"]
        }) or {}
        current_file = (current.get("item") or {}).get("file")
        position = 0
        for index, entry in enumerate(playlist.get("items") or []):
            if entry.get("file") == current_file:
                position = index + 1
                break
        _json_rpc("Playlist.Insert", {
            "playlistid": 1, "position": position, "item": {"file": url}
        })
        return

    _json_rpc("Playlist.Add", {"playlistid": 1, "item": {"file": url}})
    if not video_player:
        _json_rpc("Player.Open", {"item": {"playlistid": 1, "position": 0}})


def list_live_tv(client, handle, base_url):
    """Open Live TV directly as a flat channel list."""
    caps = _body(client.tv_capabilities())
    if caps.get("state") != "available" or not caps.get("allowed"):
        xbmcgui.Dialog().notification("Kolo", "Live TV is not available for this profile.")
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    supported_modes = set(caps.get("supported_modes") or [])
    if not supported_modes.intersection(("scheduled", "live")):
        xbmcgui.Dialog().notification("Kolo", "No TV channel modes are enabled on this Silo server.")
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    bookmarks_item = xbmcgui.ListItem(label="Favourite Channels")
    bookmarks_item.setArt({"icon": "DefaultFavourites.png"})
    xbmcplugin.addDirectoryItem(
        handle, _url(base_url, action="tv_bookmarks"), bookmarks_item, True
    )
    _upload_local_favourites(client)
    list_channels(client, handle, base_url)


def _description(now_line, overview=None, next_line=None):
    """Text for Kodi's description panel: what is on now, then what is next."""
    parts = [str(now_line or "No programme information")]
    if overview:
        parts.append(str(overview))
    if next_line:
        parts.append("Next: " + str(next_line))
    return "\n\n".join(parts)


def _programme_line(program, summary):
    """'Series  S01E02  -  Episode', or just the title; empty if unknown."""
    title = summary.get("series_title") or summary.get("title") or program.get("title")
    if not title:
        return ""
    line = str(title)
    season = summary.get("season_number", program.get("season_number"))
    episode = summary.get("episode_number", program.get("episode_number"))
    if season is not None and episode is not None:
        try:
            line += "  S%02dE%02d" % (int(season), int(episode))
        except (TypeError, ValueError):
            pass
    subtitle = summary.get("title") or program.get("subtitle")
    if subtitle and str(subtitle) != str(title):
        line += "  -  " + str(subtitle)
    return line


def _add_channel(client, handle, base_url, channel, favorites=False, next_slot=None):
    channel_id = channel.get("id")
    if not channel_id:
        return
    number = str(channel.get("number") or "").strip()
    name = str(channel.get("name") or "Unknown channel")
    label = ("%s  " % number if number else "") + name
    now = channel.get("now") or {}
    program = now.get("program") or {}
    summary = now.get("summary") or {}
    title = summary.get("series_title") or summary.get("title") or program.get("title")
    item = xbmcgui.ListItem(label=label)
    # A plugin channel is not a Kodi video-library title. Leave its media type
    # unset so it has no watched/unwatched state or video context actions.
    item.setProperty("IsPlayable", "true")
    item.setProperty("SupportsMarkWatched", "false")
    item.setProperty("SupportsMarkUnwatched", "false")
    item.setProperty("SupportsResetResumePoint", "false")
    item.setProperty("Kolo.TV.ChannelID", str(channel_id))
    item.setProperty("Kolo.TV.ChannelName", name)
    if number:
        item.setProperty("Kolo.TV.ChannelNumber", number)
    if channel.get("mode"):
        item.setProperty("Kolo.TV.ChannelMode", str(channel.get("mode")))
    if channel.get("group"):
        item.setProperty("Kolo.TV.ChannelGroup", str(channel.get("group")))
    if channel.get("callsign"):
        item.setProperty("Kolo.TV.ChannelCallsign", str(channel.get("callsign")))
    if channel.get("content_rating"):
        item.setProperty("Kolo.TV.ChannelRating", str(channel.get("content_rating")))
    if title:
        item.setProperty("Kolo.TV.NowTitle", str(title))
    program = now.get("program") or {}
    for key, value in (("Now", program), ("NowSummary", summary)):
        for field, field_value in value.items():
            if field_value is not None and field_value != "":
                try:
                    encoded = json.dumps(field_value, ensure_ascii=False, separators=(",", ":"), default=str) if isinstance(field_value, (dict, list)) else str(field_value)
                    item.setProperty("Kolo.TV.%s.%s" % (key, field), encoded)
                except Exception:
                    pass
    if program.get("start_at"):
        item.setProperty("Kolo.TV.NowStart", str(program["start_at"]))
    if program.get("end_at"):
        item.setProperty("Kolo.TV.NowEnd", str(program["end_at"]))
    if summary.get("overview"):
        item.setProperty("Kolo.TV.NowOverview", str(summary["overview"]))
    if summary.get("series_title"):
        item.setProperty("Kolo.TV.NowSeriesTitle", str(summary["series_title"]))
    if summary.get("season_number") is not None:
        item.setProperty("Kolo.TV.NowSeason", str(summary["season_number"]))
    if summary.get("episode_number") is not None:
        item.setProperty("Kolo.TV.NowEpisode", str(summary["episode_number"]))
    current_season = program.get("season_number", summary.get("season_number"))
    current_episode = program.get("episode_number", summary.get("episode_number"))
    if current_season is not None:
        item.setProperty("Kolo.TV.ProgramSeason", str(current_season))
    if current_episode is not None:
        item.setProperty("Kolo.TV.ProgramEpisode", str(current_episode))
    if summary.get("series_title") or program.get("title"):
        item.setProperty("Kolo.TV.ProgramSeriesTitle", str(summary.get("series_title") or program.get("title")))
    art = {}
    logo = channel.get("logo_url") or channel.get("logo")
    if logo:
        logo = client.abs_url(logo)
        art["thumb"] = logo
        art["icon"] = logo
        art["clearlogo"] = logo
    poster = summary.get("poster_url")
    backdrop = summary.get("backdrop_url")
    if poster:
        art["poster"] = client.abs_url(poster)
    if backdrop:
        art["fanart"] = client.abs_url(backdrop)
        art["landscape"] = client.abs_url(backdrop)
    program_image = program.get("image_url")
    if program_image:
        art.setdefault("landscape", client.abs_url(program_image))
    if art:
        item.setArt(art)
    if next_slot:
        next_program = next_slot.get("program") or {}
        next_summary = next_slot.get("summary") or {}
        next_title = next_summary.get("series_title") or next_summary.get("title") or next_program.get("title")
        if next_title:
            next_season = next_program.get("season_number", next_summary.get("season_number"))
            next_episode = next_program.get("episode_number", next_summary.get("episode_number"))
            next_episode_title = next_summary.get("title") or next_program.get("subtitle") or ""
            next_label = str(next_title)
            if next_season is not None and next_episode is not None:
                try:
                    next_label += "  S%02dE%02d" % (int(next_season), int(next_episode))
                except (TypeError, ValueError):
                    pass
            if next_episode_title and next_episode_title != next_title:
                next_label += "  -  " + str(next_episode_title)
            item.setProperty("Kolo.TV.NextTitle", next_label)
            item.setProperty("Kolo.TV.NextProgramTitle", next_label)
            item.setProperty("Kolo.TV.NextProgramLabel", next_label)
            if next_season is not None:
                item.setProperty("Kolo.TV.NextProgramSeason", str(next_season))
            if next_episode is not None:
                item.setProperty("Kolo.TV.NextProgramEpisode", str(next_episode))
            if next_episode_title:
                item.setProperty("Kolo.TV.NextProgramEpisodeTitle", str(next_episode_title))
        if next_program.get("start_at"):
            item.setProperty("Kolo.TV.NextStart", str(next_program["start_at"]))
            item.setProperty("Kolo.TV.NextProgramStart", str(next_program["start_at"]))
        for field, value in next_summary.items():
            if value is not None and value != "":
                try:
                    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str) if isinstance(value, (dict, list)) else str(value)
                    item.setProperty("Kolo.TV.NextSummary.%s" % field, encoded)
                except Exception:
                    pass
    next_slot = next_slot or {}
    tag = item.getVideoInfoTag()
    tag.setPlot(_description(
        _programme_line(program, summary),
        summary.get("overview") or program.get("description"),
        _programme_line(next_slot.get("program") or {}, next_slot.get("summary") or {}),
    ))
    # Kodi saves a bookmark against the channel URL and offers to resume it.
    # It leaves items alone that already have a resume point, and one at zero
    # is never offered. Set this on listed channels only: on the resolved
    # stream any resume point makes Kodi force a resume.
    tag.setResumePoint(0.0, 1.0)
    # Likewise, a supplied play count wins over Kodi's stored watched state.
    tag.setPlaycount(0)
    # Kodi remembers the codec, resolution and runtime of whatever last played
    # from this URL, and loads them unless the item brings its own. An empty
    # video stream shows none of them.
    tag.addVideoStream(xbmc.VideoStreamDetail())
    _add_channel_context_menu(client, item, base_url, channel)
    xbmcplugin.addDirectoryItem(
        handle,
        _url(base_url, action="tv_play", channel_id=channel_id),
        item,
        False,
    )


def list_channels(client, handle, base_url, favorites=False, group=None, cursor=None):
    data = _body(client.tv_channels(
        cursor=cursor, favorites_only=favorites, group=group
    ))
    items = data.get("items") or []
    guide = _on_now_by_channel(client, favorites) if items else {}
    for channel in items:
        _add_guide_channel(client, handle, base_url, channel, guide)
    page = data.get("page") or {}
    next_cursor = page.get("next_cursor") if page.get("has_more") else None
    if next_cursor:
        item = xbmcgui.ListItem(label="Next page")
        xbmcplugin.addDirectoryItem(
            handle,
            _url(base_url, action="tv_channels", favorites="1" if favorites else "0",
                 group=group or "", cursor=next_cursor),
            item,
            True,
        )
    xbmcplugin.setContent(handle, "files")
    xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def list_groups(client, handle, base_url):
    data = _body(client._json("GET", "/api/v2/tv/groups", params={"limit": 100}) or {})
    for group in data.get("items") or []:
        name = str(group.get("name") or group.get("title") or "Group")
        item = xbmcgui.ListItem(label=name)
        xbmcplugin.addDirectoryItem(
            handle, _url(base_url, action="tv_channels", group=name), item, True
        )
    xbmcplugin.setContent(handle, "files")
    xbmcplugin.endOfDirectory(handle)


def list_on_now(client, handle, base_url):
    data = _body(client._json(
        "GET", "/api/v2/tv/on-now", params={"mode": "live", "limit": 50, "upcoming": 1}
    ) or {})
    for entry in data.get("items") or []:
        channel = entry.get("channel") or {}
        channel["now"] = entry.get("now") or {}
        _add_channel(client, handle, base_url, channel, next_slot=entry.get("next"))
    xbmcplugin.setContent(handle, "files")
    xbmcplugin.endOfDirectory(handle)


def play_live_channel(client, handle, channel_id, tuned=None, on_resolved=None):
    channel_id = str(channel_id or "").strip()
    if not channel_id:
        raise SiloError("No TV channel was selected.")

    tuned = _body(tuned if tuned is not None else client.tv_tune(channel_id))
    if tuned.get("status") != "session_required":
        raise SiloError(
            "This channel is not currently available as a live stream."
        )

    player_instance_id = "kolo-" + uuid.uuid4().hex
    attempt_id = uuid.uuid4().hex
    session = _body(client.tv_start_session(
        channel_id, player_instance_id, attempt_id,
        max_timeshift_window_seconds=300,
    ))
    session_id = session.get("id")
    if not session_id:
        raise SiloError("Silo did not return a live TV session.")

    try:
        deadline = time.time() + 35
        while time.time() < deadline:
            state = str(session.get("state") or "").lower()
            if state == "ready":
                break
            if state == "ended":
                reason = session.get("end_reason") or "unknown"
                refusal = session.get("refusal") or {}
                raise SiloError(
                    "Silo could not start this channel (%s%s)." %
                    (reason, (": " + str(refusal.get("code"))) if refusal.get("code") else "")
                )
            xbmc.sleep(1000)
            session = _body(client.tv_get_session(session_id))
        else:
            raise SiloError("The live channel did not become ready in time.")

        master_url = session.get("master_url")
        if not master_url:
            raise SiloError("Silo did not provide a live stream URL.")
        stream_url = client.abs_url(master_url)
        list_item = xbmcgui.ListItem(path=stream_url)

        # Silo's live-session master_url is an HLS manifest. Tell Kodi the
        # manifest type up front and skip its HTTP HEAD content probe. Do not
        # select inputstream.adaptive: Kodi's built-in FFmpeg HLS demuxer
        # remains responsible for opening this stream.
        list_item.setMimeType("application/vnd.apple.mpegurl")
        list_item.setContentLookup(False)
        list_item.setProperty("Kolo.TV.IsLive", "true")
        list_item.setProperty("Kolo.TV.StreamType", "hls")
        list_item.setProperty("IsPlayable", "true")
        list_item.setProperty("OverrideInfotag", "true")
        list_item.setProperty("SupportsMarkWatched", "false")
        list_item.setProperty("SupportsMarkUnwatched", "false")
        list_item.setProperty("SupportsResetResumePoint", "false")
        list_item.setProperty("Kolo.TV.ChannelID", channel_id)
        program = tuned.get("program") or {}
        program_detail = {}
        if program.get("id"):
            try:
                program_detail = _body(client.tv_program(program["id"]))
            except Exception as exc:
                log("Unable to retrieve live TV programme details: %s" % exc, xbmc.LOGDEBUG)

        on_now_item = {}
        try:
            on_now_data = _body(client.tv_on_now(channel_id, upcoming=1))
            on_now_items = on_now_data.get("items") or []
            if on_now_items:
                on_now_item = on_now_items[0]
        except Exception as exc:
            log("Unable to retrieve live TV channel context: %s" % exc, xbmc.LOGDEBUG)
        channel = on_now_item.get("channel") or {}
        next_slot = on_now_item.get("next") or {}
        next_program = next_slot.get("program") or {}
        next_summary = next_slot.get("summary") or {}
        channel_name = str(channel.get("name") or "Live TV")
        list_item.setProperty("Kolo.TV.ChannelName", channel_name)
        list_item.setProperty("StationName", channel_name)

        tag = list_item.getVideoInfoTag()
        try:
            tag.setMediaType("")
            tag.setTitle(str(program_detail.get("subtitle") or program_detail.get("title") or program.get("subtitle") or program.get("title") or channel_name))
            # Episode identifiers are exposed below as Kolo.TV properties.
            # Avoid native episode identity on a live stream: Kodi 21 may
            # otherwise offer watched/unwatched library actions.
            now_slot = on_now_item.get("now") or {}
            now_line = _programme_line(
                now_slot.get("program") or program, now_slot.get("summary") or {}
            )
            tag.setPlot(_description(
                now_line,
                program_detail.get("description"),
                _programme_line(next_program, next_summary),
            ))
            if now_line:
                tag.setPlotOutline(now_line)
            if program_detail.get("categories"):
                tag.setGenres([str(value) for value in program_detail["categories"] if value])
            if program_detail.get("rating"):
                tag.setMpaa(str(program_detail["rating"]))
            if program_detail.get("year"):
                tag.setYear(int(program_detail["year"]))
            if program_detail.get("star_rating"):
                star_rating = str(program_detail["star_rating"]).split("/", 1)[0].strip()
                tag.setRating(float(star_rating), 0, "guide", True)
            if program_detail.get("start_at"):
                tag.setFirstAired(str(program_detail["start_at"])[:10])
        except Exception:
            pass

        # Original-language support was added to Kodi's Python InfoTagVideo
        # after the add-on's Kodi 21 baseline. Keep the raw language property
        # above for older Kodi versions and use the native setter when present.
        if program_detail.get("language"):
            try:
                tag.setOriginalLanguage(str(program_detail["language"]))
            except Exception:
                pass

        directors = []
        writers = []
        for credit in program_detail.get("credits") or []:
            if not isinstance(credit, dict) or not credit.get("name"):
                continue
            role = str(credit.get("role") or "").lower()
            name = str(credit["name"])
            if role == "director":
                directors.append(name)
            elif role in ("writer", "adapter"):
                writers.append(name)
        try:
            if directors:
                tag.setDirectors(directors)
            if writers:
                tag.setWriters(writers)
        except Exception:
            pass

        for key, value in program.items():
            if value is not None and value != "":
                try:
                    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str) if isinstance(value, (dict, list)) else str(value)
                    list_item.setProperty("Kolo.TV.ProgramSchedule.%s" % key, encoded)
                except Exception:
                    pass
        for key, value in (
            ("ProgramSeriesTitle", program_detail.get("title") or program.get("title")),
            ("ProgramSeason", program_detail.get("season_number", program.get("season_number"))),
            ("ProgramEpisode", program_detail.get("episode_number", program.get("episode_number"))),
        ):
            if value is not None and value != "":
                list_item.setProperty("Kolo.TV." + key, str(value))
        for key, value in program_detail.items():
            if value is not None and value != "":
                try:
                    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str) if isinstance(value, (dict, list)) else str(value)
                    list_item.setProperty("Kolo.TV.Program.%s" % key, encoded)
                except Exception:
                    pass
        for prefix, values in (("Channel", channel), ("NextProgram", next_program), ("NextSummary", next_summary)):
            for key, value in values.items():
                if value is not None and value != "":
                    try:
                        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str) if isinstance(value, (dict, list)) else str(value)
                        list_item.setProperty("Kolo.TV.%s.%s" % (prefix, key), encoded)
                    except Exception:
                        pass
        if next_program or next_summary:
            next_series = next_summary.get("series_title") or next_program.get("title") or next_summary.get("title") or ""
            next_episode_title = next_summary.get("title") or next_program.get("subtitle") or ""
            next_season = next_program.get("season_number", next_summary.get("season_number"))
            next_episode = next_program.get("episode_number", next_summary.get("episode_number"))
            next_label = str(next_series or "Next programme")
            if next_season is not None and next_episode is not None:
                try:
                    next_label += "  S%02dE%02d" % (int(next_season), int(next_episode))
                except (TypeError, ValueError):
                    pass
            if next_episode_title and next_episode_title != next_series:
                next_label += "  -  " + str(next_episode_title)
            list_item.setProperty("Kolo.TV.NextProgramTitle", next_label)
            list_item.setProperty("Kolo.TV.NextProgramLabel", next_label)
            try:
                list_item.setLabel2("Next: " + next_label)
            except Exception:
                pass
            if next_series:
                list_item.setProperty("Kolo.TV.NextProgramSeriesTitle", str(next_series))
            if next_season is not None:
                list_item.setProperty("Kolo.TV.NextProgramSeason", str(next_season))
            if next_episode is not None:
                list_item.setProperty("Kolo.TV.NextProgramEpisode", str(next_episode))
            if next_episode_title:
                list_item.setProperty("Kolo.TV.NextProgramEpisodeTitle", str(next_episode_title))
        if channel.get("logo_url"):
            logo_url = client.abs_url(channel["logo_url"])
            list_item.setArt({"thumb": logo_url, "icon": logo_url, "clearlogo": logo_url})
        if program_detail.get("image_url"):
            image_url = client.abs_url(program_detail["image_url"])
            list_item.setArt({"landscape": image_url})
        ownership = StreamOwnership()
        ownership.add(stream_url)
        list_item.setProperty(ownership.PROPERTY, ownership.token)
        xbmcplugin.setResolvedUrl(handle, True, list_item)
        if on_resolved:
            on_resolved()
        heartbeat_failures = 0

        monitor = xbmc.Monitor()
        player = xbmc.Player()
        # Keep the plugin invocation alive for the duration of playback so the
        # session receives its required heartbeat and is explicitly released.
        started = False
        startup_deadline = time.time() + 45
        next_heartbeat = 0.0
        heartbeat_interval = max(
            5, int(session.get("heartbeat_interval_seconds") or 15)
        )
        while not monitor.abortRequested():
            if ownership.taken_over(player):
                break
            if player.isPlaying():
                started = True
                now = time.time()
                if now >= next_heartbeat:
                    paused = False
                    try:
                        paused = bool(player.isPlayingVideo()) and bool(
                            xbmc.getCondVisibility("Player.Paused")
                        )
                    except Exception:
                        pass
                    try:
                        current = _body(client.tv_heartbeat(session_id, paused))
                    except SiloError as exc:
                        heartbeat_failures += 1
                        gone = getattr(exc, "status", None) in (404, 410)
                        if gone or heartbeat_failures >= 4:
                            log("Silo live TV heartbeat failed: %s" % exc, xbmc.LOGWARNING)
                            player.stop()
                            raise
                        log("Silo live TV heartbeat failed; retrying: %s" % exc, xbmc.LOGDEBUG)
                        next_heartbeat = now + 3
                    else:
                        heartbeat_failures = 0
                        if current.get("state") == "ended":
                            reason = current.get("end_reason") or "interrupted"
                            log("Silo live TV session ended: %s" % reason, xbmc.LOGWARNING)
                            player.stop()
                            break
                        heartbeat_interval = max(
                            5, int(current.get("heartbeat_interval_seconds") or heartbeat_interval)
                        )
                        next_heartbeat = now + heartbeat_interval
            elif started:
                break
            elif time.time() >= startup_deadline:
                raise SiloError("Kodi did not start the live TV stream.")
            xbmc.sleep(500)
    finally:
        try:
            client.tv_stop_session(session_id)
        except Exception as exc:
            log("Unable to stop Silo live TV session %s: %s" % (session_id, exc), xbmc.LOGWARNING)
