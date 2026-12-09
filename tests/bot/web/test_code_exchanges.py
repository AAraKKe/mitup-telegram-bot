from mitup_bot.web.code_exchanges import CodeExchanges


async def test_a_successful_attempt_is_found_by_its_code():
    exchanges = CodeExchanges()
    attempt = exchanges.begin("code-a")

    exchanges.finish("code-a", attempt, succeeded=True)

    assert exchanges.earlier_attempt("code-a") is attempt
    assert attempt.result() is True


async def test_a_failed_attempt_is_settled_for_waiters_and_forgotten():
    exchanges = CodeExchanges()
    attempt = exchanges.begin("code-a")

    exchanges.finish("code-a", attempt, succeeded=False)

    assert attempt.result() is False
    assert exchanges.earlier_attempt("code-a") is None


async def test_finishing_an_attempt_twice_keeps_its_first_result():
    exchanges = CodeExchanges()
    attempt = exchanges.begin("code-a")
    exchanges.finish("code-a", attempt, succeeded=True)

    exchanges.finish("code-a", attempt, succeeded=False)

    assert attempt.result() is True


async def test_a_failed_attempt_does_not_forget_a_newer_attempt_for_the_same_code():
    exchanges = CodeExchanges()
    older = exchanges.begin("code-a")
    newer = exchanges.begin("code-a")

    exchanges.finish("code-a", older, succeeded=False)

    assert exchanges.earlier_attempt("code-a") is newer


async def test_the_oldest_code_is_dropped_once_the_store_is_full():
    exchanges = CodeExchanges(max_entries=2)
    exchanges.begin("code-a")
    exchanges.begin("code-b")

    exchanges.begin("code-c")

    assert exchanges.earlier_attempt("code-a") is None
    assert exchanges.earlier_attempt("code-b") is not None
    assert exchanges.earlier_attempt("code-c") is not None


async def test_an_expired_attempt_is_not_found():
    exchanges = CodeExchanges(lifetime_seconds=0)
    attempt = exchanges.begin("code-a")
    exchanges.finish("code-a", attempt, succeeded=True)

    assert exchanges.earlier_attempt("code-a") is None


async def test_the_code_itself_is_never_stored():
    exchanges = CodeExchanges()

    exchanges.begin("secret-code")

    assert "secret-code" not in exchanges.attempts
    assert all("secret-code" not in key for key in exchanges.attempts)
