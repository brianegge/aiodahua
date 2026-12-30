"""Async client for Dahua and Dahua-derived (white-label) devices."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import random
import re
import socket
import ssl
import struct
import time
from collections.abc import Callable
from hashlib import md5
from types import TracebackType
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

from .brands import BrandMatch
from .brands import identify_brand
from .config import build_config_query
from .digest import DigestAuth
from .exceptions import DahuaAuthError
from .exceptions import DahuaConnectionError
from .exceptions import DahuaError
from .exceptions import DahuaNotSupportedError
from .exceptions import DahuaResponseError
from .exceptions import DahuaTimeoutError
from .exceptions import DahuaUnsafeOperationError
from .exceptions import DahuaValueError
from .exposure import DEFAULT_FASTEST_MS
from .exposure import auto_exposure_config
from .exposure import parse_exposure
from .exposure import shutter_range_config
from .parsers import is_error_response
from .parsers import is_not_supported_response
from .parsers import parse_kv
from .parsers import parse_log_entries
from .parsers import parse_media_files
from .parsers import parse_storage_info
from .parsers import strip_dhav_preamble

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 80
DEFAULT_RTSP_PORT = 554
DEFAULT_TIMEOUT = 20
TIMEOUT_SECONDS = DEFAULT_TIMEOUT

SECURITY_LIGHT_TYPE = 1
SIREN_TYPE = 2
_MULTIPART_BOUNDARY = "dahua-audio"

__all__ = ["DEFAULT_PORT", "DEFAULT_RTSP_PORT", "DEFAULT_TIMEOUT", "DahuaClient"]


def _parse_adts_frames(data: bytes) -> list[bytes]:
    """Parse ADTS-framed AAC data into individual frames.

    Cameras want each AAC frame as its own MIME part so the decoder always
    receives a complete, decodable unit.
    """
    frames: list[bytes] = []
    offset = 0
    while offset < len(data) - 7:
        if data[offset] != 0xFF or (data[offset + 1] & 0xF0) != 0xF0:
            offset += 1
            continue
        frame_length = (
            ((data[offset + 3] & 0x03) << 11)
            | (data[offset + 4] << 3)
            | ((data[offset + 5] >> 5) & 0x07)
        )
        if frame_length < 7 or offset + frame_length > len(data):
            break
        frames.append(data[offset : offset + frame_length])
        offset += frame_length
    return frames


class DahuaClient:
    """Talks to one Dahua-derived device.

    Works against Dahua and its white-label rebrands (Amcrest, Lorex,
    EmpireTech and others) -- they share the same CGI API. Call
    :meth:`async_identify` to find out which one you have and what quirks to
    expect; everything else works regardless.

    The client does not own its :class:`aiohttp.ClientSession` unless it
    created one, so it is safe to pass Home Assistant's shared session.

    Authentication is digest, falling back to basic once if a device rejects
    it -- some firmware and some accounts accept nothing else. Pass
    ``basic_auth_fallback=False`` to keep the password off the wire in a form
    the device may log verbatim.

    Devices that answer on HTTPS present a self-signed certificate, and some
    redirect port 80 to it -- an Amcrest NV4108E-HS answers ``302`` to
    ``https://<host>:443/``. The client notices and uses HTTPS from then on.
    Verification then fails on a request that was addressed to plain HTTP, so
    pass ``verify_ssl=False`` for those.

    Some devices cannot negotiate TLS with Python's defaults at all -- a
    VTO4202F-P-S3 door station offers only RSA key exchange. Pass an
    ``ssl_context`` configured for the device. It is used exactly as given and
    takes the place of ``verify_ssl``, so the context alone decides whether the
    certificate is checked. It does not turn HTTPS on: also pass ``port=443``
    or ``tls=True``, or requests go out over plain HTTP.

    Example:
        >>> async with DahuaClient("192.168.1.10", "admin", "secret") as dev:
        ...     brand = await dev.async_identify()
        ...     print(brand, await dev.async_get_device_type())
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        port: int = DEFAULT_PORT,
        rtsp_port: int = DEFAULT_RTSP_PORT,
        session: aiohttp.ClientSession | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        tls: bool = False,
        verify_ssl: bool = True,
        ssl_context: ssl.SSLContext | None = None,
        basic_auth_fallback: bool = True,
    ) -> None:
        # Trailing slashes would produce URLs like http://host/:80
        host = host.rstrip("/")
        self._host = host
        self._username = username
        self._password = password
        self._port = port
        self._rtsp_port = rtsp_port
        self._timeout = timeout
        self._scheme = "https" if tls or port == 443 else "http"
        self._base = f"{self._scheme}://{host}:{port}"
        self._session = session
        self._owns_session = session is None
        self._brand: BrandMatch | None = None
        # aiohttp reads ssl=None as "use the default context"; False disables
        # verification. Dahua devices ship a self-signed certificate, so an
        # HTTPS device is unreachable without this. A caller's own context
        # carries its own verification settings, so it replaces the flag.
        self._ssl: ssl.SSLContext | bool | None
        if ssl_context is not None:
            self._ssl = ssl_context
        else:
            self._ssl = None if verify_ssl else False
        # Digest nonce state, carried across requests. Without it every call
        # costs an extra round trip and an extra TCP connection -- and shows up
        # as its own Login/Logout pair in the device's finite audit log.
        self._digest_state: dict[str, Any] = {}
        # Some firmware, and some accounts on otherwise digest-capable
        # firmware, accept nothing but basic auth. The switch is sticky: once a
        # device has shown it wants basic, later requests go straight there.
        self._basic_auth_fallback = basic_auth_fallback
        self._use_basic_auth = False
        # Alias so carried-over methods read naturally.
        self._address = host

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def __aenter__(self) -> DahuaClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.async_close()

    async def async_close(self) -> None:
        """Close the session, but only if this client created it."""
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    def _digest(self) -> DigestAuth:
        """A digest helper primed with the nonce state of earlier requests."""
        return DigestAuth(
            self._username,
            self._password,
            self._get_session(),
            self._digest_state,
        )

    def _remember_digest(self, auth: DigestAuth) -> None:
        """Carry the nonce forward so the next request skips the challenge."""
        self._digest_state = {
            "last_nonce": auth.last_nonce,
            "nonce_count": auth.nonce_count,
            "challenge": auth.challenge,
        }

    async def _authed_request(
        self,
        method: str,
        url: str,
        *,
        auth: DigestAuth | None = None,
        fallback: bool = True,
        **kwargs: Any,
    ) -> aiohttp.ClientResponse:
        """Make an authenticated request, negotiating digest then basic.

        Digest is tried first because it is what nearly every Dahua device
        wants. A 401 that survives the digest handshake means this one does
        not, so basic is tried once and remembered for later requests.

        Long-lived requests pass their own ``auth``, which keeps their nonce
        out of the state the short ones share. ``fallback=False`` sends the
        request with whichever scheme is already in use and no other.
        """
        session = self._get_session()
        if self._use_basic_auth:
            return await session.request(method, url, **self._basic(kwargs))

        shared = auth is None
        if auth is None:
            auth = self._digest()
        response = await auth.request(method, url, **kwargs)
        if self._adopt_https_redirect(url, response):
            response.close()
            url = self._base + "/cgi-bin/" + url.split("/cgi-bin/", 1)[1]
            response = await auth.request(method, url, **kwargs)
        if shared:
            self._remember_digest(auth)

        if response.status == 401 and fallback and self._basic_auth_fallback:
            response.close()
            _LOGGER.debug("%s: digest rejected, falling back to basic auth", self._host)
            if shared:
                self._use_basic_auth = True
            response = await session.request(method, url, **self._basic(kwargs))
            # A device can refuse just the event stream. Basic has to work
            # there before it is allowed to replace digest everywhere else.
            if response.status != 401:
                self._use_basic_auth = True
        return response

    def _adopt_https_redirect(self, url: str, response: aiohttp.ClientResponse) -> bool:
        """Move this client to HTTPS if the device redirected ``url`` there.

        aiohttp follows the redirect but drops the Authorization header, as it
        should when the origin changes, so the request can never succeed. The
        device may also redirect to ``/`` rather than the path asked for.
        Only the same host is trusted; anything else would hand the
        credentials to whoever the redirect names.
        """
        if not response.history:
            return False
        origin, target = URL(url), response.url
        if (origin.scheme, target.scheme) != ("http", "https"):
            return False
        if origin.host != target.host:
            return False
        self._scheme = "https"
        self._port = target.port or 443
        self._base = f"https://{self._host}:{self._port}"
        _LOGGER.debug("%s redirects to HTTPS, using %s", self._host, self._base)
        return True

    def _basic(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Add a basic Authorization header without clobbering other headers.

        aiohttp's BasicAuth is deprecated and goes away in 4.0, and its
        replacement only exists from 3.14, so the header is built by hand.
        """
        headers = dict(kwargs.get("headers") or {})
        credentials = f"{self._username}:{self._password}".encode()
        headers["Authorization"] = f"Basic {base64.b64encode(credentials).decode()}"
        return {**kwargs, "headers": headers}

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    @property
    def host(self) -> str:
        return self._host

    @property
    def brand(self) -> BrandMatch | None:
        """The identified brand, or None until :meth:`async_identify` is called."""
        return self._brand

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise(endpoint: str) -> str:
        """Accept ``foo.cgi?x=1``, ``/cgi-bin/foo.cgi?x=1`` or ``cgi-bin/foo.cgi``."""
        endpoint = endpoint.lstrip("/")
        if endpoint.startswith("cgi-bin/"):
            endpoint = endpoint[len("cgi-bin/") :]
        return endpoint

    def _transport_error(self, err: Exception, endpoint: str) -> DahuaError:
        """Translate a failed request into this library's exceptions."""
        # First, because aiohttp's own timeouts are also ClientErrors.
        if isinstance(err, TimeoutError):
            return DahuaTimeoutError(f"Timed out talking to {self._host}")
        if isinstance(err, aiohttp.ClientResponseError):
            # Keep this a response error, not a connection error: callers probe
            # endpoints and read the distinction as "unsupported" vs "offline".
            return DahuaResponseError(
                f"HTTP {err.status} on {endpoint}",
                status=err.status,
                endpoint=endpoint,
            )
        if isinstance(err, aiohttp.ClientConnectorCertificateError):
            return DahuaConnectionError(
                f"Cannot reach {self._host}: {err}. Dahua devices ship a "
                f"self-signed certificate -- pass verify_ssl=False to accept it, "
                f"or relax verification on the ssl_context if you supplied one."
            )
        return DahuaConnectionError(f"Cannot reach {self._host}: {err}")

    async def async_get_text(self, endpoint: str) -> str:
        """GET a CGI endpoint and return the raw response body.

        Args:
            endpoint: Path below ``/cgi-bin/``, e.g.
                ``"magicBox.cgi?action=getDeviceType"``.

        Raises:
            DahuaAuthError: Credentials rejected.
            DahuaNotSupportedError: Firmware does not implement the endpoint.
            DahuaConnectionError: Device unreachable or the connection dropped.
            DahuaResponseError: Any other HTTP or protocol failure.
        """
        endpoint = self._normalise(endpoint)
        url = f"{self._base}/cgi-bin/{endpoint}"
        response = None
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._authed_request("GET", url, ssl=self._ssl)
                text = await response.text()

                if response.status == 401:
                    raise DahuaAuthError(f"Authentication failed for {self._host}")
                # 400 "Bad Request!" on older firmware, 501 "Not Implemented!"
                # on newer builds. Same meaning to a caller.
                if response.status in (400, 501) and is_not_supported_response(text):
                    raise DahuaNotSupportedError(
                        f"{self._host} firmware does not implement {endpoint}"
                    )
                if response.status >= 400:
                    raise DahuaResponseError(
                        f"HTTP {response.status} on {endpoint}",
                        status=response.status,
                        endpoint=endpoint,
                        body=text[:200],
                    )
                # Some firmware answers 200 with the "Bad Request" body.
                if is_not_supported_response(text):
                    raise DahuaNotSupportedError(
                        f"{self._host} firmware does not implement {endpoint}"
                    )
                # ...and some answers 200 with a different error entirely,
                # which would otherwise parse into a dict of nonsense.
                if is_error_response(text):
                    raise DahuaResponseError(
                        f"{self._host} returned an error for {endpoint}: "
                        f"{text.strip().splitlines()[0]}",
                        status=response.status,
                        endpoint=endpoint,
                        body=text[:200],
                    )
                return text
        except (DahuaAuthError, DahuaNotSupportedError, DahuaResponseError):
            raise
        except (TimeoutError, aiohttp.ClientError, socket.gaierror) as err:
            raise self._transport_error(err, endpoint) from err
        finally:
            if response is not None:
                response.close()

    async def async_get(self, endpoint: str) -> dict[str, str]:
        """GET a CGI endpoint and parse the ``key=value`` body into a dict."""
        return parse_kv(await self.async_get_text(endpoint))

    async def async_get_bytes(self, endpoint: str) -> bytes:
        """GET a CGI endpoint and return the raw bytes (e.g. a snapshot JPEG)."""
        endpoint = self._normalise(endpoint)
        url = f"{self._base}/cgi-bin/{endpoint}"
        response = None
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._authed_request("GET", url, ssl=self._ssl)
                if response.status == 401:
                    raise DahuaAuthError(f"Authentication failed for {self._host}")
                if response.status in (400, 501):
                    # Error bodies are short text, so reading one to classify
                    # it costs nothing -- and a caller asking for a snapshot
                    # from a channel the device does not have deserves the same
                    # DahuaNotSupportedError the text transport would raise.
                    body = await response.text()
                    if is_not_supported_response(body):
                        raise DahuaNotSupportedError(
                            f"{self._host} firmware does not implement {endpoint}"
                        )
                    raise DahuaResponseError(
                        f"HTTP {response.status} on {endpoint}",
                        status=response.status,
                        endpoint=endpoint,
                        body=body[:200],
                    )
                if response.status >= 400:
                    raise DahuaResponseError(
                        f"HTTP {response.status} on {endpoint}",
                        status=response.status,
                        endpoint=endpoint,
                    )
                return await response.read()
        except (DahuaAuthError, DahuaResponseError):
            raise
        except (TimeoutError, aiohttp.ClientError, socket.gaierror) as err:
            raise self._transport_error(err, endpoint) from err
        finally:
            if response is not None:
                response.close()

    async def _async_get_field(self, endpoint: str, key: str) -> str | None:
        data = await self.async_get(endpoint)
        return data.get(key)

    # Fork-compatible transport aliases. The methods carried over from the Home
    # Assistant integration call these; they are kept so that code moves across
    # unchanged and keeps returning device-literal keys.

    async def get(self, url: str, verify_ok: bool = False) -> dict[str, str]:
        """GET a CGI endpoint, returning keys exactly as the device sent them.

        Args:
            url: CGI path, with or without the ``/cgi-bin/`` prefix.
            verify_ok: Require the body to be exactly ``OK``. Used by the write
                endpoints that answer with a bare acknowledgement.
        """
        text = await self.async_get_text(url)
        if verify_ok and text.strip().lower() != "ok":
            raise DahuaResponseError(text.strip(), endpoint=url, body=text[:200])
        return parse_kv(text)

    async def get_bytes(self, url: str) -> bytes:
        """GET a CGI endpoint and return raw bytes."""
        return await self.async_get_bytes(url)

    @staticmethod
    async def parse_dahua_api_response(data: str) -> dict[str, str]:
        """Parse a ``key=value`` body. Kept async for drop-in compatibility."""
        return parse_kv(data)

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------

    async def async_identify(self) -> BrandMatch:
        """Work out which white-label brand this device is.

        Queries vendor, firmware version and serial number, then combines them.
        The result is cached on the client and also returned. Endpoints that
        are missing on a given firmware are skipped rather than failing the
        whole call.
        """
        vendor = version = serial = None
        for attr, endpoint, key in (
            ("vendor", "magicBox.cgi?action=getVendor", "vendor"),
            ("version", "magicBox.cgi?action=getSoftwareVersion", "version"),
            ("serial", "magicBox.cgi?action=getSerialNo", "sn"),
        ):
            try:
                value = await self._async_get_field(endpoint, key)
            except (DahuaNotSupportedError, DahuaResponseError):
                _LOGGER.debug("%s: %s unavailable", self._host, endpoint)
                value = None
            if attr == "vendor":
                vendor = value
            elif attr == "version":
                version = value
            else:
                serial = value

        self._brand = identify_brand(vendor=vendor, version=version, serial=serial)
        return self._brand

    async def async_get_device_type(self) -> str | None:
        """Model string, e.g. ``NV4116-HS`` or ``IP8M-2493E``."""
        return await self._async_get_field("magicBox.cgi?action=getDeviceType", "type")

    async def async_get_serial_number(self) -> str | None:
        return await self._async_get_field("magicBox.cgi?action=getSerialNo", "sn")

    async def async_get_software_version(self) -> str | None:
        return await self._async_get_field(
            "magicBox.cgi?action=getSoftwareVersion", "version"
        )

    async def async_set_config(self, params: dict[str, Any]) -> bool:
        """Write config values.

        Values are percent-encoded, so spaces, ``#``, ``+`` and ``%`` are safe.
        Pass ``""`` to clear a field -- the firmware ignores a bare ``Key=``,
        so it is sent as a space that the device trims.

        Raises:
            DahuaValueError: If any value contains ``&``, which the protocol
                cannot represent. Nothing is sent in that case.
        """
        query = build_config_query(params)
        text = await self.async_get_text(f"configManager.cgi?action=setConfig&{query}")
        return "ok" in text.strip().lower()

    async def async_get_exposure(self, channel: int = 0) -> list[dict]:
        """Exposure mode, shutter range and gain range, per day/night profile.

        See :func:`aiodahua.exposure.parse_exposure`.

        Raises:
            DahuaNotSupportedError: Firmware without ``VideoInExposure``.
        """
        return parse_exposure(
            await self.async_get(
                "configManager.cgi?action=getConfig&name=VideoInExposure"
            ),
            channel,
        )

    async def async_set_shutter_range(
        self,
        slowest: str | float,
        fastest: str | float = DEFAULT_FASTEST_MS,
        channel: int = 0,
        profiles=None,
    ) -> bool:
        """Cap the shutter at ``slowest`` (``"1/60"`` or ms) to cut motion blur.

        Exposure and gain stay automatic inside the range. The cost of a
        faster shutter is gain, so expect a noisier picture in dim light. See
        :mod:`aiodahua.exposure`.

        Raises:
            DahuaValueError: Bad speeds or profile. Nothing is sent.
        """
        return await self.async_set_config(
            shutter_range_config(slowest, fastest, channel, profiles)
        )

    async def async_set_exposure_auto(self, channel: int = 0, profiles=None) -> bool:
        """Undo :meth:`async_set_shutter_range`: let the camera choose freely."""
        return await self.async_set_config(auto_exposure_config(channel, profiles))

    async def async_set_machine_name(self, name: str) -> bool:
        return await self.async_set_config({"General.MachineName": name})

    async def async_set_channel_title(self, channel: int, title: str) -> bool:
        """Set the on-screen channel name (safe for ``#``, ``+``, ``%``)."""
        return await self.async_set_config({f"ChannelTitle[{channel}].Name": title})

    async def async_get_hardware_version(self) -> str | None:
        """Hardware revision, e.g. ``V1.0``."""
        return await self._async_get_field(
            "magicBox.cgi?action=getHardwareVersion", "version"
        )

    async def async_get_audio_capabilities(self) -> dict[str, str]:
        """Audio output capabilities, e.g. supported speaker encodings.

        Raises:
            DahuaNotSupportedError: On devices with no audio output.
        """
        return await self.async_get("devAudioOutput.cgi?action=getCaps")

    async def async_search_logs(
        self,
        start_time: str,
        end_time: str,
        log_type: str = "All",
        count: int = 100,
    ) -> list[dict[str, str]]:
        """Search the device log, via the three-step ``log.cgi`` API.

        Note the firmware largely ignores ``log_type``: asking for ``Storage``
        still returns logins and alarms. It is passed through anyway for
        devices that do honour it.

        Args:
            start_time: ``"YYYY-MM-DD HH:MM:SS"``.
            end_time: ``"YYYY-MM-DD HH:MM:SS"``.
            log_type: Filter, e.g. ``All``, ``Alarm``, ``System``, ``Account``.
            count: Maximum entries to return.

        Returns:
            One dict per entry. Continuation lines of a multi-line ``Detail``
            stay with their entry instead of becoming bogus top-level keys.
        """
        start = quote(start_time, safe=":-")
        end = quote(end_time, safe=":-")
        started = await self.async_get_text(
            f"log.cgi?action=startFind&condition.Types=[{log_type}]"
            f"&condition.StartTime={start}&condition.EndTime={end}"
        )
        token = None
        for line in started.strip().splitlines():
            if "token" in line.lower() and "=" in line:
                token = line.split("=", 1)[1].strip()
                break
        if not token:
            raise DahuaResponseError(
                "Log search did not return a token",
                endpoint="log.cgi?action=startFind",
                body=started[:200],
            )
        try:
            raw = await self.async_get_text(
                f"log.cgi?action=doFind&token={token}&count={count}"
            )
            return parse_log_entries(raw)
        finally:
            with contextlib.suppress(Exception):
                await self.async_get_text(f"log.cgi?action=stopFind&token={token}")

    # ------------------------------------------------------------------
    # Storage and recordings
    # ------------------------------------------------------------------

    async def async_get_storage_info(self) -> list[dict]:
        """Disk status and capacity, one entry per physical device.

        Note ``used == total`` is normal even on a new disk; see
        :func:`aiodahua.parsers.parse_storage_info`.

        Raises:
            DahuaNotSupportedError: On firmware without ``storageDevice.cgi``
                (most cameras -- this is a recorder endpoint).
        """
        return parse_storage_info(
            await self.async_get_text("storageDevice.cgi?action=getDeviceAllInfo")
        )

    async def async_download_clip(
        self,
        start_time: str,
        end_time: str,
        channel: int = 1,
        subtype: int = 0,
    ) -> bytes:
        """Download a time range of recorded video, ready for ffmpeg.

        Cuts the range on the recorder rather than fetching a whole segment:
        stored segments run an hour per channel and are around 1.8 GB, while
        90 seconds of 4K HEVC comes back as roughly 46 MB. There is no need to
        call :meth:`async_find_recordings` first -- the recorder resolves the
        time range itself -- though doing so tells you whether anything was
        recorded before you download.

        The returned bytes have the preamble removed and start at the first
        DHAV frame header, so they can be written straight to a file and
        opened with ffmpeg. See :func:`~aiodahua.parsers.strip_dhav_preamble`
        for why that matters.

        Args:
            start_time: ``"YYYY-MM-DD HH:MM:SS"``.
            end_time: ``"YYYY-MM-DD HH:MM:SS"``.
            channel: 1-based, like :meth:`async_find_recordings`.
            subtype: ``0`` main stream, ``1`` sub stream.

        Returns:
            DHAV-framed video.

        Raises:
            DahuaValueError: if the channel is below 1, or the range is empty
                or inverted.
            DahuaResponseError: if the recorder has nothing for that range.

        Note:
            Whole clips are held in memory. At 4K a few minutes is already
            hundreds of megabytes, so ask for the range you actually want.
        """
        if channel < 1:
            raise DahuaValueError(
                "channel is 1-based; channel 0 is rejected by firmware"
            )
        if end_time <= start_time:
            raise DahuaValueError(
                f"end_time {end_time!r} is not after start_time {start_time!r}"
            )

        start = quote(start_time, safe=":-")
        end = quote(end_time, safe=":-")
        raw = await self.async_get_bytes(
            f"loadfile.cgi?action=startLoad&channel={channel}"
            f"&startTime={start}&endTime={end}&subtype={subtype}"
        )
        try:
            return strip_dhav_preamble(raw)
        except ValueError as err:
            # A range the recorder has nothing for comes back as a short body
            # rather than an HTTP error, so this is the first point it shows.
            raise DahuaResponseError(
                f"No recording between {start_time} and {end_time} on channel {channel}",
                endpoint="loadfile.cgi?action=startLoad",
                body=raw[:200].decode("utf-8", "replace"),
            ) from err

    async def async_find_recordings(
        self,
        start_time: str,
        end_time: str,
        channel: int = 1,
        count: int = 20,
    ) -> tuple[int, list[dict]]:
        """List recorded files, to confirm a recorder is really recording.

        Args:
            start_time: ``"YYYY-MM-DD HH:MM:SS"``.
            end_time: ``"YYYY-MM-DD HH:MM:SS"``.
            channel: 1-based. Channel ``0`` is rejected by the firmware.
            count: Maximum number of files to return.

        Returns:
            ``(found, files)``; each file carries a decoded ``record_type``
            (``regular`` / ``motion`` / ``alarm``).
        """
        if channel < 1:
            raise DahuaValueError(
                "channel is 1-based; channel 0 is rejected by firmware"
            )

        created = await self.async_get_text("mediaFileFind.cgi?action=factory.create")
        if "=" not in created:
            raise DahuaResponseError(
                "Could not create a media file finder",
                endpoint="mediaFileFind.cgi?action=factory.create",
                body=created[:200],
            )
        finder = created.split("=", 1)[1].strip()
        # Timestamps contain a space, which must be percent-encoded or the
        # firmware rejects the whole request as a malformed one. Colons and
        # hyphens are left literal; the device accepts those unencoded.
        start = quote(start_time, safe=":-")
        end = quote(end_time, safe=":-")
        try:
            await self.async_get_text(
                f"mediaFileFind.cgi?action=findFile&object={finder}"
                f"&condition.Channel={channel}"
                f"&condition.StartTime={start}"
                f"&condition.EndTime={end}"
            )
            return parse_media_files(
                await self.async_get_text(
                    f"mediaFileFind.cgi?action=findNextFile"
                    f"&object={finder}&count={count}"
                )
            )
        finally:
            for action in ("close", "destroy"):
                try:
                    await self.async_get_text(
                        f"mediaFileFind.cgi?action={action}&object={finder}"
                    )
                except Exception:
                    _LOGGER.debug("%s: mediaFileFind %s failed", self._host, action)

    # ------------------------------------------------------------------
    # Media
    # ------------------------------------------------------------------

    def get_rtsp_url(self, channel: int = 1, subtype: int = 0) -> str:
        """Build the RTSP stream URL.

        Args:
            channel: 1-based channel number.
            subtype: ``0`` main stream, ``1`` sub stream.
        """
        user = quote(self._username, safe="")
        password = quote(self._password, safe="")
        return (
            f"rtsp://{user}:{password}@{self._host}:{self._rtsp_port}"
            f"/cam/realmonitor?channel={channel}&subtype={subtype}"
        )

    # ------------------------------------------------------------------
    # Carried over from the Dahua Home Assistant integration (rroller/dahua,
    # MIT). Behaviour is intentionally unchanged so the integration can adopt
    # this library without a semantic diff.
    # ------------------------------------------------------------------
    def get_rtsp_stream_url(self, channel: int, subtype: int) -> str:
        """
        Returns the RTSP url for the supplied subtype (subtype is 0=Main stream, 1=Sub stream)
        """
        url = "rtsp://{0}:{1}@{2}:{3}/cam/realmonitor?channel={4}&subtype={5}".format(
            quote(self._username, safe=""),
            quote(self._password, safe=""),
            self._address,
            self._rtsp_port,
            channel,
            subtype,
        )
        if subtype == 3:
            url = "rtsp://{0}:{1}@{2}".format(
                self._username,
                self._password,
                self._address,
            )

        return url

    async def async_get_snapshot(self, channel_number: int) -> bytes:
        """
        Takes a snapshot of the camera and returns the binary jpeg data
        NOTE: channel_number is not the channel_index. channel_number is the index + 1
        so channel index 0 is channel number 1. Except for some older firmwares where channel
        and channel number are the same!
        """
        url = "/cgi-bin/snapshot.cgi?channel={0}".format(channel_number)
        return await self.get_bytes(url)

    async def async_get_system_info(self) -> dict[str, Any]:
        """
        Get system info data from the getSystemInfo API. Example response:

        appAutoStart=true
        deviceType=IPC-HDW5831R-ZE
        hardwareVersion=1.00
        processor=S3LM
        serialNumber=4X7C5A1ZAG21L3F
        updateSerial=IPC-HDW5830R-Z
        updateSerialCloudUpgrade=IPC-HDW5830R-Z:07:01:08:70:52:00:09:0E:03:00:04:8F0:00:00:00:00:00:02:00:00:600
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getSystemInfo")
        except aiohttp.ClientResponseError:
            not_hashed_id = "{0}_{1}_{2}_{3}".format(
                self._address, self._rtsp_port, self._username, self._password
            )
            unique_cam_id = md5(not_hashed_id.encode("UTF-8")).hexdigest()
            return {"serialNumber": unique_cam_id}

    async def get_device_type(self) -> dict[str, Any]:
        """
        getDeviceType returns the device type. Example response:
        type=IPC-HDW5831R-ZE
        ...
        Some cams might return...
        type=IP Camera
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getDeviceType")
        except aiohttp.ClientResponseError:
            return {"type": "Generic RTSP"}

    async def get_software_version(self) -> dict[str, Any]:
        """
        get_software_version returns the device software version (also known as the firmware version). Example response:
        version=2.800.0000016.0.R,build:2020-06-05
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getSoftwareVersion")
        except aiohttp.ClientResponseError:
            return {"version": "1.0"}

    async def get_machine_name(self) -> dict[str, Any]:
        """get_machine_name returns the device name. Example response: name=FrontDoorCam"""
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getMachineName")
        except aiohttp.ClientResponseError:
            not_hashed_id = "{0}_{1}_{2}_{3}".format(
                self._address, self._rtsp_port, self._username, self._password
            )
            unique_cam_id = md5(not_hashed_id.encode("UTF-8")).hexdigest()
            return {"name": unique_cam_id}

    async def get_vendor(self) -> dict[str, Any]:
        """get_vendor returns the vendor. Example response: vendor=Dahua"""
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getVendor")
        except aiohttp.ClientResponseError:
            return {"vendor": "Generic RTSP"}

    async def reboot(self) -> dict[str, Any]:
        """Reboots the device"""
        return await self.get("/cgi-bin/magicBox.cgi?action=reboot")

    async def get_max_extra_streams(self) -> int:
        """get_max_extra_streams returns the max number of sub streams supported by the camera"""
        try:
            result = await self.get(
                "/cgi-bin/magicBox.cgi?action=getProductDefinition&name=MaxExtraStream"
            )
            return int(result.get("table.MaxExtraStream", "2"))
        except aiohttp.ClientResponseError:
            pass
        # If we can't fetch, just assume 2 since that's pretty standard
        return 3

    async def async_get_coaxial_control_io_status(self) -> dict[str, Any]:
        """
        async_get_coaxial_control_io_status returns the the current state of the speaker and white light.
        Note that the "white light" here seems to also work for cameras that have the red/blue flashing alarm light
        like the IPC-HDW3849HP-AS-PV.

        Example response:

        status.status.Speaker=Off
        status.status.WhiteLight=Off
        """
        url = "/cgi-bin/coaxialControlIO.cgi?action=getStatus&channel=1"
        return await self.get(url)

    async def async_get_lighting_v2(self) -> dict[str, Any]:
        """
        async_get_lighting_v2 will fetch the status of the camera light (also known as the illuminator)
        NOTE: this is not the same as the infrared (IR) light. This is the white visible light on the camera
        Not all cameras have this feature.

        Example response:
        table.Lighting_V2[0][2][0].Correction=50
        table.Lighting_V2[0][2][0].LightType=WhiteLight
        table.Lighting_V2[0][2][0].MiddleLight[0].Angle=50
        table.Lighting_V2[0][2][0].MiddleLight[0].Light=100
        table.Lighting_V2[0][2][0].Mode=Manual
        table.Lighting_V2[0][2][0].PercentOfMaxBrightness=100
        table.Lighting_V2[0][2][0].Sensitive=3
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=Lighting_V2"
        return await self.get(url)

    async def async_get_machine_name(self) -> dict[str, Any]:
        """
        async_get_lighting_v1 will fetch the status of the IR light (InfraRed light)

        Example response:
        table.General.MachineName=Cam4
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=General.MachineName"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError:
            not_hashed_id = "{0}_{1}_{2}_{3}".format(
                self._address, self._rtsp_port, self._username, self._password
            )
            unique_cam_id = md5(not_hashed_id.encode("UTF-8")).hexdigest()
            return {"table.General.MachineName": unique_cam_id}

    async def async_get_config(self, name: str) -> dict[str, Any]:
        """async_get_config gets a config by name"""
        # example name=Lighting[0][0]
        url = "/cgi-bin/configManager.cgi?action=getConfig&name={0}".format(name)
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError:
            return {}

    async def async_get_config_lighting(
        self, channel: int, profile_mode: str
    ) -> dict[str, Any]:
        """
        async_get_config_lighting will fetch the status of the IR light (InfraRed light)
        profile_mode: = 0=day, 1=night, 2=normal scene

        Example response:
        table.Lighting[0][0].Correction=50
        table.Lighting[0][0].MiddleLight[0].Angle=50
        table.Lighting[0][0].MiddleLight[0].Light=50
        table.Lighting[0][0].Mode=Auto
        table.Lighting[0][0].Sensitive=3
        """
        try:
            return await self.async_get_config(
                "Lighting[{0}][{1}]".format(channel, profile_mode)
            )
        except aiohttp.ClientResponseError as e:
            if e.status == 400:
                # Some cams/dvrs/nvrs might not support this option.
                # We'll just return an empty response to not break the integration.
                return {}
            raise e

    async def async_get_config_motion_detection(self) -> dict[str, Any]:
        """
        async_get_config_motion_detection will fetch the motion detection status (enabled or not)
        Example response:
        table.MotionDetect[0].DetectVersion=V3.0
        table.MotionDetect[0].Enable=true
        """
        try:
            return await self.async_get_config("MotionDetect")
        except aiohttp.ClientResponseError:
            return {"table.MotionDetect[0].Enable": "false"}

    async def async_get_video_analyse_rules_for_amcrest(self) -> dict[str, Any]:
        """
        returns the VideoAnalyseRule and if they are enabled or not.
        Example output:
          table.VideoAnalyseRule[0][0].Enable=false
        """
        try:
            return await self.async_get_config("VideoAnalyseRule[0][0].Enable")
        except aiohttp.ClientResponseError:
            return {"table.VideoAnalyseRule[0][0].Enable": "false"}

    async def async_get_ivs_rules(self) -> dict[str, Any]:
        """
        returns the IVS rules and if they are enabled or not. [0][1] means channel 0, rule 1
        table.VideoAnalyseRule[0][1].Enable=true
        table.VideoAnalyseRule[0][1].Name=IVS-1
        """
        return await self.async_get_config("VideoAnalyseRule")

    async def async_set_all_ivs_rules(
        self, channel: int, enabled: bool
    ) -> dict[str, Any] | None:
        """
        Sets all IVS rules to enabled or disabled
        """
        rules = await self.async_get_ivs_rules()
        # Supporting up to a max of 11 rules. Just because 11 seems like a high enough number
        rules_set = []
        for index in range(10):
            rule = "table.VideoAnalyseRule[{0}][{1}].Enable".format(channel, index)
            if rule in rules:
                rules_set.append(
                    "VideoAnalyseRule[{0}][{1}].Enable={2}".format(
                        channel, index, str(enabled).lower()
                    )
                )

        if len(rules_set) > 0:
            url = "/cgi-bin/configManager.cgi?action=setConfig&" + "&".join(rules_set)
            return await self.get(url, True)
        return None

    async def async_set_ivs_rule(
        self, channel: int, index: int, enabled: bool
    ) -> dict[str, Any]:
        """Sets and IVS rules to enabled or disabled. This also works for Amcrest smart motion detection"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoAnalyseRule[{0}][{1}].Enable={2}".format(
            channel, index, str(enabled).lower()
        )
        return await self.get(url, True)

    async def async_enabled_smart_motion_detection(
        self, enabled: bool
    ) -> dict[str, Any]:
        """Enables or disabled smart motion detection for Dahua devices (doesn't work for Amcrest)"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&SmartMotionDetect[0].Enable={0}".format(
            str(enabled).lower()
        )
        return await self.get(url, True)

    async def async_set_light_global_enabled(self, enabled: bool) -> dict[str, Any]:
        """Turns the blue ring light on/off for Amcrest doorbells"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&LightGlobal[0].Enable={0}".format(
            str(enabled).lower()
        )
        return await self.get(url, True)

    async def async_get_smart_motion_detection(self) -> dict[str, Any]:
        """
        Gets the status of smart motion detection. Example output:
        table.SmartMotionDetect[0].Enable=true
        table.SmartMotionDetect[0].ObjectTypes.Human=true
        table.SmartMotionDetect[0].ObjectTypes.Vehicle=false
        table.SmartMotionDetect[0].Sensitivity=Middle
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=SmartMotionDetect"
        return await self.get(url)

    async def async_get_ptz_position(self) -> dict[str, Any]:
        """
        Gets the status of PTZ Example output:
        status.Action=Preset
        status.MoveStatus=Idle
        status.PTS=0
        status.Postion[0]=91.600000
        status.Postion[1]=-2.600000
        status.Postion[2]=1.000000
        status.PresetID=2
        status.Sequence=0
        status.UTC=0
        status.ZoomStatus=Idle
        """
        url = "/cgi-bin/ptz.cgi?action=getStatus"
        return await self.get(url)

    async def async_get_light_global_enabled(self) -> dict[str, Any]:
        """
        Returns the state of the Amcrest blue ring light (if it's on or off)
        Example output:
        table.LightGlobal[0].Enable=true
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=LightGlobal[0].Enable"
        return await self.get(url)

    async def async_get_floodlightmode(self) -> dict[str, Any] | int:
        """async_get_config_floodlightmode gets floodlight mode"""
        try:
            return await self.async_get_config("FloodLightMode.Mode")
        except aiohttp.ClientResponseError:
            return 2

    async def async_set_floodlightmode(self, mode: int) -> dict[str, Any]:
        """async_set_floodlightmode will set the floodlight lighting control"""
        # 1 - Motion Acvtivation
        # 2 - Manual (for manual switching)
        # 3 - Schedule
        # 4 - PIR
        url = "/cgi-bin/configManager.cgi?action=setConfig&FloodLightMode.Mode={mode}".format(
            mode=mode
        )
        return await self.get(url)

    async def async_set_lighting_v1(
        self, channel: int, enabled: bool, brightness: int
    ) -> dict[str, Any]:
        """async_get_lighting_v1 will turn the IR light (InfraRed light) on or off"""
        # on = Manual, off = Off
        mode = "Manual"
        if not enabled:
            mode = "Off"
        return await self.async_set_lighting_v1_mode(channel, mode, brightness)

    async def async_set_lighting_v1_mode(
        self, channel: int, mode: str, brightness: int
    ) -> dict[str, Any]:
        """
        async_set_lighting_v1_mode will set IR light (InfraRed light) mode and brightness
        Mode should be one of: Manual, Off, or Auto
        Brightness should be between 0 and 100 inclusive. 100 being the brightest
        """

        if mode.lower() == "on":
            mode = "Manual"
        # Dahua api expects the first char to be capital
        mode = mode.capitalize()

        url = "/cgi-bin/configManager.cgi?action=setConfig&Lighting[{channel}][0].Mode={mode}&Lighting[{channel}][0].MiddleLight[0].Light={brightness}".format(
            channel=channel, mode=mode, brightness=brightness
        )
        return await self.get(url)

    async def async_goto_preset_position(
        self, channel: int, position: int
    ) -> dict[str, Any]:
        """
        async_goto_preset_position will go to a specific preset position
        Position should be between 1 and 10 inclusive.
        """

        url = "/cgi-bin/ptz.cgi?action=start&channel={0}&code=GotoPreset&arg1=0&arg2={1}&arg3=0".format(
            channel, position
        )
        return await self.get(url)

    async def async_set_video_profile_mode(
        self, channel: int, mode: str
    ) -> dict[str, Any]:
        """
        async_set_video_profile_mode will set camera's profile mode to day or night
        Mode should be one of: Day or Night
        """

        if mode.lower() == "night":
            mode = "1"
        else:
            # Default to "day", which is 0
            mode = "0"

        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoInMode[{0}].Config[0]={1}".format(
            channel, mode
        )
        return await self.get(url, True)

    async def async_adjustfocus_v1(self, focus: str, zoom: str) -> dict[str, Any]:
        """
        async_adjustfocus will set the zoom and focus
        """

        url = "/cgi-bin/devVideoInput.cgi?action=adjustFocus&focus={0}&zoom={1}".format(
            focus, zoom
        )

        url = "/cgi-bin/devVideoInput.cgi?action=adjustFocus&focus={0}&zoom={1}".format(
            focus, zoom
        )
        return await self.get(url, True)

    async def async_set_zoom_v1(self, zoom: float):
        """
        async_setzoom just sets the zoom
        """

        url = f"/cgi-bin/devVideoInput.cgi?action=adjustFocuszoom={zoom!s}"
        return await self.get(url, True)

    async def async_set_focus_v1(self, focus: float):
        """
        async_setfocus sets the focus
        """

        url = f"/cgi-bin/devVideoInput.cgi?action=adjustFocus&focus={focus!s}"
        return await self.get(url, True)

    async def async_auto_focus_v1(self):
        """
        async_adjustfocus will set the zoom and focus
        """

        url = "/cgi-bin/devVideoInput.cgi?action=autoFocus"
        return await self.get(url, True)

    async def async_get_zoomfocus_v1(self):
        """
        async_getfocus will set the zoom and focus
        """

        url = "/cgi-bin/devVideoInput.cgi?action=getFocusStatus"
        return await self.get(url)

    async def async_setprivacymask(self, index: int, enabled: bool) -> dict[str, Any]:
        """
        async_setprivacymask will enable or disable the privacy mask
        """

        url = "/cgi-bin/configManager.cgi?action=setConfig&PrivacyMasking[0][{0}].Enable={1}".format(
            index, str(enabled).lower()
        )
        return await self.get(url, True)

    async def async_set_night_switch_mode(
        self, channel: int, mode: str
    ) -> dict[str, Any]:
        """
        async_set_night_switch_mode is the same as async_set_video_profile_mode when accessing the camera
        through a lorex NVR
        Mode should be one of: Day or Night
        """

        if mode.lower() == "night":
            mode = "3"
        else:
            # Default to "day", which is 0
            mode = "0"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoInOptions[{channel}].NightOptions.SwitchMode={mode}"
        _LOGGER.debug("Switching night mode: %s", url)
        return await self.get(url, True)

    async def async_enable_channel_title(
        self,
        channel: int,
        enabled: bool,
    ) -> None:
        """async_set_enable_channel_title will enable or disables the camera's channel title overlay"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{0}].ChannelTitle.EncodeBlend={1}".format(
            channel, str(enabled).lower()
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could enable/disable channel title")

    async def async_enable_time_overlay(self, channel: int, enabled: bool) -> None:
        """async_set_enable_time_overlay will enable or disables the camera's time overlay"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{0}].TimeTitle.EncodeBlend={1}".format(
            channel, str(enabled).lower()
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable time overlay")

    async def async_enable_text_overlay(
        self, channel: int, group: int, enabled: bool
    ) -> None:
        """async_set_enable_text_overlay will enable or disables the camera's text overlay"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{0}].CustomTitle[{1}].EncodeBlend={2}".format(
            channel, group, str(enabled).lower()
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable text overlay")

    async def async_enable_custom_overlay(
        self, channel: int, group: int, enabled: bool
    ) -> None:
        """async_set_enable_custom_overlay will enable or disables the camera's custom overlay"""
        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{0}].UserDefinedTitle[{1}].EncodeBlend={2}".format(
            channel, group, str(enabled).lower()
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable customer overlay")

    async def async_set_service_set_channel_title(
        self, channel: int, text1: str, text2: str
    ) -> None:
        """async_set_service_set_channel_title sets the channel title"""
        text = "|".join(filter(None, [text1, text2]))
        url = "/cgi-bin/configManager.cgi?action=setConfig&" + build_config_query(
            {f"ChannelTitle[{channel}].Name": text}
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_set_service_set_text_overlay(
        self, channel: int, group: int, text1: str, text2: str, text3: str, text4: str
    ) -> None:
        """async_set_service_set_text_overlay sets the video text overlay"""
        text = "|".join(filter(None, [text1, text2, text3, text4]))
        url = "/cgi-bin/configManager.cgi?action=setConfig&" + build_config_query(
            {f"VideoWidget[{channel}].CustomTitle[{group}].Text": text}
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_set_service_set_custom_overlay(
        self, channel: int, group: int, text1: str, text2: str
    ) -> None:
        """async_set_service_set_custom_overlay sets the customer overlay on the video"""
        text = "|".join(filter(None, [text1, text2]))
        url = "/cgi-bin/configManager.cgi?action=setConfig&" + build_config_query(
            {f"VideoWidget[{channel}].UserDefinedTitle[{group}].Text": text}
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_set_lighting_v2(
        self, channel: int, enabled: bool, brightness: int, profile_mode: str
    ) -> dict[str, Any]:
        """
        async_set_lighting_v2 will turn on or off the white light on the camera. If turning on, the brightness will be used.
        brightness is in the range of 0 to 100 inclusive where 100 is the brightest.
        NOTE: this is not the same as the infrared (IR) light. This is the white visible light on the camera

        profile_mode: 0=day, 1=night, 2=scene
        """

        # on = Manual, off = Off
        mode = "Manual"
        if not enabled:
            mode = "Off"
        url = "/cgi-bin/configManager.cgi?action=setConfig&Lighting_V2[{channel}][{profile_mode}][0].Mode={mode}&Lighting_V2[{channel}][{profile_mode}][0].MiddleLight[0].Light={brightness}".format(
            channel=channel, profile_mode=profile_mode, mode=mode, brightness=brightness
        )
        _LOGGER.debug("Turning light on: %s", url)
        return await self.get(url)

    # async def async_set_lighting_v2_for_flood_lights(self, channel: int, enabled: bool, brightness: int, profile_mode: str) -> dict:

    async def async_set_lighting_v2_for_flood_lights(
        self, channel: int, enabled: bool, profile_mode: str
    ) -> dict[str, Any]:
        """
        async_set_lighting_v2_for_floodlights will turn on or off the flood light on the camera. If turning on, the brightness will be used.
        brightness is in the range of 0 to 100 inclusive where 100 is the brightest.
        NOTE: While the flood lights do support an auto or "smart" mode, the api does not handle this change properly.
              If one wishes to make the change back to auto, it must be done in the 'Amcrest Smart Home' smartphone app.

        profile_mode: 0=day, 1=night, 2=scene
        """

        # on = Manual, off = Off
        mode = "Manual"
        if not enabled:
            mode = "Off"
        url_base = "/cgi-bin/configManager.cgi?action=setConfig"
        mode_cmnd = f"Lighting_V2[{channel}][{profile_mode}][1].Mode={mode}"
        # brightness_cmnd = f'Lighting_V2[{channel}][{profile_mode}][1].MiddleLight[0].Light={brightness}'
        # url = f'{url_base}&{mode_cmnd}&{brightness_cmnd}'
        url = f"{url_base}&{mode_cmnd}"
        _LOGGER.debug("Switching light: %s", url)
        return await self.get(url)

    async def async_set_lighting_v2_for_amcrest_doorbells(
        self, mode: str
    ) -> dict[str, Any]:
        """
        async_set_lighting_v2_for_amcrest_doorbells will turn on or off the white light on Amcrest doorbells
        mode: On, Off, Flicker
        """
        mode = mode.lower()
        cmd = "Off"
        if mode == "on":
            cmd = "ForceOn&Lighting_V2[0][0][1].State=On"
        elif mode in ("strobe", "flicker"):
            cmd = "ForceOn&Lighting_V2[0][0][1].State=Flicker"

        url = "/cgi-bin/configManager.cgi?action=setConfig&Lighting_V2[0][0][1].Mode={cmd}".format(
            cmd=cmd
        )
        _LOGGER.debug("Turning doorbell light on: %s", url)
        return await self.get(url)

    async def async_set_video_in_day_night_mode(
        self, channel: int, config_type: str, mode: str
    ) -> None:
        """
        async_set_video_in_day_night_mode will set the video dan/night config. For example to see it to Color or Black
        and white.

        config_type is one of  "general", "day", or "night"
        mode is one of: "Color", "Brightness", or "BlackWhite". Note Brightness is also known as "Auto"
        """

        # Map the input to the Dahua required integer: 0=day, 1=night, 2=general
        if config_type == "day":
            config_no = 0
        elif config_type == "night":
            config_no = 1
        else:
            # general
            config_no = 2

        # Map the mode
        if mode is None or mode.lower() == "auto" or mode.lower() == "brightness":
            mode = "Brightness"
        elif mode.lower() == "color":
            mode = "Color"
        elif mode.lower() == "blackwhite":
            mode = "BlackWhite"

        url = "/cgi-bin/configManager.cgi?action=setConfig&VideoInDayNight[{0}][{1}].Mode={2}".format(
            channel, str(config_no), mode
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set Day/Night mode")

    async def async_get_video_in_mode(self) -> dict[str, Any]:
        """
        async_get_video_in_mode will return the profile mode (day/night)
        0 means config for day,
        1 means config for night, and
        2 means config for normal scene.

        table.VideoInMode[0].Config[0]=2
        table.VideoInMode[0].Mode=0
        table.VideoInMode[0].TimeSection[0][0]=0 00:00:00-24:00:00
        """

        url = "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInMode"
        return await self.get(url)

    async def async_set_coaxial_control_state(
        self, channel: int, dahua_type: int, enabled: bool
    ) -> dict[str, Any]:
        """
        async_set_lighting_v2 will turn on or off the white light on the camera.

        Type=1 -> white light on the camera. this is not the same as the infrared (IR) light. This is the white visible light on the camera
        Type=2 -> siren. The siren will trigger for 10 seconds or so and then turn off. I don't know how to get the siren to play forever
        NOTE: this is not the same as the infrared (IR) light. This is the white visible light on the camera
        """

        # on = 1, off = 0
        io = "1"
        if not enabled:
            io = "2"

        url = "/cgi-bin/coaxialControlIO.cgi?action=control&channel={channel}&info[0].Type={dahua_type}&info[0].IO={io}".format(
            channel=channel, dahua_type=dahua_type, io=io
        )
        _LOGGER.debug("Setting coaxial control state to %s: %s", io, url)
        return await self.get(url)

    async def async_set_disarming_linkage(
        self, channel: int, enabled: bool
    ) -> dict[str, Any]:
        """
        async_set_disarming_linkage will set the camera's disarming linkage (Event -> Disarming in the UI)
        """

        value = "false"
        if enabled:
            value = "true"

        url = "/cgi-bin/configManager.cgi?action=setConfig&DisableLinkage[{0}].Enable={1}".format(
            channel, value
        )
        return await self.get(url)

    async def async_set_event_notifications(
        self, channel: int, enabled: bool
    ) -> dict[str, Any]:
        """
        async_set_event_notifications will set the camera's disarming event notifications (Event -> Disarming -> Event Notifications in the UI)
        """

        value = "true"
        if enabled:
            value = "false"

        url = "/cgi-bin/configManager.cgi?action=setConfig&DisableEventNotify[{0}].Enable={1}".format(
            channel, value
        )
        return await self.get(url)

    async def async_set_record_mode(self, channel: int, mode: str) -> dict[str, Any]:
        """
        async_set_record_mode sets the record mode.
        mode should be one of: auto, manual, or off
        """

        if mode.lower() == "auto":
            mode = "0"
        elif mode.lower() == "manual" or mode.lower() == "on":
            mode = "1"
        elif mode.lower() == "off":
            mode = "2"
        url = "/cgi-bin/configManager.cgi?action=setConfig&RecordMode[{0}].Mode={1}".format(
            channel, mode
        )
        _LOGGER.debug("Setting record mode: %s", url)
        return await self.get(url)

    async def async_get_disarming_linkage(self) -> dict[str, Any]:
        """
        async_get_disarming_linkage will return true if the disarming linkage (Event -> Disarming in the UI) is enabled

        returns
        table.DisableLinkage.Enable=false
        """

        url = "/cgi-bin/configManager.cgi?action=getConfig&name=DisableLinkage"
        return await self.get(url)

    async def async_get_event_notifications(self) -> dict[str, Any]:
        """
        async_get_event_notifications will return false if the event notifications in disarmed state are enabled

        returns
        table.DisableEventNotify.Enable=false
        """

        url = "/cgi-bin/configManager.cgi?action=getConfig&name=DisableEventNotify"
        return await self.get(url)

    async def async_access_control_open_door(self, door_id: int = 1) -> dict[str, Any]:
        """
        async_access_control_open_door opens a door via a VTO
        """
        url = "/cgi-bin/accessControl.cgi?action=openDoor&UserID=101&Type=Remote&channel={0}".format(
            door_id
        )
        return await self.get(url)

    async def enable_motion_detection(
        self, channel: int, enabled: bool
    ) -> dict[str, Any]:
        """
        enable_motion_detection will either enable/disable motion detection on the camera depending on the value
        """
        url = "/cgi-bin/configManager.cgi?action=setConfig&MotionDetect[{channel}].Enable={enabled}&MotionDetect[{channel}].DetectVersion=V3.0".format(
            channel=channel, enabled=str(enabled).lower()
        )
        # This first call is a probe: older cameras have no DetectVersion and
        # say so. They may answer with an error body, an error status, or a
        # non-OK 200, and all three mean "try the legacy form" rather than
        # "give up" -- so the failure is swallowed here deliberately.
        try:
            response = await self.get(url)
            if "OK" in response:
                return response
        except DahuaResponseError as err:
            _LOGGER.debug(
                "%s: V3.0 motion detect rejected (%s); trying the legacy API",
                self._host,
                err,
            )

        url = "/cgi-bin/configManager.cgi?action=setConfig&MotionDetect[{0}].Enable={1}".format(
            channel, str(enabled).lower()
        )
        return await self.get(url)

    async def stream_events(
        self, on_receive: Callable[[bytes, int], None], events: list[str], channel: int
    ) -> None:
        """
        enable_motion_detection will either enable or disable motion detection on the camera depending on the supplied value

        All: Use the literal word "All" to get back all events.. or pick and choose from the ones below
        VideoMotion: motion detection event
        VideoMotionInfo: fires when there's motion. Not really sure what it is for
        NewFile:
        SmartMotionHuman: human smart motion detection
        SmartMotionVehicle：Vehicle smart motion detection
        IntelliFrame: I don't know what this is
        VideoLoss: video loss detection event
        VideoBlind: video blind detection event.
        AlarmLocal: alarm detection event.
        CrossLineDetection: tripwire event
        CrossRegionDetection: intrusion event
        LeftDetection: abandoned object detection
        TakenAwayDetection: missing object detection
        VideoAbnormalDetection: scene change event
        FaceDetection: face detect event
        AudioMutation: intensity change
        AudioAnomaly: input abnormal
        VideoUnFocus: defocus detect event
        WanderDetection: loitering detection event
        RioterDetection: People Gathering event
        ParkingDetection: parking detection event
        MoveDetection: fast moving event
        StorageNotExist: storage not exist event.
        StorageFailure: storage failure event.
        StorageLowSpace: storage low space event.
        AlarmOutput: alarm output event.
        InterVideoAccess: I don't know what this is
        NTPAdjustTime: NTP time updates?
        TimeChange: Some event for time changes, related to NTPAdjustTime
        MDResult: motion detection data reporting event. The motion detect window contains 18 rows and 22 columns. The event info contains motion detect data with mask of every row.
        HeatImagingTemper: temperature alarm event
        CrowdDetection: crowd density overrun event
        FireWarning: fire warning event
        FireWarningInfo: fire warning specific data info

        In the example, you can see most event info is like "Code=eventcode; action=Start;
        index=0", but for some specific events, they will contain an another parameter named
        "data", the event info is like "Code=eventcode; action=Start; index=0; data=datainfo",
        the datainfo's fomat is JSON(JavaScript Object Notation). The detail information about
        the specific events and datainfo are listed in the appendix below this table.

        Heartbeat: integer, range is [1,60],unit is second.If the URL contains this parameter,
        and the value is 5, it means every 5 seconds the device should send the heartbeat
        message to the client,the heartbeat message are "Heartbeat".
        Note: Heartbeat message must be sent before heartbeat timeout
        """
        # Use codes=[All] for all codes
        codes = ",".join(events)
        url = (
            "{0}/cgi-bin/eventManager.cgi?action=attach&codes=[{1}]&heartbeat=5".format(
                self._base, codes
            )
        )
        if self._username is not None and self._password is not None:
            response = None

            try:
                auth = DigestAuth(self._username, self._password, self._get_session())
                response = await self._authed_request(
                    "GET", url, auth=auth, ssl=self._ssl
                )
                response.raise_for_status()

                # https://docs.aiohttp.org/en/stable/streams.html
                async for data, _ in response.content.iter_chunks():
                    on_receive(data, channel)
            except asyncio.CancelledError:
                raise
            except Exception as exception:
                _LOGGER.debug("Event stream ended: %s", exception)
            finally:
                if response is not None:
                    response.close()

    async def async_get_audio_encode_enabled(self, channel: int) -> bool:
        """Check if audio encoding is enabled on the main stream.

        Returns True if audio is enabled, False otherwise.
        """
        config = await self.async_get_config(
            "Encode[{0}].MainFormat[0]".format(channel)
        )
        value = config.get(
            "table.Encode[{0}].MainFormat[0].AudioEnable".format(channel), "false"
        )
        return str(value).lower() == "true"

    async def async_set_audio_encode_enabled(self, channel: int, enabled: bool) -> None:
        """Enable or disable audio encoding on the main and extra streams."""
        value = str(enabled).lower()
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            "&Encode[{ch}].MainFormat[0].AudioEnable={val}"
            "&Encode[{ch}].ExtraFormat[0].AudioEnable={val}"
        ).format(ch=channel, val=value)
        await self.get(url, True)

    async def async_get_audio_input(self, channel: int, force: bool = False) -> bool:
        """Probe ``audio.cgi`` to find out whether this device has audio input.

        The response is an open audio stream, so only the headers are read and
        the connection is closed straight away -- the body is never consumed.

        Args:
            channel: 1-based, like :meth:`async_find_recordings` and unlike the
                0-based ``Encode[n]`` config sections. Channel ``0`` is not
                merely rejected: the device answers ``401`` with
                ``stale=TRUE``, which invites the client to retry with the new
                nonce, and does so again for every retry. Confirmed on an
                IPC-B54IR-ASE-S3, an IP5M-T1179E and an LTN6416.
            force: Run the probe even on a device whose brand profile says it
                reboots. See below.

        Returns:
            True if the device served the stream, False if it answered but
            refused (no audio hardware).

        Raises:
            ValueError: ``channel`` is below 1.
            DahuaUnsafeOperationError: The identified brand is known to reboot
                on this request, and ``force`` is False. A Lorex E891AB on
                2.622 firmware drops off the network for ~105 seconds and logs
                its own crash; a recorder watching that camera sees an outage.
                Identification runs first if it has not already, which costs
                three cheap requests.
            DahuaTimeoutError: The device accepted the connection but never
                sent headers.
            DahuaConnectionError: The device could not be reached.
        """
        if channel < 1:
            raise ValueError(
                "audio.cgi channels are 1-based; channel 0 is answered with an "
                "endless stale=TRUE challenge"
            )
        if not force:
            brand = self._brand or await self.async_identify()
            if brand.profile.audio_cgi_reboots:
                raise DahuaUnsafeOperationError(
                    f"{self._host} is a {brand.profile.display_name} device, "
                    f"whose firmware reboots when audio.cgi is requested. Not "
                    f"sending it. Pass force=True to override."
                )
        endpoint = "audio.cgi?action=getAudio&httptype=singlepart&channel={0}".format(
            channel
        )
        url = "{0}/cgi-bin/{1}".format(self._base, endpoint)
        response = None
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._authed_request("GET", url, ssl=self._ssl)
                if response.status == 401:
                    raise DahuaAuthError(f"Authentication failed for {self._host}")
                return response.status < 400
        except DahuaError:
            raise
        except (TimeoutError, aiohttp.ClientError, socket.gaierror) as err:
            raise self._transport_error(err, endpoint) from err
        finally:
            # Never read the body: it is a live audio stream that never ends.
            if response is not None:
                response.close()

    async def async_post_audio(
        self,
        audio_data: bytes,
        channel: int,
        encoding: str = "G.711A",
        duration: float = 0,
        force: bool = False,
        httptype: str | None = None,
    ) -> None:
        """POST audio to the camera speaker through ``audio.cgi``.

        Two wire formats exist, and firmware differs on which it accepts:

        ``singlepart``
            The raw audio is the request body, with ``Content-Type:
            Audio/<encoding>``. An IPC-B54IR-ASE and an IPC-Color4K-T both
            answer ``200 OK`` within a second, for G.711A and for AAC.

        ``multipart``
            ``multipart/x-mixed-replace``, one MIME part per ADTS frame for
            AAC (or one part holding everything otherwise). The same two
            cameras accept the connection and never answer -- for either
            encoding -- so the call runs out its timeout. See issue #12.

        Args:
            audio_data: Encoded audio, e.g. 8 kHz mono A-law, or AAC in ADTS
                framing.
            channel: 1-based.
            encoding: ``G.711A``, ``G.711Mu``, ``AAC`` and so on; sent as
                ``Audio/<encoding>``.
            duration: Seconds of audio, used only to size the timeout. Worked
                out from the payload when 0.
            force: Send even to a brand whose profile says audio.cgi reboots
                it. See :class:`DahuaUnsafeOperationError`.
            httptype: ``"singlepart"`` or ``"multipart"``. Defaults to
                multipart for AAC, which is what this method has always sent
                it as, and singlepart for everything else. Pass
                ``"singlepart"`` for AAC on firmware that never answers the
                multipart form.

        Raises:
            ValueError: ``httptype`` is not one of the two formats.
            DahuaUnsafeOperationError: The brand reboots on audio.cgi and
                ``force`` is False. Prefer
                :meth:`async_post_audio_backchannel`.
            DahuaAuthError: The device answered 401.
            DahuaNotSupportedError: The device refused the request. A camera
                without audio output always does; an IPC-B54IR-ASE also does
                while it is still playing the previous clip, and accepts the
                same request a few seconds later.
            DahuaResponseError: Any other HTTP error.
            DahuaConnectionError: The device could not be reached, or dropped
                the connection.
            DahuaTimeoutError: The device did not answer the request that
                sets up authentication, so no audio was sent.

        A device that accepts the upload and simply never answers is not an
        error: some firmware holds the request open while it plays.
        """
        if httptype is None:
            httptype = "multipart" if encoding == "AAC" else "singlepart"
        if httptype not in ("singlepart", "multipart"):
            raise ValueError(
                f"httptype must be 'singlepart' or 'multipart', not {httptype!r}"
            )

        if not force:
            # Same endpoint that reboots a Lorex E891AB on a plain GET. Only
            # the GET has been observed doing it -- no Lorex here has a speaker
            # to test the POST against -- but a device that crashes on the
            # cheap request is not one to hand a stream of audio to on a guess.
            brand = self._brand or await self.async_identify()
            if brand.profile.audio_cgi_reboots:
                raise DahuaUnsafeOperationError(
                    f"{self._host} is a {brand.profile.display_name} device, "
                    f"whose firmware reboots when audio.cgi is requested. Not "
                    f"sending it. Use async_post_audio_backchannel(), which "
                    f"this brand prefers anyway, or pass force=True."
                )

        endpoint = "audio.cgi?action=postAudio&httptype={0}&channel={1}".format(
            httptype, channel
        )
        content_type = "Audio/{0}".format(encoding)

        # Prime auth with a lightweight GET so the POST is authenticated on
        # first attempt (camera drops un-authed POSTs). This is also where a
        # device that only takes basic auth shows itself.
        prime_auth = DigestAuth(self._username, self._password, self._get_session())
        prime_endpoint = "magicBox.cgi?action=getMachineName"
        try:
            async with asyncio.timeout(self._timeout):
                prime_resp = await self._authed_request(
                    "GET",
                    "{0}/cgi-bin/{1}".format(self._base, prime_endpoint),
                    auth=prime_auth,
                    ssl=self._ssl,
                )
                prime_resp.close()
        except (TimeoutError, aiohttp.ClientError, socket.gaierror) as err:
            raise self._transport_error(err, prime_endpoint) from err

        # Built only now: priming may have moved the client to HTTPS.
        url = f"{self._base}/cgi-bin/{endpoint}"
        auth = DigestAuth(
            self._username,
            self._password,
            self._get_session(),
            {
                "last_nonce": prime_auth.last_nonce,
                "nonce_count": prime_auth.nonce_count,
                "challenge": prime_auth.challenge,
            },
        )

        frames = _parse_adts_frames(audio_data) if encoding == "AAC" else []

        if duration <= 0:
            if frames:
                # AAC at 8 kHz: 1024 samples/frame = 128 ms/frame
                duration = len(frames) * 1024.0 / 8000.0
            else:
                # G.711 at 8 kHz is one byte per sample.
                duration = len(audio_data) / 8000.0

        # Either way the whole body is built up-front so the POST carries a
        # Content-Length. Many Dahua cameras reject chunked transfer encoding
        # (async-generator streaming) and immediately disconnect.
        if httptype == "singlepart":
            headers = {"Content-Type": content_type}
            body = audio_data
        else:
            boundary = _MULTIPART_BOUNDARY
            headers = {
                "Content-Type": (
                    "multipart/x-mixed-replace; boundary={0}".format(boundary)
                ),
            }
            # One part per ADTS frame gives the decoder complete units.
            body_parts: list[bytes] = []
            for frame in frames or [audio_data]:
                body_parts.append(
                    (
                        "--{boundary}\r\n"
                        "Content-Type: {ct}\r\n"
                        "Content-Length: {length}\r\n"
                        "\r\n"
                    )
                    .format(boundary=boundary, ct=content_type, length=len(frame))
                    .encode()
                    + frame
                    + b"\r\n"
                )
            body_parts.append("--{0}--\r\n".format(boundary).encode())
            body = b"".join(body_parts)

        response = None
        try:
            async with asyncio.timeout(duration + 10):
                response = await self._authed_request(
                    "POST",
                    url,
                    auth=auth,
                    fallback=False,  # priming already settled the scheme
                    headers=headers,
                    data=body,
                    ssl=self._ssl,
                )
                if response.status == 401:
                    raise DahuaAuthError(f"Authentication failed for {self._host}")
                if response.status >= 400:
                    # Error bodies are short; a success body may be a stream,
                    # so only read on failure.
                    text = await response.text()
                    if response.status in (400, 501) and is_not_supported_response(
                        text
                    ):
                        raise DahuaNotSupportedError(
                            f"{self._host} refused audio on channel {channel} "
                            f"(no audio output, or still playing an earlier clip)",
                            endpoint=endpoint,
                        )
                    raise DahuaResponseError(
                        f"HTTP {response.status} on {endpoint}",
                        status=response.status,
                        endpoint=endpoint,
                        body=text[:200],
                    )
        except DahuaError:
            raise
        except TimeoutError:
            # Some firmware holds the request open while it plays.
            _LOGGER.debug(
                "%s did not answer the %s audio POST before the timeout",
                self._host,
                httptype,
            )
        except aiohttp.ClientError as err:
            raise DahuaConnectionError(
                f"{self._host} dropped the audio POST: {err}"
            ) from err
        finally:
            if response is not None:
                response.close()

    async def async_post_audio_backchannel(
        self,
        audio_data: bytes,
        channel: int,
        duration: float = 0,
    ) -> None:
        """Send audio to the camera speaker via RTSP ONVIF backchannel.

        This method is used for cameras whose firmware does not expose the
        ``audio.cgi`` HTTP endpoint.  It negotiates an RTSP session with the
        ``Require: www.onvif.org/ver20/backchannel`` header, which causes the
        camera to advertise a ``sendonly`` audio track.  Audio is then streamed
        as RTP packets over TCP-interleaved RTSP.

        ``audio_data`` must be AAC in ADTS framing at 8 kHz mono (the same
        output produced by ``_convert_to_aac``).
        """
        frames = _parse_adts_frames(audio_data)
        if not frames:
            raise RuntimeError("No ADTS frames found in audio data")

        # AAC at 8 kHz uses 1024 samples per frame = 128 ms per frame.
        # We use this fixed interval rather than deriving from the reported
        # duration, which may be zero when ffmpeg converts from piped input.
        frame_interval = 1024.0 / 8000.0  # 0.128 s
        if duration <= 0:
            duration = len(frames) * frame_interval

        cam_host = self._address
        rtsp_port = self._rtsp_port
        rtsp_url = "rtsp://{}:{}/cam/realmonitor?channel={}&subtype=0".format(
            cam_host, rtsp_port, channel + 1
        )
        uri_path = "/cam/realmonitor?channel={}&subtype=0".format(channel + 1)

        reader: asyncio.StreamReader
        writer: asyncio.StreamWriter
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(cam_host, int(rtsp_port)),
            timeout=self._timeout,
        )

        cseq = 0
        session_id = ""

        async def _rtsp_send(method: str, url: str, extra_headers: str = "") -> str:
            nonlocal cseq
            cseq += 1
            msg = "{} {} RTSP/1.0\r\nCSeq: {}\r\n{}".format(
                method, url, cseq, extra_headers
            )
            if not msg.endswith("\r\n\r\n"):
                msg += "\r\n"
            writer.write(msg.encode())
            await writer.drain()

            resp_bytes = b""
            while b"\r\n\r\n" not in resp_bytes:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=10)
                if not chunk:
                    break
                resp_bytes += chunk
            resp = resp_bytes.decode(errors="replace")

            # If there's a Content-Length, read the body too
            cl = re.search(r"Content-Length:\s*(\d+)", resp, re.IGNORECASE)
            if cl:
                body_start = resp_bytes.find(b"\r\n\r\n") + 4
                body_needed = int(cl.group(1)) - (len(resp_bytes) - body_start)
                if body_needed > 0:
                    body_extra = await asyncio.wait_for(
                        reader.readexactly(body_needed), timeout=10
                    )
                    resp += body_extra.decode(errors="replace")
            return resp

        try:
            # --- DESCRIBE (unauthenticated to get digest challenge) ---
            resp = await _rtsp_send(
                "DESCRIBE",
                rtsp_url,
                "Accept: application/sdp\r\n"
                "Require: www.onvif.org/ver20/backchannel\r\n",
            )

            # Parse digest challenge from 401
            realm_m = re.search(r'realm="([^"]+)"', resp)
            nonce_m = re.search(r'nonce="([^"]+)"', resp)
            if not (realm_m and nonce_m):
                raise RuntimeError("RTSP auth challenge not found: " + resp[:200])
            realm = realm_m.group(1)
            nonce = nonce_m.group(1)

            def _digest(method: str, uri: str) -> str:
                ha1 = md5(
                    "{}:{}:{}".format(self._username, realm, self._password).encode()
                ).hexdigest()
                ha2 = md5("{}:{}".format(method, uri).encode()).hexdigest()
                resp_hash = md5("{}:{}:{}".format(ha1, nonce, ha2).encode()).hexdigest()
                return (
                    'Digest username="{}", realm="{}", nonce="{}", '
                    'uri="{}", response="{}"'
                ).format(self._username, realm, nonce, uri, resp_hash)

            # --- DESCRIBE (authenticated) ---
            resp = await _rtsp_send(
                "DESCRIBE",
                rtsp_url,
                "Accept: application/sdp\r\n"
                "Require: www.onvif.org/ver20/backchannel\r\n"
                "Authorization: {}\r\n".format(_digest("DESCRIBE", uri_path)),
            )
            if "200" not in resp.split("\r\n")[0]:
                raise RuntimeError("RTSP DESCRIBE failed: " + resp[:200])

            # Parse SDP to find backchannel track (sendonly audio)
            bc_track = None
            for line in resp.split("\n"):
                line = line.strip()
                if line.startswith("a=control:trackID="):
                    current_track = line.split("=", 1)[1]
                if line == "a=sendonly":
                    bc_track = current_track
            if not bc_track:
                raise RuntimeError("No backchannel track found in SDP")

            # --- SETUP backchannel track (TCP interleaved) ---
            setup_url = "{}/trackID={}".format(rtsp_url, bc_track)
            setup_uri = "{}/trackID={}".format(uri_path, bc_track)
            resp = await _rtsp_send(
                "SETUP",
                setup_url,
                "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"
                "Authorization: {}\r\n".format(_digest("SETUP", setup_uri)),
            )
            if "200" not in resp.split("\r\n")[0]:
                raise RuntimeError("RTSP SETUP failed: " + resp[:200])

            # Extract session ID
            sess_m = re.search(r"Session:\s*([^;\r\n]+)", resp)
            if sess_m:
                session_id = sess_m.group(1).strip()

            # Parse interleaved channel from Transport header
            il_m = re.search(r"interleaved=(\d+)-(\d+)", resp)
            rtp_channel = int(il_m.group(1)) if il_m else 0

            # --- PLAY ---
            play_headers = "Authorization: {}\r\n".format(_digest("PLAY", uri_path))
            if session_id:
                play_headers += "Session: {}\r\n".format(session_id)
            resp = await _rtsp_send("PLAY", rtsp_url, play_headers)
            if "200" not in resp.split("\r\n")[0]:
                raise RuntimeError("RTSP PLAY failed: " + resp[:200])

            # --- Stream audio as RTP over interleaved TCP ---
            seq = random.randint(0, 0xFFFF)
            ts = random.randint(0, 0xFFFFFFFF)
            ssrc = random.randint(0, 0xFFFFFFFF)
            payload_type = 97  # matches SDP

            start = time.monotonic()
            for i, adts_frame in enumerate(frames):
                # Strip ADTS header (7 bytes, or 9 if CRC present)
                header_len = 7
                if len(adts_frame) > 1 and not (adts_frame[1] & 0x01):
                    header_len = 9  # CRC present
                raw_aac = adts_frame[header_len:]
                if not raw_aac:
                    continue

                # AU header section for AAC-hbr:
                # 2 bytes AU-headers-length (in bits) + 2 bytes AU-header
                au_size = len(raw_aac)
                au_headers_length = 16  # 16 bits = one 2-byte AU header
                au_header = (au_size << 3) & 0xFFF8  # 13-bit size, 3-bit index=0
                au_section = struct.pack(">HH", au_headers_length, au_header)

                # RTP header
                seq = (seq + 1) & 0xFFFF
                rtp_header = struct.pack(
                    ">BBHII",
                    0x80,  # V=2, P=0, X=0, CC=0
                    0x80 | payload_type if i == len(frames) - 1 else payload_type,
                    seq,
                    ts & 0xFFFFFFFF,
                    ssrc,
                )
                rtp_packet = rtp_header + au_section + raw_aac

                # RTSP interleaved frame: $ + channel + length + data
                interleaved = (
                    struct.pack(">cBH", b"$", rtp_channel, len(rtp_packet)) + rtp_packet
                )

                writer.write(interleaved)
                await writer.drain()

                # Advance RTP timestamp (1024 samples per AAC frame at 8kHz)
                ts += 1024

                # Pace at the frame rate
                if i < len(frames) - 1:
                    target = start + (i + 1) * frame_interval
                    delay = target - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)

            # Small delay to let the camera play the last frames
            await asyncio.sleep(0.5)

            # --- TEARDOWN ---
            td_headers = "Authorization: {}\r\n".format(_digest("TEARDOWN", uri_path))
            if session_id:
                td_headers += "Session: {}\r\n".format(session_id)
            try:
                await _rtsp_send("TEARDOWN", rtsp_url, td_headers)
            except Exception:
                pass

        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    def to_stream_name(subtype: int) -> str:
        """Given the subtype (aka, stream index), returns the stream name (Main or Sub)"""
        if subtype == 0:
            return "Main"
        elif subtype == 1:
            # We originally didn't support more than 1 sub-stream and it we just called it "Sub". To keep backwards
            # compatibility we'll keep the name "Sub" for the first sub-stream. Others will follow the pattern below
            return "Sub"
        else:
            return "Sub_{0}".format(subtype)
