"""One appliance-local FF1 controller. Only ff-cli handles signed device commands."""

import asyncio
import ipaddress
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from . import operations
from .config import get_settings

lock = asyncio.Lock()
_pairing: asyncio.Task | None = None
_pair_error = ""
_lan = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def root() -> Path:
    path = get_settings().ff1_root
    if not path:
        raise ValueError(
            "Use the Curio appliance or configure RESOLVER_FF1_ROOT and install ff-cli and ffprobe"
        )
    return Path(path)


async def _start(*args):
    return await asyncio.create_subprocess_exec(
        *args,
        cwd=root(),
        env={
            "HOME": str(root()),
            "XDG_CONFIG_HOME": str(root()),
            "PATH": os.environ["PATH"],
            "NO_COLOR": "1",
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _stop(proc):
    if proc.returncode is None:
        proc.kill()
        await proc.wait()


async def _run(*args):
    proc = await _start(*args)
    try:
        output, error = await asyncio.wait_for(proc.communicate(), 25)
    except TimeoutError:
        raise ValueError(f"{args[0]} timed out; check ff1_status before retrying") from None
    finally:
        await _stop(proc)
    if proc.returncode:
        raise ValueError(error.decode(errors="replace").strip()[-600:] or f"{args[0]} failed")
    return output


async def _finish_pairing(proc, directory):
    global _pair_error
    try:
        _, error = await asyncio.wait_for(proc.communicate(), 630)
        if proc.returncode == 0:
            (directory / "paired").touch(mode=0o600)
        else:
            _pair_error = "Owner declined" if b"declined" in error else "Pairing did not complete"
    except (TimeoutError, OSError):
        _pair_error = "Pairing timed out or could not be saved"
    finally:
        await _stop(proc)


async def close():
    if _pairing and not _pairing.done():
        _pairing.cancel()
        await asyncio.gather(_pairing, return_exceptions=True)


def state():
    if _pairing and not _pairing.done():
        return "awaiting_approval"
    directory = root()
    cli = directory / "ff-cli"
    controllers = cli / "controllers"
    # Never overwrite an enrolled controller after an interrupted pairing or
    # partial restore. ff-cli owns the controller contents and validates them.
    if not (directory / "paired").is_file():
        if not any(controllers.glob("*.json")):
            return "unpaired"
    else:
        try:
            config = json.loads((cli / "config.json").read_text())
            device = config["ff1Devices"]["devices"][0]
            device_id = device["id"]
            if (
                re.fullmatch(r"FF1-[A-Z0-9]{8}", device_id)
                and device["host"]
                and config["playlist"]["privateKey"]
                and (controllers / f"{device_id}.json").stat().st_size
            ):
                return "paired"
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    raise ValueError(
        "Incomplete FF1 pairing. Stop the resolver and restore the full FF1 directory, "
        "or revoke Curio and move the directory aside before pairing again."
    )


async def pair(device_id: str, address: str):
    global _pairing, _pair_error
    async with lock:
        current = state()
        if current != "unpaired":
            return {"state": current}
        if not re.fullmatch(r"FF1-[A-Z0-9]{8}", device_id):
            raise ValueError("Use the FF1-XXXXXXXX device ID from Device Information")
        ip = ipaddress.IPv4Address(address)
        if not any(ip in network for network in _lan):
            raise ValueError("Use the FF1's private LAN IPv4 address")
        directory = root()
        directory.mkdir(mode=0o700, exist_ok=True)
        config = directory / "ff-cli" / "config.json"
        config.parent.mkdir(mode=0o700, exist_ok=True)
        device = {"id": device_id, "name": device_id, "host": f"http://{ip}:1111"}
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as f:
            json.dump(
                {
                    "ff1Devices": {"devices": [device]},
                    "playlist": {"privateKey": secrets.token_hex(32), "role": "agent"},
                },
                f,
            )
        os.replace(f.name, config)
        _pair_error = ""
        proc = await _start(
            "ff-cli", "device", "pair", device_id, "--label", "Curio", "--timeout", "600"
        )
        try:
            async with asyncio.timeout(25):
                while line := await proc.stdout.readline():
                    link = line.decode(errors="replace").strip()
                    if link.startswith("https://link.feralfile.com/controller#"):
                        fields = parse_qs(urlsplit(link).fragment)
                        code = fields.get("c", [""])[0]
                        if fields.get("d") == [device_id] and code.startswith("ff1-ctl:1|"):
                            _pairing = asyncio.create_task(_finish_pairing(proc, directory))
                            return {
                                "state": "awaiting_approval",
                                "device_id": device_id,
                                "approval_url": link,
                                "code": code,
                                "expires_in_seconds": 600,
                            }
            raise ValueError(
                "No secure pairing request. Check the device ID, LAN IP, firmware and internet connection"
            )
        except BaseException:
            await _stop(proc)
            raise


async def command(action, *args):
    if state() != "paired":
        raise ValueError("Check ff1_status and complete ff1_pair first")
    return json.loads(await _run("ff-cli", "device", action, *args, "--json"))


async def check_version(client):
    root().mkdir(mode=0o700, exist_ok=True)
    installed = (await _run("ff-cli", "--version")).decode().strip()
    try:
        response = await client.get("https://registry.npmjs.org/@feralfile%2fcli/latest", timeout=5)
        response.raise_for_status()
        latest = response.json()["version"]
        newer = tuple(map(int, latest.split("."))) > tuple(map(int, installed.split(".")))
    except (httpx.HTTPError, ValueError, KeyError):
        return {"installed": installed, "update_available": None, "error": "Could not check npm"}
    return {"installed": installed, "latest": latest, "update_available": newer}


async def status():
    current = state()
    if current != "paired":
        return {"state": current, "error": _pair_error or None}
    result = await command("status")
    device = result["deviceStatus"]
    player = result.get("playerStatus") or {}
    runtime = player.get("runtime") or {}
    playlist = player.get("playlist") or {}
    return {
        "state": "paired",
        "device_id": result["deviceId"],
        "rotation": device.get("screenRotation"),
        "volume": device.get("volume"),
        "muted": device.get("isMuted"),
        "sleeping": runtime.get("sleeping"),
        "title": playlist.get("title"),
        "playlist_id": playlist.get("id"),
        "index": player.get("index"),
        "renderer": runtime.get("renderer"),
        "presented": bool(
            runtime.get("presented")
            and runtime.get("presented") == runtime.get("selected")
            and runtime.get("renderer") == "presented"
        ),
        "error": player.get("error") or (runtime.get("selected") or {}).get("error"),
    }


async def _orientation(record):
    settings = get_settings()
    if not (record.get("media_type") or "").startswith(("image/", "video/")):
        return None
    # Probe only Curio's own route, never a caller-supplied host.
    url = f"http://127.0.0.1:{settings.port}{record['media_path']}"
    try:
        data = await _run(
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "http,tcp",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:stream_side_data=rotation",
            "-of",
            "json",
            url,
        )
        stream = json.loads(data)["streams"][0]
        w, h = stream["width"], stream["height"]
        if not w or not h or w == h:
            return None
        if any(side.get("rotation", 0) % 180 == 90 for side in stream.get("side_data_list", [])):
            w, h = h, w
        return "portrait" if w < h else "landscape"
    except (ValueError, KeyError, IndexError, FileNotFoundError):
        return None


async def display(refs, origin, title, duration, orientation, client):
    host = urlsplit(origin).hostname
    if not host or host.endswith(".local") or host in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Connect to MCP over Curio's LAN IP or set CURIO_PUBLIC_BASE_URL")
    settings = get_settings()
    if len(refs) == 1:
        if duration is not None and duration <= 0:
            raise ValueError("Provide a positive duration if specified")
        record = await operations.playback_record(refs[0], settings, client, origin)
        playlist = operations.build_playlist([record], origin, title, duration)
    else:
        playlist = operations.dp1_playlist(refs, settings, origin, title=title, duration=duration)
    async with lock:
        current = await status()
        if current["state"] != "paired":
            raise ValueError("Complete ff1_pair first")
        states = ["portrait", "landscape", "portraitReverse", "landscapeReverse"]
        if orientation in states and current["rotation"] not in states:
            raise ValueError("Cannot confirm FF1 rotation; check ff1_status before playing")
        with tempfile.TemporaryDirectory(dir=root()) as tmp:
            path = str(Path(tmp) / "playlist.json")
            Path(path).write_text(json.dumps(playlist))
            await _run("ff-cli", "validate", path)
            # FF OS 3.2.7 refuses playlists without a curator or feed signature.
            await _run("ff-cli", "sign", "--role", "curator", path)
            if orientation == "auto":
                orientation = await _orientation(record) if len(refs) == 1 else None
            if orientation in states and current["rotation"] in states:
                steps = (states.index(orientation) - states.index(current["rotation"])) % 4
                if steps == 3:
                    await command("rotate", "--counterclockwise")
                else:
                    for _ in range(steps):
                        await command("rotate")
                if steps and (await status())["rotation"] != orientation:
                    raise ValueError("FF1 has not confirmed rotation; check ff1_status")
            await _run("ff-cli", "play", path)
        for _ in range(5):
            result = await status()
            if result["playlist_id"] == playlist["id"] and (result["presented"] or result["error"]):
                return result
            await asyncio.sleep(1)
        return {"state": "sent", "playlist_id": playlist["id"], "presented": False}
