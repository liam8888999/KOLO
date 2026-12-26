# -*- coding: utf-8 -*-
"""Silo Live TV browsing and live-session playback for Kodi."""
from __future__ import absolute_import

import time
import uuid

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


def list_live_tv(client, handle, base_url):
    caps = _body(client.tv_capabilities())
    if caps.get("state") != "available" or not caps.get("allowed"):
        xbmcgui.Dialog().notification("Kolo", "Live TV is not available for this profile.")
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    if "live" not in (caps.get("supported_modes") or []):
        xbmcgui.Dialog().notification("Kolo", "Live channels are not enabled on this Silo server.")
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    rows = [
        ("All Channels", {"action": "tv_channels"}),
        ("Favourites", {"action": "tv_channels", "favorites": "1"}),
        ("Groups", {"action": "tv_groups"}),
        ("On Now", {"action": "tv_on_now"}),
    ]
    for label, params in rows:
        item = xbmcgui.ListItem(label=label)
        item.setArt({"icon": "DefaultTVShows.png", "thumb": "DefaultTVShows.png"})
        xbmcplugin.addDirectoryItem(handle, _url(base_url, **params), item, True)
    xbmcplugin.setContent(handle, "files")
    xbmcplugin.endOfDirectory(handle)


def _add_channel(handle, base_url, channel, favorites=False):
    channel_id = channel.get("id")
    if not channel_id:
        return
    number = str(channel.get("number") or "").strip()
    name = str(channel.get("name") or "Unknown channel")
    label = ("%s  " % number if number else "") + name
    now = channel.get("now") or {}
    program = now.get("program") or {}
    title = program.get("title") or (now.get("summary") or {}).get("title")
    if title:
        label += "  -  " + str(title)
    item = xbmcgui.ListItem(label=label)
    item.setInfo("video", {
        "title": name,
        "mediatype": "video",
        "plot": ("Now: " + str(title)) if title else "",
    })
    art = {}
    logo = channel.get("logo_url") or channel.get("logo")
    if logo:
        art["thumb"] = logo
        art["icon"] = logo
    if art:
        item.setArt(art)
    item.setProperty("IsPlayable", "true")
    item.setProperty("Kolo.TV.ChannelID", str(channel_id))
    xbmcplugin.addDirectoryItem(
        handle,
        _url(base_url, action="tv_play", channel_id=channel_id),
        item,
        False,
    )


def list_channels(client, handle, base_url, favorites=False, group=None, cursor=None):
    params = {"mode": "live", "favorites_only": favorites}
    if group:
        params["group"] = group
    data = _body(client.tv_channels(
        cursor=cursor, mode="live", favorites_only=favorites, group=group
    ))
    items = data.get("items") or []
    for channel in items:
        _add_channel(handle, base_url, channel, favorites)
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
    xbmcplugin.setContent(handle, "videos")
    xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_LABEL)
    xbmcplugin.endOfDirectory(handle)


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
        "GET", "/api/v2/tv/on-now", params={"mode": "live", "limit": 50}
    ) or {})
    for entry in data.get("items") or []:
        channel = entry.get("channel") or {}
        channel["now"] = entry.get("now") or {}
        _add_channel(handle, base_url, channel)
    xbmcplugin.setContent(handle, "videos")
    xbmcplugin.endOfDirectory(handle)


def play_live_channel(client, handle, channel_id):
    channel_id = str(channel_id or "").strip()
    if not channel_id:
        raise SiloError("No TV channel was selected.")

    tuned = _body(client.tv_tune(channel_id))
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
        list_item.setProperty("IsPlayable", "true")
        list_item.setInfo("video", {"title": "Live TV"})
        xbmcplugin.setResolvedUrl(handle, True, list_item)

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
                    current = _body(client.tv_heartbeat(session_id, paused))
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
