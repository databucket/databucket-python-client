"""An API token (Databucket 4.3.0+): its end read from the answers, a clear message when it is refused."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import responses

from databucket import TOKEN_EXPIRES_HEADER, Databucket, DatabucketError

URL = "http://x"
RUN = f"{URL}/api/task-schedules/run"


def answer(status: int, expires: datetime | None) -> None:
    headers = {TOKEN_EXPIRES_HEADER: expires.isoformat().replace("+00:00", "Z")} if expires else {}
    body = {"keyword": "k", "jobs": []} if status == 200 else {"message": "Unauthorized"}
    responses.add(responses.POST, RUN, status=status, headers=headers, body=json.dumps(body))


@responses.activate
def test_sends_the_token_and_reads_when_it_expires_warning_once() -> None:
    end = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)
    answer(200, end)
    warnings: list[datetime] = []
    databucket = Databucket(URL, token="dbk_secret", on_token_expiring=warnings.append)

    assert databucket.token_expires_at() is None
    databucket.run_jobs("k", preview=True)
    databucket.run_jobs("k", preview=True)

    assert responses.calls[0].request.headers["Authorization"] == "Bearer dbk_secret"
    assert databucket.token_expires_at() == end
    assert warnings == [end]


@responses.activate
def test_no_warning_far_from_the_end() -> None:
    answer(200, datetime.now(timezone.utc) + timedelta(days=90))
    warnings: list[datetime] = []

    Databucket(URL, token="dbk_secret", on_token_expiring=warnings.append).run_jobs("k", preview=True)

    assert warnings == []


@responses.activate
def test_a_refused_token_says_why() -> None:
    answer(401, None)

    with pytest.raises(DatabucketError) as error:
        Databucket(URL, token="dbk_secret").run_jobs("k")

    assert error.value.status == 401
    assert "API token expired or was revoked" in str(error.value)
