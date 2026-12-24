"""Async client for the Tapo C260 local secure API."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from .crypto import aes_decrypt, aes_encrypt, sha256, sha256_buffer
from .protocol import (
    adjust_event_timestamps,
    classify_error_code,
    extract_clock_seconds,
    find_error_code,
    parse_gallery_faces,
    search_window,
)

_LOGGER = logging.getLogger(__name__)


class TapoC260Error(Exception):
    """Base API error."""


class TapoC260AuthError(TapoC260Error):
    """Authentication or secure-session error."""


class TapoC260ConnectionError(TapoC260Error):
    """Connection or transport error."""


class TapoC260ProtocolError(TapoC260Error):
    """Unexpected camera response."""


class TapoC260StorageError(TapoC260Error):
    """Camera has no usable microSD storage (-71114 STORAGE_NOT_EXIST)."""


class TapoC260RateLimitError(TapoC260Error):
    """Camera rejected the request as too frequent (-40109)."""


@dataclass
class TapoSession:
    """Verified C260 secure-channel session."""

    stok: str
    seq: int
    lsk: bytes
    ivb: bytes
    tag_prefix: str


class TapoC260Api:
    """Implement the verified C260 login and securePassthrough flow."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        cloud_password: str,
        hass: Any | None = None,
    ) -> None:
        self._session = session
        self._hass = hass
        self.host = host
        self.username = username
        self.cloud_password = cloud_password
        self._secure: TapoSession | None = None
        self._lock = asyncio.Lock()
        # When Tapo-Control owns this camera, use its existing pytapo.Tapo
        # instance instead of creating a second camera session.
        self.shared_controller: Any | None = None
        # Camera clock correction (HA epoch - camera epoch), cached like
        # pytapo's getTimeCorrection(); refreshed hourly / after login.
        self._time_correction: float | None = None
        self._correction_updated: float = 0.0
        self._correction_source: Any = None

    async def async_login(self) -> TapoSession:
        """Perform the C260 challenge/login handshake."""
        cnonce = secrets.token_hex(8).upper()

        challenge = await self._post(
            "/",
            {
                "method": "login",
                "params": {
                    "encrypt_type": "3",
                    "username": self.username,
                    "cnonce": cnonce,
                },
            },
        )

        data = challenge.get("result", {}).get("data", {})
        nonce = data.get("nonce")
        device_confirm = data.get("device_confirm")

        # The C260 can return a non-zero outer challenge code while still
        # providing usable nonce/device_confirm data.
        if not nonce or not device_confirm:
            raise TapoC260AuthError(
                "Challenge failed "
                f"(error_code={challenge.get('error_code')})"
            )

        hashed_password = sha256(self.cloud_password)

        expected_confirm = (
            sha256(cnonce + hashed_password + nonce)
            + nonce
            + cnonce
        )

        if expected_confirm.upper() != device_confirm.upper():
            raise TapoC260AuthError("device_confirm mismatch")

        digest = sha256(hashed_password + cnonce + nonce)
        digest_password = digest + cnonce + nonce

        login_response = await self._post(
            "/",
            {
                "method": "login",
                "params": {
                    "cnonce": cnonce,
                    "encrypt_type": "3",
                    "digest_passwd": digest_password,
                    "username": self.username,
                },
            },
        )

        if login_response.get("error_code") != 0:
            raise TapoC260AuthError(
                "Login failed "
                f"(error_code={login_response.get('error_code')})"
            )

        result = login_response.get("result") or {}
        stok = result.get("stok")
        if not stok:
            raise TapoC260ProtocolError("Login response has no stok")

        try:
            start_seq = int(result["start_seq"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TapoC260ProtocolError(
                "Login response has invalid start_seq"
            ) from exc

        hashed_key = sha256(cnonce + hashed_password + nonce)
        lsk_full = sha256_buffer(
            "lsk" + cnonce + nonce + hashed_key
        )
        ivb_full = sha256_buffer(
            "ivb" + cnonce + nonce + hashed_key
        )

        self._secure = TapoSession(
            stok=stok,
            seq=start_seq,
            lsk=lsk_full[:16],
            ivb=ivb_full[:16],
            tag_prefix=sha256(hashed_password + cnonce),
        )
        self._time_correction = None
        self._correction_source = None
        return self._secure

    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST JSON to the camera."""
        url = f"https://{self.host}{path}"
        request_headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": "Tapo CameraClient Android",
            "requestByApp": "true",
            "Accept": "application/json",
        }
        if headers:
            request_headers.update(headers)

        try:
            async with self._session.post(
                url,
                json=body,
                headers=request_headers,
                ssl=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                raw = await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Never embed the exception text: aiohttp errors can contain
            # the request URL, which carries the session stok.
            raise TapoC260ConnectionError(
                f"Unable to connect to Tapo C260 at {self.host} "
                f"({type(exc).__name__})"
            ) from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TapoC260ProtocolError(
                "Camera returned invalid JSON"
            ) from exc

    async def async_secure_request(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Send one encrypted securePassthrough request."""
        async with self._lock:
            if self._secure is None:
                await self.async_login()

            assert self._secure is not None
            session = self._secure

            inner_json = json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            encrypted = aes_encrypt(
                inner_json,
                session.lsk,
                session.ivb,
            )

            outer = {
                "method": "securePassthrough",
                "params": {"request": encrypted},
            }
            outer_json = json.dumps(
                outer,
                separators=(",", ":"),
                ensure_ascii=False,
            )

            seq = session.seq
            tapo_tag = sha256(
                session.tag_prefix + outer_json + str(seq)
            )

            response = await self._post(
                f"/stok={session.stok}/ds",
                outer,
                headers={
                    "Seq": str(seq),
                    "Tapo_tag": tapo_tag,
                },
            )
            session.seq += 1

            if response.get("error_code") != 0:
                self._secure = None
                raise TapoC260AuthError(
                    "securePassthrough failed "
                    f"(error_code={response.get('error_code')})"
                )

            encrypted_response = (
                response.get("result", {}).get("response")
            )
            if not encrypted_response:
                raise TapoC260ProtocolError("No encrypted response")

            try:
                plaintext = aes_decrypt(
                    encrypted_response,
                    session.lsk,
                    session.ivb,
                )
                return json.loads(plaintext)
            except (ValueError, json.JSONDecodeError) as exc:
                self._secure = None
                raise TapoC260ProtocolError(
                    "Unable to decrypt/parse secure response"
                ) from exc

    # -------------------------------------------------- time correction
    async def _async_ensure_time_correction(self) -> float:
        """Return cached camera-clock correction, refreshing when stale.

        Failures are non-fatal: fall back to the previous correction (or
        0) and retry in ~5 minutes instead of failing the whole poll.
        """
        source = (
            id(self.shared_controller)
            if self.shared_controller is not None
            else "standalone"
        )
        now = time.monotonic()
        if (
            self._time_correction is not None
            and self._correction_source == source
            and now - self._correction_updated < 3600
        ):
            return self._time_correction

        correction: float | None = None
        try:
            if self.shared_controller is not None:
                correction = await self._async_shared_time_correction()
            else:
                response = await self.async_secure_request(
                    {
                        "method": "multipleRequest",
                        "params": {
                            "requests": [
                                {
                                    "method": "getClockStatus",
                                    "params": {
                                        "system": {"name": "clock_status"}
                                    },
                                }
                            ]
                        },
                    }
                )
                camera_seconds = extract_clock_seconds(response)
                if camera_seconds is not None:
                    correction = time.time() - camera_seconds
        except Exception as exc:  # noqa: BLE001 - correction is best-effort
            _LOGGER.debug(
                "Unable to read C260 clock (%s); keeping previous correction",
                type(exc).__name__,
            )

        if correction is None:
            if self._time_correction is None or self._correction_source != source:
                self._time_correction = 0.0
            self._correction_source = source
            # Retry in ~5 minutes rather than on every poll.
            self._correction_updated = now - 3300
        else:
            self._time_correction = correction
            self._correction_source = source
            self._correction_updated = now
            _LOGGER.debug("C260 clock correction: %.1fs", correction)
        return self._time_correction

    async def _async_shared_time_correction(self) -> float | None:
        """Correction via Tapo-Control's controller, pytapo-style."""
        controller = self.shared_controller
        get_correction = getattr(controller, "getTimeCorrection", None)
        if callable(get_correction):
            try:
                value = await self._async_shared_call(get_correction)
            except Exception:  # noqa: BLE001 - fall through to clock read
                value = None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        response = await self._async_shared_execute(
            "getClockStatus", {"system": {"name": "clock_status"}}
        )
        camera_seconds = extract_clock_seconds(response)
        if camera_seconds is None:
            return None
        return time.time() - camera_seconds

    # -------------------------------------------------- shared controller
    async def _async_shared_call(self, func: Any, *args: Any) -> Any:
        """Run one sync controller call in the executor with a timeout."""
        if self._hass is None:
            raise TapoC260ConnectionError(
                "Home Assistant instance is not configured"
            )
        async with asyncio.timeout(15):
            return await self._hass.async_add_executor_job(func, *args)

    async def _async_shared_execute(
        self, method: str, params: dict[str, Any]
    ) -> Any:
        """executeFunction via the shared controller, with error mapping.

        Errors deliberately stay connection/protocol/storage errors: this
        integration must not trigger its own login while borrowing a
        controller owned by Tapo-Control.
        """
        controller = self.shared_controller
        if controller is None:
            raise TapoC260ConnectionError(
                "Shared Tapo-Control controller unavailable"
            )
        try:
            response = await self._async_shared_call(
                controller.executeFunction, method, params
            )
        except Exception as exc:  # noqa: BLE001 - mapped below
            code = find_error_code(str(exc))
            kind = classify_error_code(code)
            if kind == "storage":
                raise TapoC260StorageError(
                    "microSD storage not found on camera "
                    f"(error_code={code}); insert a microSD card"
                ) from exc
            if kind == "rate_limit":
                raise TapoC260RateLimitError(
                    f"Camera rate-limited the request (error_code={code})"
                ) from exc
            if kind == "empty":
                return {}
            raise TapoC260ConnectionError(
                "Shared Tapo-Control request failed "
                f"({type(exc).__name__}"
                + (f", error_code={code}" if code is not None else "")
                + ")"
            ) from exc

        code = find_error_code(response)
        kind = classify_error_code(code)
        if kind == "storage":
            raise TapoC260StorageError(
                "microSD storage not found on camera "
                f"(error_code={code}); insert a microSD card"
            )
        if kind == "rate_limit":
            raise TapoC260RateLimitError(
                f"Camera rate-limited the request (error_code={code})"
            )
        if kind == "empty":
            return {}
        return response

    @staticmethod
    def _extract_detection_events(response: Any) -> list[dict[str, Any]] | None:
        """Find search_detection_list in the known response shapes."""
        candidates = [response]
        if isinstance(response, dict):
            result = response.get("result")
            if isinstance(result, dict):
                candidates.append(result)
                playback = result.get("playback")
                if isinstance(playback, dict):
                    candidates.append(playback)
                responses = result.get("responses")
                if isinstance(responses, list):
                    candidates.extend(
                        item for item in responses if isinstance(item, dict)
                    )
                    for item in responses:
                        if isinstance(item, dict) and isinstance(
                            item.get("result"), dict
                        ):
                            candidates.append(item["result"])
                            playback = item["result"].get("playback")
                            if isinstance(playback, dict):
                                candidates.append(playback)
            playback = response.get("playback")
            if isinstance(playback, dict):
                candidates.append(playback)

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            events = candidate.get("search_detection_list")
            if isinstance(events, list):
                return events
            events = candidate.get("events")
            if isinstance(events, list):
                return events
        return None

    def _raise_for_inner_error(self, response: Any) -> None:
        """Map inner multipleRequest error codes (standalone mode)."""
        code = find_error_code(response)
        kind = classify_error_code(code)
        if kind == "storage":
            raise TapoC260StorageError(
                "microSD storage not found on camera "
                f"(error_code={code}); insert a microSD card"
            )
        if kind == "rate_limit":
            raise TapoC260RateLimitError(
                f"Camera rate-limited the request (error_code={code})"
            )
        if code is not None and kind != "empty":
            raise TapoC260ProtocolError(
                f"Camera request failed (error_code={code})"
            )

    async def async_search_detection_list(
        self,
        window_seconds: int,
    ) -> list[dict[str, Any]]:
        """Fetch recent detection events, preferring Tapo-Control's controller.

        ``window_seconds`` is how far back to look; the window itself is
        computed in camera time and returned timestamps are converted
        back to HA epoch time (pytapo getEvents semantics).
        """
        correction = await self._async_ensure_time_correction()
        start_time, end_time = search_window(
            time.time(), correction, window_seconds
        )
        search = {
            "start_index": 0,
            "end_index": 999,
            "channel": 0,
            "start_time": start_time,
            "end_time": end_time,
        }

        if self.shared_controller is not None:
            response = await self._async_shared_execute(
                "searchDetectionList",
                {"playback": {"search_detection_list": search}},
            )
            if response == {}:
                return []
            events = self._extract_detection_events(response)
            if events is None:
                raise TapoC260ProtocolError(
                    "Unexpected shared searchDetectionList response"
                )
            return adjust_event_timestamps(events, correction)

        response = await self.async_secure_request(
            {
                "method": "multipleRequest",
                "params": {
                    "requests": [
                        {
                            "method": "searchDetectionList",
                            "params": {
                                "playback": {"search_detection_list": search}
                            },
                        }
                    ]
                },
            }
        )
        if classify_error_code(find_error_code(response)) == "empty":
            return []
        self._raise_for_inner_error(response)
        events = self._extract_detection_events(response)
        if events is None:
            raise TapoC260ProtocolError("Invalid detection response")
        return adjust_event_timestamps(events, correction)

    async def async_search_faces_info(self) -> dict[str, str]:
        """Experimental: read gallery names from the camera.

        Mirrors pytapo searchFacesInfo(). Untested on the C260; callers
        must treat failures as non-fatal.
        """
        query = {
            "update_time": 0,
            "strategy": "select",
            "face_id": [],
            "tag": [],
            "trans_limit": 50,
            "sort_by": "fresh_time",
        }
        params = {"face_detection": {"search_faces_info": query}}
        if self.shared_controller is not None:
            response = await self._async_shared_execute(
                "searchFacesInfo", params
            )
            return parse_gallery_faces(response)

        response = await self.async_secure_request(
            {
                "method": "multipleRequest",
                "params": {
                    "requests": [
                        {"method": "searchFacesInfo", "params": params}
                    ]
                },
            }
        )
        self._raise_for_inner_error(response)
        return parse_gallery_faces(response)
