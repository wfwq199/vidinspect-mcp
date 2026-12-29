
"""Bounded processing waits for Gemini Files API uploads."""

from time import monotonic, sleep

from .gemini_profiles import ProfileError

FILE_PROCESSING_TIMEOUT = 300


class FileProcessingTimeout(ProfileError):
    pass


class FileProcessingFailed(ProfileError):
    pass


def wait_for_file(client, uploaded, *, interval=2.0):
    """Wait for an uploaded object to leave PROCESSING, then return its latest state."""
    from google.genai import types

    deadline = monotonic() + FILE_PROCESSING_TIMEOUT
    while str(getattr(uploaded, "state", None)).endswith("PROCESSING"):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise FileProcessingTimeout(f"Gemini file processing exceeded {FILE_PROCESSING_TIMEOUT} seconds.")
        sleep(min(interval, remaining))
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise FileProcessingTimeout(f"Gemini file processing exceeded {FILE_PROCESSING_TIMEOUT} seconds.")
        uploaded = client.files.get(name=uploaded.name, config=types.GetFileConfig(
            http_options=types.HttpOptions(timeout=min(30_000, max(1, int(remaining * 1000))),
                                          retry_options=types.HttpRetryOptions(attempts=1)),
        ))
    if str(uploaded.state).endswith("FAILED"):
        raise FileProcessingFailed("Gemini Files API reported FAILED while processing the video.")
    return uploaded
