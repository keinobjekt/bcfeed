import pickle
import sys
import base64
import json
import quopri
import random
import threading
import time
from collections import deque
from email.utils import parsedate_to_datetime
from pathlib import Path
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from credential_store import (
    CredentialStoreError,
    clear_gmail_client_config as clear_stored_gmail_client_config,
    clear_gmail_token as clear_stored_gmail_token,
    get_gmail_client_config_json,
    get_gmail_token_json,
    has_gmail_client_config as has_stored_gmail_client_config,
    has_gmail_token as has_stored_gmail_token,
    save_gmail_client_config_json,
    save_gmail_token_json,
)
from paths import CREDENTIALS_PATH, GMAIL_CREDENTIALS_FILE, TOKEN_PATH


class GmailAuthError(Exception):
    """Raised when Gmail OAuth credentials are missing, expired, or revoked."""


GMAIL_QUOTA_UNITS_PER_MINUTE = 6000
GMAIL_QUOTA_WINDOW_SECONDS = 60
GMAIL_MESSAGES_LIST_QUOTA_UNITS = 5
GMAIL_MESSAGES_GET_QUOTA_UNITS = 20
GMAIL_MESSAGES_GET_FULL_QUOTA_UNITS = 60


class GmailQuotaLimiter:
    """Enforce a rolling-window Gmail quota budget for this process."""

    def __init__(self, quota_limit=GMAIL_QUOTA_UNITS_PER_MINUTE):
        self.quota_limit = quota_limit
        self._usage = deque()
        self._condition = threading.Condition()

    def acquire(self, quota_units, log=None):
        if quota_units > self.quota_limit:
            raise ValueError(
                f"Gmail request requires {quota_units} quota units, exceeding "
                f"the configured per-minute limit of {self.quota_limit}."
            )

        wait_reported = False
        with self._condition:
            while True:
                now = time.monotonic()
                window_start = now - GMAIL_QUOTA_WINDOW_SECONDS
                while self._usage and self._usage[0][0] <= window_start:
                    self._usage.popleft()

                used_units = sum(units for _timestamp, units in self._usage)
                if used_units + quota_units <= self.quota_limit:
                    self._usage.append((now, quota_units))
                    return

                units_to_expire = used_units + quota_units - self.quota_limit
                expiring_units = 0
                for timestamp, units in self._usage:
                    expiring_units += units
                    if expiring_units >= units_to_expire:
                        wait_seconds = max(
                            0,
                            timestamp + GMAIL_QUOTA_WINDOW_SECONDS - now,
                        )
                        break
                if not wait_reported and log:
                    log(
                        "Gmail quota budget reached; waiting up to "
                        f"{wait_seconds:.1f} seconds."
                    )
                    wait_reported = True
                self._condition.wait(timeout=wait_seconds)


GMAIL_QUOTA_LIMITER = GmailQuotaLimiter()


def _clear_token() -> None:
    """Remove saved token to force a new auth flow next run."""
    try:
        clear_stored_gmail_token()
    except Exception:
        pass
    try:
        if TOKEN_PATH.exists():
            TOKEN_PATH.unlink()
    except Exception:
        pass

def _find_credentials_file() -> Path | None:
    """
    Look for a legacy credentials file in the app data dir, bundled resources, or CWD.
    """
    candidates = [
        CREDENTIALS_PATH,
    ]
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / GMAIL_CREDENTIALS_FILE)
    candidates.append(Path.cwd() / GMAIL_CREDENTIALS_FILE)
    for path in candidates:
        if path.exists():
            return path
    return None


def gmail_credentials_configured() -> bool:
    try:
        return has_stored_gmail_client_config() or _find_credentials_file() is not None
    except CredentialStoreError:
        return _find_credentials_file() is not None


def gmail_token_available() -> bool:
    try:
        return has_stored_gmail_token() or TOKEN_PATH.exists()
    except CredentialStoreError:
        return TOKEN_PATH.exists()


def clear_gmail_credentials(*, clear_client_config: bool = True) -> None:
    """Remove stored Gmail credentials and app-managed legacy files."""
    errors: list[Exception] = []

    try:
        clear_stored_gmail_token()
    except Exception as exc:
        errors.append(exc)

    if clear_client_config:
        try:
            clear_stored_gmail_client_config()
        except Exception as exc:
            errors.append(exc)

    for path in (TOKEN_PATH, CREDENTIALS_PATH):
        try:
            if path.exists():
                path.unlink()
        except Exception as exc:
            errors.append(exc)

    if errors:
        raise GmailAuthError(str(errors[0]))


def _load_stored_token() -> Credentials | None:
    token_json = get_gmail_token_json()
    if not token_json:
        return None
    try:
        payload = json.loads(token_json)
        if not isinstance(payload, dict):
            raise ValueError("Gmail token JSON must contain an object")
        return Credentials.from_authorized_user_info(payload)
    except Exception as exc:
        _clear_token()
        raise GmailAuthError("Stored Gmail token is invalid. Reload credentials in the settings panel.") from exc


def _persist_token(creds: Credentials) -> None:
    try:
        save_gmail_token_json(creds.to_json())
    except (CredentialStoreError, ValueError) as exc:
        raise GmailAuthError(str(exc)) from exc
    try:
        if TOKEN_PATH.exists():
            TOKEN_PATH.unlink()
    except Exception:
        pass


def _load_legacy_token() -> Credentials | None:
    if not TOKEN_PATH.exists():
        return None

    try:
        with open(TOKEN_PATH, "rb") as token:
            creds = pickle.load(token)
        _persist_token(creds)
        try:
            TOKEN_PATH.unlink()
        except Exception:
            pass
        return creds
    except GmailAuthError:
        raise
    except Exception as exc:
        raise GmailAuthError("Saved Gmail token is unreadable. Reload credentials in the settings panel.") from exc


def _load_client_config() -> dict:
    raw_json = get_gmail_client_config_json()
    if raw_json:
        try:
            payload = json.loads(raw_json)
            if isinstance(payload, dict):
                return payload
        except Exception as exc:
            raise GmailAuthError("Stored Gmail credentials are invalid. Reload credentials in the settings panel.") from exc

    cred_file = _find_credentials_file()
    if not cred_file:
        raise FileNotFoundError(
            f"Could not find {GMAIL_CREDENTIALS_FILE}. Reload credentials file in the settings panel to regenerate it."
        )

    try:
        raw_json = cred_file.read_text(encoding="utf-8")
        payload = save_gmail_client_config_json(raw_json)
    except (CredentialStoreError, ValueError) as exc:
        raise GmailAuthError(str(exc)) from exc
    except Exception as exc:
        raise GmailAuthError("Gmail credentials file could not be read. Reload it in the settings panel.") from exc

    if cred_file == CREDENTIALS_PATH:
        try:
            cred_file.unlink()
        except Exception:
            pass

    return payload


# ------------------------------------------------------------------------ 
def get_html_from_message(msg):
    """
    Extracts and decodes the HTML part from a Gmail 'full' message.
    Always returns a proper Unicode string (or None).
    """
    def walk_parts(part):
        mime_type = part.get("mimeType", "")
        body = part.get("body", {})
        data = body.get("data")

        # If this part is HTML, decode it
        if mime_type == "text/html" and data:
            # Base64-url decode
            decoded_bytes = base64.urlsafe_b64decode(data)

            # Some Gmail messages use quoted-printable encoding inside HTML
            try:
                decoded_bytes = quopri.decodestring(decoded_bytes)
            except:
                pass

            # Convert to Unicode
            return decoded_bytes.decode("utf-8", errors="replace")

        # Multipart → recursive search
        for p in part.get("parts", []):
            html = walk_parts(p)
            if html:
                return html

        return None

    return walk_parts(msg["payload"])

# ------------------------------------------------------------------------ 
def gmail_authenticate():
    SCOPES = ['https://mail.google.com/'] # Request all access (permission to read/send/receive emails, manage the inbox, and more)

    creds = None
    creds = _load_stored_token() or _load_legacy_token()
    # if there are no (valid) credentials availablle, let the user log in.
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as exc:
                _clear_token()
                raise GmailAuthError("Gmail access was revoked or expired. Reload credentials in the settings panel to re-authorize.") from exc
            except Exception as exc:
                _clear_token()
                raise GmailAuthError(f"Gmail refresh failed: {exc}") from exc
        else:
            client_config = _load_client_config()
            flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
            creds = flow.run_local_server(port=0)
        _persist_token(creds)
    try:
        return build('gmail', 'v1', credentials=creds)
    except HttpError as exc:
        _clear_token()
        raise GmailAuthError("Gmail access failed; please reauthorize.") from exc

# ------------------------------------------------------------------------ 
def search_messages(service, query, log=print):
    try:
        result = _execute_with_rate_limit_retry(
            service.users().messages().list(userId='me', q=query),
            GMAIL_MESSAGES_LIST_QUOTA_UNITS,
            log,
        )
        messages = [ ]
        if 'messages' in result:
            messages.extend(result['messages'])
        while 'nextPageToken' in result:
            page_token = result['nextPageToken']
            result = _execute_with_rate_limit_retry(
                service.users().messages().list(
                    userId='me', q=query, pageToken=page_token
                ),
                GMAIL_MESSAGES_LIST_QUOTA_UNITS,
                log,
            )
            if 'messages' in result:
                messages.extend(result['messages'])
        return messages
    except Exception as exc:
        if type(exc) == HttpError:
            if getattr(exc, "status_code", None) == 401 or (exc.resp and exc.resp.status == 401):
                _clear_token()
                raise GmailAuthError("Gmail access revoked. Re-load the credentials in the settings and re-authorize.") from exc
        elif type(exc) == RefreshError:
            _clear_token()
            raise GmailAuthError("Gmail access revoked. Re-load the credentials in the settings and re-authorize.") from exc
        raise


def _gmail_error_details(error):
    status = getattr(getattr(error, "resp", None), "status", None)
    reasons = set()
    content = getattr(error, "content", None)
    if content:
        try:
            payload = json.loads(content.decode("utf-8") if isinstance(content, bytes) else content)
            details = payload.get("error", {})
            for item in details.get("errors", []):
                if item.get("reason"):
                    reasons.add(item["reason"])
            if details.get("status"):
                reasons.add(details["status"])
        except (AttributeError, TypeError, ValueError, UnicodeDecodeError):
            pass
    return status, reasons


def _is_gmail_rate_limit(error):
    status, reasons = _gmail_error_details(error)
    return status == 429 or bool(
        reasons.intersection({"rateLimitExceeded", "userRateLimitExceeded"})
    )


def _retry_delay(error, retry_number):
    headers = getattr(getattr(error, "resp", None), "get", lambda *_: None)
    retry_after = headers("retry-after") or headers("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return min(2 ** (retry_number - 1), 32) + random.uniform(0, 1)


def _execute_with_rate_limit_retry(request, quota_units, log):
    for retry_number in range(1, 7):
        try:
            GMAIL_QUOTA_LIMITER.acquire(quota_units, log=log)
            return request.execute()
        except HttpError as exc:
            if not _is_gmail_rate_limit(exc) or retry_number > 5:
                raise
            if log:
                log(f"Gmail rate limit reached; retrying request ({retry_number}/5).")
            time.sleep(_retry_delay(exc, retry_number))


# ------------------------------------------------------------------------ 
def get_messages(service, ids, format, batch_size, log=print):
    emails = {}
    pending = list(enumerate(ids))
    retry_counts = {}
    quota_units_per_message = (
        GMAIL_MESSAGES_GET_FULL_QUOTA_UNITS
        if format in {"full", "raw", "html"}
        else GMAIL_MESSAGES_GET_QUOTA_UNITS
    )
    max_batch_size = max(
        1, GMAIL_QUOTA_LIMITER.quota_limit // quota_units_per_message
    )
    current_batch_size = max(1, min(batch_size, max_batch_size))

    while pending:
        retry_pending = []
        retry_error = None
        retry_number = 0
        for offset in range(0, len(pending), current_batch_size):
            chunk = pending[offset:offset + current_batch_size]
            if log:
                first_index = chunk[0][0]
                log(f'Downloading messages {first_index} to {first_index + len(chunk)}')
            batch = service.new_batch_http_request()
            outcomes = {}

            def callback(request_id, response, exception):
                outcomes[request_id] = (response, exception)

            for message_index, message_id in chunk:
                batch.add(
                    service.users().messages().get(
                        userId="me", id=message_id, format=format
                    ),
                    callback=callback,
                    request_id=str(message_index),
                )

            try:
                GMAIL_QUOTA_LIMITER.acquire(
                    len(chunk) * quota_units_per_message,
                    log=log,
                )
                batch.execute()
            except HttpError as exc:
                if not _is_gmail_rate_limit(exc):
                    raise
                outcomes = {
                    str(message_index): (None, exc)
                    for message_index, _message_id in chunk
                }

            for message_index, message_id in chunk:
                response, error = outcomes.get(str(message_index), (None, None))
                if error is not None:
                    status, _reasons = _gmail_error_details(error)
                    if status == 401:
                        _clear_token()
                        raise GmailAuthError("Gmail access revoked; please reauthorize.")
                    if not _is_gmail_rate_limit(error):
                        raise error
                    retry_counts[message_index] = retry_counts.get(message_index, 0) + 1
                    if retry_counts[message_index] > 5:
                        raise Exception(
                            "Gmail rate limit persisted after 5 retries. "
                            "Please wait and try populating a smaller date range."
                        ) from error
                    retry_number = max(retry_number, retry_counts[message_index])
                    retry_pending.append((message_index, message_id))
                    retry_error = error
                    continue
                if response is None:
                    raise Exception(f"Gmail returned no response for message {message_id}")
                if "error" in response:
                    err_msg = response["error"].get("message", "Gmail request failed")
                    if response["error"].get("code") == 401:
                        _clear_token()
                        raise GmailAuthError("Gmail access revoked; please reauthorize.")
                    raise Exception(err_msg)

                email_data = response
                email = get_html_from_message(email_data)

                headers = email_data.get("payload", {}).get("headers", [])
                date_header = None
                subject_header = None
                for header in headers:
                    name = header.get("name", "").lower()
                    if name == "date":
                        date_header = header.get("value")
                    if name == "subject":
                        subject_header = header.get("value")
                parsed_date = None
                if date_header:
                    try:
                        parsed_date = parsedate_to_datetime(date_header).strftime("%Y-%m-%d")
                    except Exception:
                        parsed_date = date_header

                emails[str(message_index)] = {
                    "html": email,
                    "date": parsed_date,
                    "subject": subject_header,
                }

        if retry_pending:
            if log:
                log(
                    f"Gmail rate limit reached; retrying {len(retry_pending)} "
                    f"message(s) after a short wait."
                )
            time.sleep(_retry_delay(retry_error, retry_number))
            pending = retry_pending
            current_batch_size = max(1, current_batch_size // 2)
        else:
            pending = []

    return emails
