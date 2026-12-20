from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.core.cache import cache

from accounts.anti_alt.challenge import (
    CHALLENGE_ATTEMPTS_PREFIX,
    CHALLENGE_MAX_ATTEMPTS,
    CHALLENGE_TTL_SECONDS,
    CHALLENGE_USED_PREFIX,
    ChallengeUnavailableError,
    _decode_token,
    issue_risk_challenge,
    verify_risk_challenge,
)


def _solve_prompt(prompt: str) -> int:
    match = re.search(r"(\d+)\s*([+\-])\s*(\d+)", prompt)
    assert match is not None, f"unexpected prompt: {prompt}"
    left, op, right = int(match.group(1)), match.group(2), int(match.group(3))
    return left + right if op == "+" else left - right


def test_risk_challenge_issue_verify_and_prevent_replay():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    assert challenge.expires_at == 1000 + CHALLENGE_TTL_SECONDS

    payload = _decode_token(challenge.challenge_id)
    assert payload is not None
    assert "answer" not in payload
    assert "answer_hash" not in payload

    answer = _solve_prompt(challenge.prompt)
    ok_res = verify_risk_challenge(challenge.challenge_id, str(answer), "register", now=1010)
    assert ok_res.ok is True
    assert ok_res.reason == "ok"

    replay_res = verify_risk_challenge(challenge.challenge_id, str(answer), "register", now=1011)
    assert replay_res.ok is False
    assert replay_res.reason == "replayed_or_missing"


def test_risk_challenge_rejects_concurrent_double_consumption():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    payload = _decode_token(challenge.challenge_id)
    assert payload is not None
    used_key = f"{CHALLENGE_USED_PREFIX}{payload['n']}"
    cache.set(used_key, "1", timeout=300)

    answer = _solve_prompt(challenge.prompt)
    res = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1010)
    assert res.ok is False
    assert res.reason == "replayed_or_missing"


def test_risk_challenge_rejects_scope_mismatch_tampering_and_expiry():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    answer = _solve_prompt(challenge.prompt)

    wrong_scope = verify_risk_challenge(challenge.challenge_id, answer, "login", now=1010)
    assert wrong_scope.ok is False
    assert wrong_scope.reason == "scope_mismatch"

    tampered_id = challenge.challenge_id[:-1] + ("A" if challenge.challenge_id[-1] != "A" else "B")
    tampered = verify_risk_challenge(tampered_id, answer, "register", now=1010)
    assert tampered.ok is False
    assert tampered.reason == "invalid_signature"

    expired = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1000 + CHALLENGE_TTL_SECONDS + 1)
    assert expired.ok is False
    assert expired.reason == "expired"


def test_risk_challenge_locks_out_after_max_failed_attempts():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    answer = _solve_prompt(challenge.prompt)

    for attempt in range(CHALLENGE_MAX_ATTEMPTS - 1):
        wrong = verify_risk_challenge(
            challenge.challenge_id, "not-a-number" if attempt == 0 else answer + 99, "register", now=1010
        )
        assert wrong.ok is False
        assert wrong.reason == "wrong_answer"

    locked = verify_risk_challenge(challenge.challenge_id, answer + 99, "register", now=1010)
    assert locked.ok is False
    assert locked.reason == "too_many_attempts"

    # Even the correct answer fails once locked out and purged.
    after_lock = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1010)
    assert after_lock.ok is False
    assert after_lock.reason == "replayed_or_missing"


def test_risk_challenge_handles_cache_outage_safely():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    answer = _solve_prompt(challenge.prompt)

    with patch("accounts.anti_alt.challenge.cache.set", side_effect=OSError("redis down")):
        with pytest.raises(ChallengeUnavailableError):
            issue_risk_challenge("register", now=1000)

    with patch("accounts.anti_alt.challenge.cache.get", side_effect=OSError("redis down")):
        res = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1010)
        assert res.ok is False
        assert res.reason == "cache_unavailable"


def test_risk_challenge_atomic_attempts_key_blocks_over_limit_even_with_correct_answer():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    payload = _decode_token(challenge.challenge_id)
    assert payload is not None
    attempts_key = f"{CHALLENGE_ATTEMPTS_PREFIX}{payload['n']}"
    answer = _solve_prompt(challenge.prompt)

    # Simulate concurrent requests having already exhausted the atomic attempts counter.
    cache.set(attempts_key, CHALLENGE_MAX_ATTEMPTS, timeout=300)
    res = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1010)
    assert res.ok is False
    assert res.reason == "too_many_attempts"


@pytest.mark.parametrize("malformed_answer", ["²", "--5", "9" * 5000, True, None])
def test_risk_challenge_rejects_malformed_answers_without_crashing(malformed_answer):
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    res = verify_risk_challenge(challenge.challenge_id, malformed_answer, "register", now=1010)
    assert res.ok is False
    assert res.reason == "wrong_answer"


def test_risk_challenge_rejects_non_ascii_signature_without_type_error():
    cache.clear()
    res = verify_risk_challenge("abc.中文", "42", "register", now=1010)
    assert res.ok is False
    assert res.reason == "invalid_signature"


def test_risk_challenge_recovers_missing_attempts_counter_atomically():
    cache.clear()
    challenge = issue_risk_challenge("register", now=1000)
    answer = _solve_prompt(challenge.prompt)
    add_calls = {"n": 0}
    real_add = cache.add

    def flaky_add(key, value, timeout=None):
        if key.startswith(CHALLENGE_ATTEMPTS_PREFIX):
            add_calls["n"] += 1
            return add_calls["n"] >= 2
        return real_add(key, value, timeout=timeout)

    with (
        patch("accounts.anti_alt.challenge.cache.add", side_effect=flaky_add),
        patch("accounts.anti_alt.challenge.cache.incr", side_effect=ValueError("key missing")),
    ):
        res = verify_risk_challenge(challenge.challenge_id, answer, "register", now=1010)
    assert res.ok is True
    assert add_calls["n"] == 2
