class UpstreamError(Exception):
    """A customer system failed to answer (timeout, 5xx, rate limit, malformed response)."""
