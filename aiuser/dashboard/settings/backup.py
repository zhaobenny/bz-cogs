"""Owner-only, whole-cog backups for Red's JSON driver."""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from pathlib import Path

from redbot.core._drivers.json import JsonDriver

from aiuser.config.backup import remove_codex_oauth

BACKUP_ACTIONS = ("export_config", "preview_config", "restore_config")
_SIGNING_KEY = secrets.token_bytes(32)
_DEPTH = {"GLOBAL": 0, "GUILD": 1, "TEXTCHANNEL": 1, "ROLE": 1, "MEMBER": 2, "USER": 1}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _records(group, depth, path=()):
    if not isinstance(group, dict):
        raise TypeError
    if not depth:
        yield path, group
        return
    for key, child in group.items():
        if not key.isascii() or not key.isdigit() or not 0 < int(key) < 2**64:
            raise ValueError
        yield from _records(child, depth - 1, (*path, key))


def backups_supported(config):
    return isinstance(config._driver, JsonDriver)


def has_saved_settings(config):
    """Check for an exportable setting without serializing the whole backup."""
    driver = config._driver
    if not backups_supported(config):
        return False
    defaults = config.defaults
    data = driver.data.get(str(config.unique_identifier), {})
    return any(
        key in defaults[scope]
        for scope, group in data.items()
        if scope in defaults and scope in _DEPTH
        for _, record in _records(group, _DEPTH[scope])
        for key in record
        if key != "codex_oauth"
    )


def _settings(data, defaults, *, validate=False):
    settings = {}
    for scope, group in data.items():
        for path, record in _records(group, _DEPTH[scope]):
            for key, value in record.items():
                registered = defaults.get(scope, {})
                default = registered.get(key)
                # Settings that older AIUser versions left behind are kept as they are.
                if (
                    validate
                    and key in registered
                    and (value is not None or default is not None)
                ):
                    if default is None:
                        default = defaults["GUILD"].get(key)
                    if default is None:
                        default = 0 if key == "custom_model_tokens_limit" else ""
                    expected = type(default)
                    if expected in (int, float):
                        if type(value) not in (int, float):
                            raise ValueError
                    elif not isinstance(value, expected):
                        raise ValueError
                    if key in {"presets", "parameters", "weights"} and not isinstance(
                        json.loads(value, object_pairs_hook=_unique), dict
                    ):
                        raise ValueError
                    if key in {"optin", "optout"} and any(
                        type(user_id) is not int for user_id in value
                    ):
                        raise ValueError
                settings[scope, path, key] = json.dumps(
                    value, sort_keys=True, allow_nan=False
                )
    return settings


def _prepare(current, raw, uid, defaults, user_id, expires):
    if set(current) - {uid}:
        raise ValueError
    before = json.loads(json.dumps(current))
    remove_codex_oauth(before)
    old = _settings(before.get(uid, {}), defaults)
    has_current = any(key in defaults.get(scope, {}) for scope, _, key in old)
    if raw is None:
        if not has_current:
            return {"error": "There are no saved settings to back up yet."}, None
        return {"backup": json.dumps(before, indent=2)}, None

    after = json.loads(raw, object_pairs_hook=_unique)
    remove_codex_oauth(after)
    if (
        not isinstance(after, dict)
        or set(after) != {uid}
        or not isinstance(after[uid], dict)
    ):
        raise ValueError
    new = _settings(after[uid], defaults, validate=True)
    if not any(key in defaults.get(scope, {}) for scope, _, key in new):
        raise ValueError
    changes = {}
    places = {}
    for key in old.keys() | new.keys():
        if old.get(key) == new.get(key):
            continue
        counts = changes.setdefault(key[0], {"added": 0, "removed": 0, "changed": 0})
        kind = "added" if key not in old else "removed" if key not in new else "changed"
        counts[kind] += 1
        places.setdefault(key[0], set()).add(key[1])
    for scope, found in places.items():
        changes[scope]["places"] = len(found)

    current_guilds = before.get(uid, {}).get("GUILD", {})
    new_auto_opt_ins = sum(
        1
        for guild_id, settings in after[uid].get("GUILD", {}).items()
        if settings.get("optin_by_default")
        and not current_guilds.get(guild_id, {}).get("optin_by_default")
    )
    old_opt_outs, new_opt_outs = (
        set(data.get(uid, {}).get("GLOBAL", {}).get("optout") or ())
        for data in (before, after)
    )

    payload = json.dumps(
        [user_id, expires, current, after], sort_keys=True, allow_nan=False
    )
    token = hmac.new(_SIGNING_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return {
        "changes": changes,
        "has_current": has_current,
        "new_auto_opt_ins": new_auto_opt_ins,
        "lost_opt_outs": len(old_opt_outs - new_opt_outs),
        "token": token,
        "expires": expires,
    }, after


def _stage(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(json.dumps(data, allow_nan=False).encode())
            file.flush()
            os.fsync(file.fileno())
        except Exception:
            temp.unlink(missing_ok=True)
            raise
    return temp


async def handle_backup(cog, user_id, form):
    config = cog.config
    driver = config._driver
    if not backups_supported(config):
        return {"error": "Backups only work with Red's JSON storage backend."}
    action = form["action"]
    try:
        restore = action == "restore_config"
        expires = int(form["expires"]) if restore else int(time.time()) + 600
        raw = None if action == "export_config" else "".join(form.getlist("backup"))
        # Serialize with Red's own writes. Replace the file before publishing the
        # new datastore so a failed write leaves the running bot unchanged.
        # Members' opt-in and opt-out choices are cached, so they wait as well.
        async with cog.services.consent.paused(), driver._lock:
            result, after = await asyncio.to_thread(
                _prepare,
                driver.data,
                raw,
                str(config.unique_identifier),
                config.defaults,
                user_id,
                expires,
            )
            if not restore:
                return result
            if (
                form.get("confirm") != "RESTORE"
                or expires < time.time()
                or not hmac.compare_digest(result["token"], form.get("token", ""))
                or not result["changes"]
            ):
                return {
                    "error": "Settings changed or the preview expired. Choose the file again."
                }
            temp = await asyncio.to_thread(_stage, driver.data_path, after)
            try:
                # No cancellation point between the disk and memory updates.
                os.replace(temp, driver.data_path)
                # Writers waiting for the lock already hold this dict, so keep it.
                driver.data.clear()
                driver.data.update(after)
            finally:
                temp.unlink(missing_ok=True)
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return {
            "error": (
                "That file is not a valid AIUser backup. "
                "Nothing changed. Choose another file."
            )
        }
    except OSError:
        return {
            "error": (
                "Could not write the settings file, so nothing changed. "
                "Check the bot's disk space and file permissions, then try again."
            )
        }
    try:
        await cog._refresh_cached_guild_options()
    except Exception:  # noqa: BLE001 - report committed restore without exposing cache errors
        return {
            "restored": True,
            "warning": "The cache did not refresh. Restart the bot now.",
        }
    return {"restored": True}
