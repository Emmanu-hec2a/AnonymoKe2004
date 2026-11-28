"""Ephemeral foreground presence; typing stays conversation-scoped. No last-seen history."""

import logging
import threading
import time
from functools import lru_cache

import redis
from apps.matching.services import participant_match
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache

_lock = threading.Lock()


@lru_cache(maxsize=4)
def _redis(url):
    return redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)


def _keys(match, profile):
    return f"chat:presence:{match.pk}:{profile.pk}", f"chat:typing:{match.pk}:{profile.pk}"


def _state(match, profile, session=None, *, active=True, typing=False):
    now = time.time()
    keys = (
        _keys(match, profile)
        if match
        else (f"app:presence:{profile.pk}", f"app:presence-unused:{profile.pk}")
    )
    try:
        if settings.CACHES["default"]["BACKEND"].endswith("LocMemCache"):
            with _lock:
                records = []
                for index, key in enumerate(keys):
                    values = {k: v for k, v in cache.get(key, {}).items() if v > now}
                    if session is not None:
                        values.pop(session, None)
                        if active and (index == 0 or typing):
                            values[session] = now + (45 if index == 0 else 6)
                        values = dict(sorted(values.items(), key=lambda item: item[1])[-8:])
                    cache.set(key, values, 50)
                    records.append(max(values.values(), default=0))
        else:
            client = _redis(settings.CACHES["default"]["LOCATION"])
            pipeline = client.pipeline(transaction=True)
            for index, key in enumerate(keys):
                pipeline.zremrangebyscore(key, "-inf", now)
                if session is not None:
                    pipeline.zrem(key, session)
                    if active and (index == 0 or typing):
                        pipeline.zadd(key, {session: now + (45 if index == 0 else 6)})
                    pipeline.zremrangebyrank(key, 0, -9)
                pipeline.expire(key, 50)
                pipeline.zrange(key, -1, -1, withscores=True)
            pipeline.execute()
            # Read separately: mutation command counts vary with typing state.
            records = [
                max((score for _, score in client.zrange(key, -1, -1, withscores=True)), default=0)
                for key in keys
            ]
        return {
            "active": records[0] > now,
            "typing": records[0] > now and records[1] > now,
            "active_ttl": max(0, int(records[0] - now)),
            "typing_ttl": max(0, int(records[1] - now)),
        }
    except (redis.RedisError, OSError):
        return {"active": None, "typing": False, "active_ttl": 0, "typing_ttl": 0}


def peer_activity(profile, match_id):
    match = participant_match(profile, match_id)
    other = match.profile_b if match.profile_a_id == profile.pk else match.profile_a
    room = _state(match, other)
    app = _state(None, other)
    if app["active"] or room["active"]:
        room["active"] = True
        room["active_ttl"] = max(app["active_ttl"], room["active_ttl"])
    elif app["active"] is None or room["active"] is None:
        room["active"] = None
    return room


def update_activity(profile, match_id, session, *, active, typing):
    match = participant_match(profile, match_id)
    _state(match, profile, session, active=active, typing=typing)
    layer = get_channel_layer()
    if layer:
        try:
            async_to_sync(layer.group_send)(f"match-{match_id}", {"type": "chat.activity"})
        except Exception:  # noqa: BLE001 - activity never prevents messaging
            logging.getLogger("anonymoke.chat").debug("chat_activity_realtime_unavailable")
    return peer_activity(profile, match_id)


def update_app_presence(profile, session, *, active):
    previous = _state(None, profile)
    state = _state(None, profile, session, active=active)
    # Only chats currently watching this profile subscribe to this group.
    # Refresh the lease on heartbeats as well as on transitions.
    layer = get_channel_layer()
    if layer and (active or previous["active"] != state["active"]):
        try:
            async_to_sync(layer.group_send)(f"presence-{profile.pk}", {"type": "chat.activity"})
        except Exception:  # noqa: BLE001 - presence must not block app usage
            logging.getLogger("anonymoke.chat").debug("app_presence_realtime_unavailable")
    return state
