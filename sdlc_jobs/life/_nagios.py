"""Nagios, as `sdlc deploy` via ssh announces a deploy to it (constitution O7).

The CGIs Nagios Core serves, with the `nagios` credential (`user:password`,
basic auth), at the hosts file's `[nagios] url`, the cgi-bin directory:

    statusjson.cgi  the hosts it knows, a host's services and their states,
                    the downtime it holds
    cmd.cgi         SCHEDULE_HOST_SVC_DOWNTIME, DEL_SVC_DOWNTIME

cmd.cgi reads a time as wall-clock in the Nagios server's own zone, so the
hosts file names that zone (`[nagios] tz`); what was scheduled is read back
from statusjson.cgi, which speaks epoch milliseconds, so a zone or a date
format that is wrong is a 2 at once, never a window that silently missed.
Every downtime this opens carries one comment, `sdlc deploy <service>
<version>`, and its own author, the credential's user: that is how it finds its
own windows again, and the only windows it ever ends.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sdlc_jobs._core import CannotRunError, Response

CMD_SCHEDULE_HOST_SVC_DOWNTIME = 86
CMD_DEL_SVC_DOWNTIME = 79
# statusjson.cgi's service states, a bitmask: only OK is green.
OK = 2
STATES = {1: "PENDING", 2: "OK", 4: "WARNING", 8: "UNKNOWN", 16: "CRITICAL"}
HTTP_OK = 200
HTTP_REDIRECT = 300
# cmd.cgi's own date format, Nagios's default `date_format=us`.
WALL_CLOCK = "%m-%d-%Y %H:%M:%S"

Http = Callable[[str, str, Mapping[str, str], bytes | None], Response]


@dataclass(frozen=True)
class Downtime:
    id: int
    host: str
    service: str
    author: str
    comment: str
    end_ms: int


@dataclass
class Nagios:
    """statusjson.cgi and cmd.cgi at `url`, as `user` with `password`."""

    url: str
    tz: str
    credential: str
    http: Http
    clock: Callable[[], float] = field(default=time.time)

    @property
    def author(self) -> str:
        return self.credential.partition(":")[0]

    def _answer(self, method: str, cgi: str, params: Mapping[str, str]) -> bytes:
        query = urllib.parse.urlencode(params)
        base = f"{self.url.rstrip('/')}/{cgi}"
        user, sep, password = self.credential.partition(":")
        if not sep or not user or not password:
            raise CannotRunError("the nagios credential must be user:password")
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        headers = {"Authorization": f"Basic {auth}", "User-Agent": "sdlc-deploy"}
        if method == "GET":
            answer = self.http("GET", f"{base}?{query}", headers, None)
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            answer = self.http("POST", base, headers, query.encode())
        if not HTTP_OK <= answer.status < HTTP_REDIRECT:
            raise CannotRunError(f"Nagios answered {answer.status} to {cgi}")
        return answer.body

    def _status(self, params: Mapping[str, str]) -> Mapping[str, object]:
        """statusjson.cgi's `data`, or a 2 with the CGI's own message."""
        try:
            doc = json.loads(self._answer("GET", "statusjson.cgi", params) or b"null")
        except ValueError as exc:
            raise CannotRunError(f"Nagios's statusjson.cgi answered no JSON: {exc}") from exc
        result = doc.get("result") if isinstance(doc, dict) else None
        if not isinstance(result, dict) or result.get("type_code") != 0:
            said = result.get("message") if isinstance(result, dict) else None
            raise CannotRunError(f"Nagios refused {params.get('query')}: {said or 'no result'}")
        answered = doc.get("data")
        if not isinstance(answered, dict):
            raise CannotRunError(f"Nagios's answer to {params.get('query')} has no data")
        return answered

    def _command(self, cmd: int, form: Mapping[str, str]) -> None:
        params = {"cmd_typ": str(cmd), "cmd_mod": "2", "btnSubmit": "Commit", **form}
        said = self._answer("POST", "cmd.cgi", params).decode(errors="replace")
        if "successfully submitted" not in said.lower():
            raise CannotRunError(f"Nagios's cmd.cgi did not take command {cmd}: {said[-300:]}")

    def hosts(self) -> set[str]:
        """Every host Nagios knows by name."""
        found = self._status({"query": "hostlist"}).get("hostlist")
        if not isinstance(found, dict):
            raise CannotRunError("Nagios's hostlist is not a table of hosts")
        return set(found)

    def states(self, host: str) -> dict[str, tuple[int, int]]:
        """Each of `host`'s services: its state (OK, CRITICAL...) and last check, epoch ms."""
        query = {"query": "servicelist", "hostname": host, "details": "true"}
        found = self._status(query).get("servicelist")
        listed = found.get(host) if isinstance(found, dict) else None
        if not isinstance(listed, dict):
            raise CannotRunError(f"Nagios lists no services for {host}")
        out = {}
        for name, row in listed.items():
            state = row.get("status") if isinstance(row, dict) else None
            checked = row.get("last_check") if isinstance(row, dict) else None
            if type(state) is not int or type(checked) is not int:
                raise CannotRunError(f"Nagios gives {host} / {name} no status and last check")
            out[str(name)] = (state, checked)
        return out

    def downtimes(self, host: str) -> list[Downtime]:
        """The downtime Nagios holds on `host`'s services."""
        query = {"query": "downtimelist", "details": "true", "hostname": host}
        found = self._status(query).get("downtimelist")
        rows = (
            found.values()
            if isinstance(found, dict)
            else found
            if isinstance(found, list)
            else None
        )
        if rows is None:
            raise CannotRunError(f"Nagios's downtimelist for {host} is not a list")
        out = []
        for row in rows:
            if not isinstance(row, dict) or type(row.get("downtime_id")) is not int:
                continue
            end = row.get("end_time")
            out.append(
                Downtime(
                    row["downtime_id"],
                    str(row.get("host_name", "")),
                    str(row.get("service_description", "")),
                    str(row.get("author", "")),
                    str(row.get("comment", "")),
                    end if type(end) is int else 0,
                )
            )
        return out

    def ours(self, host: str, comment: str) -> list[Downtime]:
        """This credential's windows on `host` with `comment`, not yet ended."""
        now_ms = int(self.clock() * 1000)
        return [
            d
            for d in self.downtimes(host)
            if d.host == host
            and d.author == self.author
            and d.comment == comment
            and d.end_ms > now_ms
        ]

    def schedule(self, host: str, minutes: int, comment: str) -> None:
        """Fixed downtime, starting now, on every service of `host`; read back, or a 2."""
        try:
            zone = ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise CannotRunError(f"[nagios] tz {self.tz!r} is not a time zone: {exc}") from exc
        now = self.clock()
        start = datetime.fromtimestamp(now, zone)
        end = datetime.fromtimestamp(now + minutes * 60, zone)
        self._command(
            CMD_SCHEDULE_HOST_SVC_DOWNTIME,
            {
                "host": host,
                "com_author": self.author,
                "com_data": comment,
                "trigger": "0",
                "start_time": start.strftime(WALL_CLOCK),
                "end_time": end.strftime(WALL_CLOCK),
                "fixed": "1",
                "hours": str(minutes // 60),
                "minutes": str(minutes % 60),
            },
        )
        if not self.ours(host, comment):
            raise CannotRunError(
                f"Nagios took the downtime for {host} and does not hold it: check [nagios] tz "
                f"({self.tz}) against the Nagios server's own zone"
            )

    def end(self, host: str, comment: str) -> int:
        """End this credential's windows on `host` with `comment`; how many it ended."""
        mine = self.ours(host, comment)
        for d in mine:
            self._command(CMD_DEL_SVC_DOWNTIME, {"down_id": str(d.id)})
        return len(mine)

    def red(self, host: str, since_ms: int) -> list[str]:
        """`host`'s services not seen OK by a check after `since_ms`, each with why.

        A state from before then is the old container's, or the restart's, and
        says nothing of what runs now.
        """
        out = []
        for name, (state, checked) in sorted(self.states(host).items()):
            if checked <= since_ms:
                out.append(f"{host} / {name}: not checked since the deploy")
            elif state != OK:
                out.append(f"{host} / {name}: {STATES.get(state, state)}")
        return out
