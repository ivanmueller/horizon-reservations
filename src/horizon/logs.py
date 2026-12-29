"""Log lines as JSON, so that the hosting provider can alert on their severity."""

import json
import logging
import traceback


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info and record.exc_info[1]:
            message += "\n" + _describe(record.exc_info[1])
        return json.dumps({"severity": record.levelname, "message": message, "logger": record.name})


def _describe(error: BaseException) -> str:
    """Where and what went wrong. Only the first line: the rest can quote database rows."""
    first_line = (str(error).splitlines() or [""])[0]
    text = "".join(traceback.format_tb(error.__traceback__))
    text += f"{type(error).__name__}: {first_line}"
    cause = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return f"{_describe(cause)}\n{text}" if cause else text


def use_json_logs() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # Uvicorn installs its own handlers; send its messages through ours instead.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    # Its request lines add nothing to our own log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
