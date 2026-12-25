import gzip
from datetime import date, datetime
from decimal import Decimal

from flask import has_request_context, request
from flask.json.provider import DefaultJSONProvider


class ApiJSONProvider(DefaultJSONProvider):
    """Money as JSON numbers (Flask's default writes Decimal as a string) and ISO-8601 dates."""

    sort_keys = False

    def response(self, *args, **kwargs):
        response = super().response(*args, **kwargs)
        # Compress only sizeable list pages. Sign-in, exports, errors and small replies stay untouched.
        page = args[0] if len(args) == 1 else None
        if (isinstance(page, dict) and {"items", "page", "pageSize", "totalCount"} <= page.keys()
                and response.content_length >= 1024 and has_request_context() and request.method in ("GET", "HEAD")):
            response.vary.add("Accept-Encoding")
            if request.accept_encodings.best_match(["gzip", "identity"]) == "gzip":
                compressed = gzip.compress(response.get_data(), compresslevel=1, mtime=0)
                if len(compressed) < response.content_length:
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
        return response

    def loads(self, s, **kwargs):
        try:
            return super().loads(s, **kwargs)
        except RecursionError:
            # Nested deeper than Python can parse ("[[[[..."), so no body any endpoint takes. A ValueError, as JSON that
            # can't be read raises, so request.get_json(silent=True) gives None and the endpoint its 400, not a 500.
            raise ValueError("The JSON is nested too deeply to read.") from None

    @staticmethod
    def default(o):
        if isinstance(o, Decimal):
            # NUMERIC(12,2) has at most 12 significant digits, which a float round-trips exactly.
            return float(o)
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        return DefaultJSONProvider.default(o)
